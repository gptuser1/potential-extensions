"""GitHub 镜像测速：对候选镜像做真实 HTTP 下载，按等效耗时排名。

测速口径全部固定，不接受用户输入：
  目标   https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64
         （2.2 MB 的固定 Release 资产，版本不会变）
  采样   最多 512 KiB，读到就断，不落盘
  阶段一 读 1 KiB 筛可用 + 拿 TTFB；并发 24，整体最多 1.6s
  阶段二 对 TTFB 最好的 12 个读满 512 KiB；并发 12，单请求最多 1.8s
  排序   eq512 = ttfb + 512KiB / speed，升序

镜像用法是前缀拼接：<镜像前缀><完整 GitHub URL>，与 gh-clone.sh 一致。
候选默认来自 hubp.tbedu.top/nodes.json（agent-helper/gh-clone.sh 同源节点池），
没有内置兜底列表：池子拉不到就直接报错，不拿写死的镜像凑数。

中间数据只有字节计数和时间戳，不写 ctx.fs / ctx.cache / 临时文件。
两个阶段分成两个接口，各自都留足 5 秒看门狗余量。

测速完成后把最优镜像前缀记进自己的 kv，并以 gh-mirror-bench.mirror 服务对外
提供 best()，供内核扩展下载器弱依赖使用（扩展没装/没测过时下载照常走内置线路）。
★ 对外契约见 SERVICE.md（由下方 service-api 围栏块自动生成）★

.. service-api:: gh-mirror-bench.mirror
   service: gh-mirror-bench.mirror
   stability: beta
   summary: 返回最近一次真实 HTTP 测速选出的最优 GitHub 镜像前缀，供内核扩展下载器弱依赖使用
   permissions: {provider: [service], caller: [service]}
   methods:
     - name: best
       signature: "best() -> dict"
       desc: 返回当前缓存的最优镜像前缀；从未测速或缓存超过 BEST_MAX_AGE 时返回 ok=false，调用方应退回内置线路。
       params: []
       returns:
         success: {example: {ok: true, mirror: "https://ghfast.top/", eq: 0.412, at: 1760000000, age: 120}, notes: ["mirror 以 / 结尾，拼在完整 GitHub URL 前", "eq 为 512KiB 等效耗时（秒），越小越好", "at/age 用于判断是否新鲜"]}
         failure: {raises: false, example: {ok: false, reason: "no-record"}}
       constraints: ["只读内存缓存，不触发测速", "缓存超过 6 小时自动失效", "5s 看门狗内完成"]
   side_effects: {kv: "读取本扩展写入的 best 记录"}
   example: |
     # 内核 repo.py：弱依赖，拿不到就走内置线路
     svc = service.optional()
     if svc:
         res = svc.call("gh-mirror-bench.mirror", "best")
         if res.get("ok"):
             url = res["mirror"] + raw_url
.. end-service-api::
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request

POOL = "https://hubp.tbedu.top/nodes.json"
TARGET = "https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64"
UA = "potential-gh-mirror-bench"

SAMPLE = 512 * 1024          # 采样上限
CHUNK = 32 * 1024            # 单次读块，读完即丢；小一点让速度采样更细
MIN_BYTES = 1024             # 少于这个字节数按失败处理（镜像返回的错页）

PROBE_BYTES = 1024
PROBE_TIMEOUT = 2.0          # 单请求 socket 超时：镜像要回源 GitHub，握手本来就慢
PROBE_DEADLINE = 2.6         # 一批的整体等待上限，到点用已返回的结果
PROBE_CONCURRENCY = 32

BENCH_TIMEOUT = 1.6          # 握手/响应头预算：镜像要回源 GitHub，给足点
BENCH_DEADLINE = 1.2         # 采样窗口：到点就用手上已有的字节算速度
BENCH_JOIN = 3.6             # 整批硬上限，没跑完的直接记超时（handler 压在 5s 内）
BENCH_LIMIT = 12

MAX_TARGETS = 200
POOL_TIMEOUT = 4

# 最优镜像缓存：只记前缀 + 时间戳，写本扩展私有 kv，不碰 fs/cache/临时文件。
BEST_KEY = "best"
BEST_MAX_AGE = 6 * 3600          # 超过 6 小时的测速结果视为过期
HISTORY_KEY = "history"          # 最近几次测速的排名摘要（新在前）
HISTORY_MAX = 5
HISTORY_TOP = 3
SERVICE = "gh-mirror-bench.mirror"

# 已知坏节点，与 gh-clone.sh 的排除项一致
EXCLUDED = ("gh.bytes.dpdns.org",)
HOST_RE = re.compile(r"^[A-Za-z0-9._-]+\.[A-Za-z]{2,}(?:/[A-Za-z0-9._-]+)*$")
SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)


# ─── 候选列表 ───

def _strings(node):
    """把任意嵌套的 JSON 里的字符串全捞出来。"""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)
    elif isinstance(node, dict):
        for item in node.values():
            yield from _strings(item)


def _norm_mirror(value):
    """一个节点 → 以 / 结尾的镜像前缀；不像节点的返回 None。"""
    text = (value or "").strip()
    if not text:
        return None
    if SCHEME_RE.match(text):
        text = text.rstrip("/") + "/"
        host = text.split("//", 1)[1].split("/", 1)[0]
        if not host or any(host == bad for bad in EXCLUDED):
            return None
        return text
    if not HOST_RE.match(text) or any(text == bad for bad in EXCLUDED):
        return None
    return "https://" + text.rstrip("/") + "/"


def _fetch_pool(ctx, url):
    url = (url or "").strip() or POOL
    if not SCHEME_RE.match(url):
        raise ValueError("节点列表地址要以 http:// 或 https:// 开头")
    try:
        resp = ctx.http.get(url, timeout=POOL_TIMEOUT)
    except TimeoutError:
        raise ValueError("节点列表请求超时")
    except (ConnectionError, OSError) as exc:
        raise ValueError("节点列表请求失败：%s" % exc)
    if resp.status >= 400:
        raise ValueError("节点列表返回 HTTP %d" % resp.status)
    try:
        data = json.loads(resp.text)
    except ValueError:
        raise ValueError("节点列表不是合法 JSON")

    out = []
    for item in _strings(data):
        mirror = _norm_mirror(item)
        if mirror and mirror not in out:
            out.append(mirror)
    if not out:
        raise ValueError("节点列表里没有识别出镜像地址")
    return out


# ─── 并发跑一批 ───

def _run_all(fn, items, concurrency, deadline):
    """开固定数量的线程啃队列，整体最多等 deadline 秒。

    到点直接返回已完成的，没跑完的线程是 daemon、各自 socket 超时后会自己退出，
    不会拖住 HTTP 响应。这里刻意不用 ThreadPoolExecutor：它的上下文管理器会
    join 所有任务，等于把长尾又等回来了。
    """
    results = []
    lock = threading.Lock()
    cursor = [0]
    end = time.monotonic() + deadline

    def worker():
        while True:
            with lock:
                if cursor[0] >= len(items):
                    return
                item = items[cursor[0]]
                cursor[0] += 1
            try:
                result = fn(item)
            except Exception as exc:  # 单个节点出什么错都不能带走整批
                result = {"mirror": item, "ok": False, "error": type(exc).__name__}
            with lock:
                results.append(result)

    threads = [
        threading.Thread(target=worker, daemon=True)
        for _ in range(min(concurrency, len(items)))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))

    with lock:
        done = list(results)
    finished = {item["mirror"] for item in done}
    pending = [item for item in items if item not in finished]
    return done, pending


def _request(url):
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        },
    )


def _reason(exc):
    reason = getattr(exc, "reason", None)
    if reason is None:
        reason = exc
    text = str(reason) or type(reason).__name__
    return text[:120]


# ─── 阶段一：可用性 + TTFB ───

def _probe_one(mirror):
    url = mirror + TARGET
    start = time.monotonic()
    resp = None
    try:
        resp = urllib.request.urlopen(_request(url), timeout=PROBE_TIMEOUT)
        status = resp.status
        chunk = resp.read(PROBE_BYTES)
        now = time.monotonic()
        if status not in (200, 206):
            return {"mirror": mirror, "ok": False, "status": status,
                    "error": "HTTP %d" % status}
        if not chunk:
            return {"mirror": mirror, "ok": False, "status": status, "error": "空响应"}
        return {"mirror": mirror, "ok": True, "status": status,
                "ttfb": round(now - start, 3)}
    except urllib.error.HTTPError as exc:
        return {"mirror": mirror, "ok": False, "status": exc.code,
                "error": "HTTP %d" % exc.code}
    except urllib.error.URLError as exc:
        return {"mirror": mirror, "ok": False, "error": _reason(exc)}
    except (TimeoutError, OSError) as exc:
        return {"mirror": mirror, "ok": False, "error": _reason(exc)}
    finally:
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass


# ─── 阶段二：真实吞吐 ───

def _bench_one(mirror):
    url = mirror + TARGET
    start = time.monotonic()
    end = start + BENCH_DEADLINE
    resp = None
    total = 0
    opened_at = start
    last_at = start
    try:
        resp = urllib.request.urlopen(_request(url), timeout=BENCH_TIMEOUT)
        opened_at = time.monotonic()
        status = resp.status
        if status not in (200, 206):
            return {"mirror": mirror, "ok": False, "status": status,
                    "error": "HTTP %d" % status}

        while total < SAMPLE:
            chunk = resp.read(min(CHUNK, SAMPLE - total))
            now = time.monotonic()
            if not chunk:
                break
            total += len(chunk)
            last_at = now
            if now >= end:
                break
    except urllib.error.HTTPError as exc:
        return {"mirror": mirror, "ok": False, "status": exc.code,
                "error": "HTTP %d" % exc.code}
    except urllib.error.URLError as exc:
        if total < MIN_BYTES:
            return {"mirror": mirror, "ok": False, "error": _reason(exc)}
    except (TimeoutError, OSError) as exc:
        if total < MIN_BYTES:
            return {"mirror": mirror, "ok": False, "error": _reason(exc)}
    finally:
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass

    if total < MIN_BYTES:
        return {"mirror": mirror, "ok": False, "error": "只收到 %d 字节" % total}

    # 传输窗口从响应头结束算起：那一刻 body 字节约为 0，用它当分母最接近真实吞吐。
    window = max(last_at - opened_at, 0.001)
    speed = total / window
    ttfb = max(opened_at - start, 0.0)
    return {
        "mirror": mirror,
        "ok": True,
        "bytes": total,
        "full": total >= SAMPLE,
        "ttfb": round(ttfb, 3),
        "speed": int(speed),
        "eq": round(ttfb + SAMPLE / speed, 3),
    }


def _clean_targets(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("targets 必须是镜像地址数组")
    out = []
    for item in value:
        if not isinstance(item, str):
            continue
        mirror = _norm_mirror(item)
        if mirror and mirror not in out:
            out.append(mirror)
    if not out:
        raise ValueError("没有可测的镜像地址")
    return out[:MAX_TARGETS]


def _remember_best(ctx, results):
    """把阶段二排名第一的可用镜像记进私有 kv；没有可用项则不动旧记录。

    同时把本次前三名摘要追加进历史，保留最近 HISTORY_MAX 次，避免页面
    刷新后结果丢失、下次只能重测。"""
    ok = [item for item in results if item.get("ok") and item.get("mirror")]
    if not ok:
        return
    now = int(time.time())
    top = ok[0]
    ctx.kv.set(BEST_KEY, {
        "mirror": top["mirror"],
        "eq": top.get("eq"),
        "at": now,
    })
    record = {
        "at": now,
        "top": [
            {"mirror": item["mirror"], "eq": item.get("eq"),
             "ttfb": item.get("ttfb"), "speed": item.get("speed")}
            for item in ok[:HISTORY_TOP]
        ],
        "tested": len(results),
    }
    hist = _read_history(ctx)
    hist.insert(0, record)
    ctx.kv.set(HISTORY_KEY, hist[:HISTORY_MAX])


def _read_history(ctx):
    raw = ctx.kv.get(HISTORY_KEY)
    if not isinstance(raw, list):
        return []
    out = []
    for rec in raw[:HISTORY_MAX]:
        if not isinstance(rec, dict) or not isinstance(rec.get("top"), list):
            continue
        top = []
        for item in rec["top"][:HISTORY_TOP]:
            if isinstance(item, dict) and isinstance(item.get("mirror"), str):
                top.append(item)
        if not top:
            continue
        out.append({
            "at": int(rec.get("at") or 0),
            "top": top,
            "tested": int(rec.get("tested") or 0),
        })
    return out


def _read_best(ctx):
    """读缓存；无记录/字段异常/超期都归一成 {ok:false}，不让调用方拿到脏数据。"""
    rec = ctx.kv.get(BEST_KEY)
    if not isinstance(rec, dict):
        return {"ok": False, "reason": "no-record"}
    mirror = rec.get("mirror")
    at = rec.get("at")
    if not isinstance(mirror, str) or not mirror or not isinstance(at, (int, float)):
        return {"ok": False, "reason": "no-record"}
    age = max(0, int(time.time() - at))
    if age > BEST_MAX_AGE:
        return {"ok": False, "reason": "stale", "age": age}
    return {
        "ok": True,
        "mirror": mirror,
        "eq": rec.get("eq"),
        "at": int(at),
        "age": age,
    }


def setup(ctx):
    def state():
        return {
            "ok": True,
            "pool": POOL,
            "target": TARGET,
            "sample": SAMPLE,
            "limit": BENCH_LIMIT,
            "best": _read_best(ctx),
            "history": _read_history(ctx),
        }

    def nodes(url=""):
        try:
            mirrors = _fetch_pool(ctx, url)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return {"ok": True, "mirrors": mirrors, "count": len(mirrors)}

    def probe(targets=None):
        """阶段一：给一批镜像各读 1 KiB，返回可用项和没跑完的（交给前端再发一轮）。"""
        try:
            mirrors = _clean_targets(targets)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        done, pending = _run_all(_probe_one, mirrors, PROBE_CONCURRENCY, PROBE_DEADLINE)
        done.sort(key=lambda item: (not item["ok"], item.get("ttfb", 99)))
        return {"ok": True, "results": done, "pending": pending}

    def bench(targets=None):
        """阶段二：对候选读满 512 KiB，按等效耗时升序返回。"""
        try:
            mirrors = _clean_targets(targets)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        # 整批硬上限：超时没跑完的记失败。这样 handler 时长由 BENCH_JOIN 兜住，
        # 不会被个别卡住的镜像拖过 5 秒看门狗。
        done, pending = _run_all(
            _bench_one, mirrors[:BENCH_LIMIT], BENCH_LIMIT, BENCH_JOIN
        )
        for mirror in pending:
            done.append({"mirror": mirror, "ok": False, "error": "超时未完成"})
        done.sort(key=lambda item: (not item["ok"], item.get("eq", 99)))
        _remember_best(ctx, done)
        return {"ok": True, "results": done, "best": _read_best(ctx),
                "history": _read_history(ctx)}

    ctx.route.get("/state", state)
    ctx.route.post("/nodes", nodes)
    ctx.route.post("/probe", probe)
    ctx.route.post("/bench", bench)
    # 对外服务：契约见 SERVICE.md（由顶部 service-api 围栏块生成）。
    # 不注册这里，内核 repo.py 用 service.optional() 取到的就是 None，静默降级。
    ctx.service.provide(SERVICE, {"best": lambda: _read_best(ctx)})
    ctx.log.info("GitHub 镜像测速就绪；服务 " + SERVICE + " 提供 best()")
