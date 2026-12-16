"""扩展仓库：配置远端仓库、浏览清单、下载并安装扩展。

作为内核级扩展运行（manifest type=core, kernel=[repo]）：
- 自身配置存 ctx.kv，清单缓存存 ctx.cache；
- 安装走内核最小原语 ctx.kernel.repo.install_zip / check_deps；
- 刷新清单、下载安装是网络长任务，放后台线程 + job 轮询，避免触发
  扩展同步调用的 5s 看门狗（超时会把扩展停掉）。
"""

import functools
import json
import re
import threading
import time
import zipfile
from io import BytesIO
from urllib.parse import quote, urlparse

import requests

DEFAULT_REPO = "https://github.com/gptuser1/potential-extensions"
DEFAULT_BRANCH = "main"
DEFAULT_SOURCE = "best"   # 默认走 gh-mirror-bench.mirror 服务选出的最优镜像，失败自动降级
INDEX_NAME = "index.json"
MAX_INDEX = 2 * 1024 * 1024
MAX_FILE = 16 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_FILES = 1000
INDEX_TIMEOUT = (5, 12)
FILE_TIMEOUT = (8, 30)
UA = "Potential/0.7 (+extension-repo)"

MIRRORS = (
    "https://ghfast.top/",
    "https://ghproxy.cn/",
    "https://gh-proxy.com/",
    "https://gh-proxy.org/",
    "https://ghproxy.net/",
)
JSDELIVR = (
    "cdn.jsdelivr.net",
    "fastly.jsdelivr.net",
    "gcore.jsdelivr.net",
)

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
DEP_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\s*(==|>=|<=|~=|!=|>|<)\s*[A-Za-z0-9][A-Za-z0-9._*+!-]*)?$"
)

_ctx = None
_stopped = False
_job = None
_job_lock = threading.RLock()
_op_lock = threading.RLock()
_cache = None
_active = None
# 上次刷新失败的时刻：离线时不要每次进入页面都把所有镜像超时跑一遍。
_last_fail = 0.0
RETRY_COOLDOWN = 120.0
_session = requests.Session()
_session.headers.update({
    "User-Agent": UA,
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
})


class RepoError(Exception):

    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------- 配置


def _clean_repo(value, fallback=DEFAULT_REPO):
    s = (value or "").strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4].rstrip("/")
    if not s:
        return fallback
    p = urlparse(s)
    if p.scheme not in ("https", "http") or not p.hostname:
        raise RepoError("仓库地址必须是 http(s) URL", 400)
    if p.scheme == "http" and p.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise RepoError("仓库地址必须使用 https（本机调试除外）", 400)
    if p.query or p.fragment:
        raise RepoError("仓库地址不要带查询串或片段", 400)
    return s


def _clean_branch(value, fallback=DEFAULT_BRANCH):
    s = (value or "").strip()
    if not s:
        return fallback
    if not re.match(r"^[A-Za-z0-9._-]{1,64}$", s) or ".." in s:
        raise RepoError("分支名不合法", 400)
    return s


def _clean_mirror(value, fallback=""):
    s = (value or "").strip()
    if not s:
        return fallback
    if len(s) > 300 or any(c.isspace() for c in s):
        raise RepoError("镜像地址不合法", 400)
    if "{url}" not in s:
        s = s.rstrip("/") + "/"
    probe = s.replace("{url}", "https://example.com/x")
    p = urlparse(probe)
    if p.scheme != "https" or not p.hostname:
        raise RepoError("镜像必须是 https 地址，可含 {url} 占位符", 400)
    return s


def _clean_source(value, fallback=DEFAULT_SOURCE):
    s = (value or "").strip()
    if not s:
        return fallback
    if s == "auto":           # 旧配置的“自动”归一到“测速最优”，行为不变
        return "best"
    if s not in ("best", "direct", "jsdelivr", "mirror"):
        raise RepoError("更新线路不合法", 400)
    return s


def get_config() -> dict:
    cfg = {
        "url": DEFAULT_REPO,
        "branch": DEFAULT_BRANCH,
        "mirror": "",
        "source": DEFAULT_SOURCE,
    }
    raw = _ctx.kv.get("config") if _ctx is not None else None
    if isinstance(raw, dict):
        try:
            url = _clean_repo(str(raw.get("url") or ""), fallback="")
            branch = _clean_branch(str(raw.get("branch") or ""), fallback="")
            mirror = _clean_mirror(str(raw.get("mirror") or ""), fallback="")
            source = _clean_source(str(raw.get("source") or ""), fallback=DEFAULT_SOURCE)
            if not raw.get("source") and mirror:
                source = "mirror"
            if url:
                cfg["url"] = url
            if branch:
                cfg["branch"] = branch
            if mirror is not None:
                cfg["mirror"] = mirror
            if source:
                cfg["source"] = source
        except RepoError:
            pass
    return cfg


def set_config(url=None, branch=None, mirror=None, source=None) -> dict:
    global _cache, _active
    with _op_lock:
        cfg = get_config()
        if url is not None:
            cfg["url"] = _clean_repo(str(url))
        if branch is not None:
            cfg["branch"] = _clean_branch(str(branch))
        if mirror is not None:
            cfg["mirror"] = _clean_mirror(str(mirror))
            if source is None:
                cfg["source"] = "mirror" if cfg["mirror"] else DEFAULT_SOURCE
        if source is not None:
            value = str(source).strip()
            if value.startswith("https://"):
                cfg["source"] = "mirror"
                cfg["mirror"] = _clean_mirror(value)
            else:
                cfg["source"] = _clean_source(value)
        if cfg["source"] == "mirror" and not cfg["mirror"]:
            cfg["source"] = DEFAULT_SOURCE
        old = get_config()
        changed = old != cfg
        _ctx.kv.set("config", cfg)
        if changed:
            _cache = None
            _active = None
            try:
                _ctx.cache.remove("repo-cache.json")
            except Exception:
                pass
    return state()


# ---------------------------------------------------------------- 缓存


def _load_cache():
    global _cache
    raw = None
    try:
        raw = _ctx.cache.read_json("repo-cache.json", default=None)
    except Exception:
        raw = None
    if not isinstance(raw, dict):
        _cache = None
        return
    index = raw.get("index")
    if not isinstance(index, dict) or not isinstance(index.get("extensions"), list):
        _cache = None
        return
    _cache = {
        "repo": str(raw.get("repo") or ""),
        "branch": str(raw.get("branch") or ""),
        "at": int(raw.get("at") or 0),
        "source": str(raw.get("source") or ""),
        "index": index,
    }


def _write_cache(cache: dict):
    try:
        _ctx.cache.write_json("repo-cache.json", cache)
    except Exception as e:
        _log("warn", f"清单缓存写入失败：{e}")


def _log(level, msg):
    try:
        getattr(_ctx.log, level)(str(msg))
    except Exception:
        pass


def _source_options() -> list:
    return [
        {"value": "best", "name": "测速最优镜像（推荐）"},
        {"value": "jsdelivr", "name": "jsDelivr"},
        {"value": "https://gh-proxy.com/", "name": "gh-proxy.com"},
        {"value": "direct", "name": "直连 GitHub"},
        {"value": "custom", "name": "自定义镜像"},
    ]


def state() -> dict:
    cfg = get_config()
    cache = _cache
    fresh = bool(
        cache
        and cache.get("repo") == cfg["url"]
        and cache.get("branch") == cfg["branch"]
    )
    return {
        "ok": True,
        "config": cfg,
        "defaultRepo": DEFAULT_REPO,
        "defaultBranch": DEFAULT_BRANCH,
        "defaultSource": DEFAULT_SOURCE,
        "sources": _source_options(),
        "mirrors": list(MIRRORS),
        "jsdelivr": list(JSDELIVR),
        "cache": {
            "ready": bool(cache and fresh),
            "at": cache["at"] if cache else 0,
            "source": cache.get("source", "") if cache and fresh else "",
            "index": cache["index"] if cache and fresh else None,
        },
        "job": _job_snapshot(),
        # 失败冷却：前端据此跳过自动刷新；手动点刷新不受影响。
        "retry_after": int(_last_fail + RETRY_COOLDOWN) if _last_fail else 0,
    }


# ---------------------------------------------------------------- URL / 下载


def _github_parts(url: str):
    p = urlparse(url)
    if p.hostname not in ("github.com", "www.github.com"):
        return None
    parts = [x for x in p.path.split("/") if x]
    if len(parts) != 2:
        return None
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    return owner, repo


def _raw_base(cfg=None) -> str:
    cfg = cfg or get_config()
    gh = _github_parts(cfg["url"])
    if gh:
        return (
            f"https://raw.githubusercontent.com/{gh[0]}/{gh[1]}/"
            f"{cfg['branch']}/"
        )
    return cfg["url"].rstrip("/") + "/"


def _apply_mirror(mirror: str, raw: str) -> str:
    if "{url}" in mirror:
        return mirror.replace("{url}", raw)
    return mirror.rstrip("/") + "/" + raw


def _jsdelivr_urls(raw: str, cfg=None) -> list:
    cfg = cfg or get_config()
    gh = _github_parts(cfg["url"])
    base = _raw_base(cfg)
    if not gh or not raw.startswith(base):
        return []
    rel = raw[len(base):]
    return [
        f"https://{host}/gh/{gh[0]}/{gh[1]}@{cfg['branch']}/{rel}"
        for host in JSDELIVR
    ]


def _service_best_mirror():
    """弱依赖取测速扩展的最优镜像前缀；任何环节拿不到都返回 None。"""
    try:
        res = _ctx.use("gh-mirror-bench.mirror").best()
        if not isinstance(res, dict) or not res.get("ok"):
            return None
        mirror = res.get("mirror")
        if not isinstance(mirror, str) or not mirror:
            return None
        return _clean_mirror(mirror, fallback="")
    except Exception:
        return None


def _candidates(raw: str, use_active=True, cfg=None) -> list:
    cfg = cfg or get_config()
    if not _github_parts(cfg["url"]):
        return [raw]

    js = _jsdelivr_urls(raw, cfg)
    custom = [_apply_mirror(cfg["mirror"], raw)] if cfg["mirror"] else []
    gh = [m + raw for m in MIRRORS]
    source = cfg["source"]
    if source == "direct":
        out = [raw]
    elif source == "jsdelivr":
        out = js
    elif source == "mirror":
        out = custom or [raw]
    else:  # best：测速最优打头，后面跟完整降级链
        out = [raw] + js + gh

    seen = []
    for u in out:
        if u not in seen:
            seen.append(u)
    # 测速最优线路：把 gh-mirror-bench.mirror 选出的镜像顶到最前。
    # 独立于 use_active——拉 manifest 时 use_active=False，但最优镜像仍应生效。
    # 服务未装/未测速/过期时静默跳过，走后面的内置链。
    if source == "best":
        best = _service_best_mirror()
        if best:
            hot = _apply_mirror(best, raw)
            if hot in seen:
                seen.remove(hot)
            seen.insert(0, hot)
    if use_active:
        if _active:
            kind, value = _active
            head = []
            if kind == "prefix":
                head = [u for u in seen if u.startswith(value)]
            else:
                base = _raw_base(cfg)
                if raw.startswith(base):
                    hot = value + raw[len(base):]
                    head = [hot] if hot in seen else []
            seen = head + [u for u in seen if u not in head]
    return seen


def _remember(used: str, raw: str, cfg=None) -> None:
    global _active
    cfg = cfg or get_config()
    base = _raw_base(cfg)
    if not raw.startswith(base):
        return
    rel = raw[len(base):]
    if used.endswith("/" + rel):
        _active = ("base", used[: -len(rel)])


def _bust(url: str) -> str:
    return url + ("&" if "?" in url else "?") + "_=" + str(int(time.time() * 1000))


def _download(url: str, limit: int, timeout) -> bytes:
    try:
        r = _session.get(url, timeout=timeout, stream=True, allow_redirects=True)
    except requests.Timeout:
        raise RepoError("连接超时")
    except requests.RequestException as e:
        raise RepoError(f"{type(e).__name__}")

    with r:
        if r.status_code != 200:
            raise RepoError(f"HTTP {r.status_code}")
        buf = bytearray()
        try:
            for chunk in r.iter_content(64 * 1024):
                if _stopped:
                    raise RepoError("扩展已卸载")
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > limit:
                    raise RepoError(f"文件超过 {limit // 1048576} MB 上限")
        except requests.RequestException as e:
            raise RepoError(f"读取中断：{type(e).__name__}")
        return bytes(buf)


def _fetch(raw: str, limit: int, timeout, bust=False, use_active=True, cfg=None) -> tuple:
    errors = []
    for url in _candidates(raw, use_active=use_active, cfg=cfg):
        target = _bust(url) if bust else url
        try:
            data = _download(target, limit, timeout)
            _remember(url, raw, cfg=cfg)
            return data, url
        except RepoError as e:
            errors.append((url, e))
            _log("warn", f"仓库源失败 {url}: {e}")

    parts = []
    for url, e in errors[:4]:
        host = urlparse(url).hostname or url
        parts.append(f"{host}: {e}")
    if len(errors) > 4:
        parts.append(f"另 {len(errors) - 4} 个源失败")
    detail = "；".join(parts) or "没有可用的下载源"
    raise RepoError(f"下载失败（已尝试 {len(errors)} 个源）：{detail}")


def _url_for(rel: str, cfg=None) -> str:
    return _raw_base(cfg) + quote(rel, safe="/")


# ---------------------------------------------------------------- 清单


def _normalise(raw) -> dict:
    if isinstance(raw, list):
        items = raw
        meta = {}
    elif isinstance(raw, dict) and isinstance(raw.get("extensions"), list):
        items = raw["extensions"]
        meta = raw
    else:
        raise RepoError("index.json 缺少 extensions 数组", 400)

    out = []
    seen = set()
    for item in items:
        try:
            entry = _entry(item)
        except RepoError as e:
            _log("warn", f"仓库清单跳过一项：{e}")
            continue
        if entry["id"] in seen:
            _log("warn", f"仓库清单跳过重复 id：{entry['id']}")
            continue
        seen.add(entry["id"])
        out.append(entry)

    if items and not out:
        raise RepoError("index.json 里没有可用的扩展条目", 400)
    return {
        "schema": int(meta.get("schema") or 1),
        "name": str(meta.get("name") or "扩展仓库"),
        "updated": str(meta.get("updated") or ""),
        "extensions": out,
    }


def _safe_rel(value, what) -> str:
    s = str(value or "").strip().replace("\\", "/")
    if not s or s.startswith("/") or len(s) > 240:
        raise RepoError(f"{what} 不合法")
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise RepoError(f"{what} 含非法路径")
    if any(ord(c) < 32 for c in s):
        raise RepoError(f"{what} 含控制字符")
    return s


def _entry(raw) -> dict:
    if not isinstance(raw, dict):
        raise RepoError("条目不是对象")
    ext_id = str(raw.get("id") or "").strip()
    if not ID_RE.match(ext_id):
        raise RepoError(f"id 不合法：{ext_id or '(空)'}")

    name = str(raw.get("name") or ext_id).strip()
    if not name or len(name) > 80:
        raise RepoError(f"{ext_id} 的名称不合法")
    version = str(raw.get("version") or "").strip()
    if not version:
        raise RepoError(f"{ext_id} 缺少 version")

    path = _safe_rel(raw.get("path") or ext_id, f"{ext_id} 的 path")
    files = raw.get("files")
    if not isinstance(files, list) or not files:
        raise RepoError(f"{ext_id} 缺少 files")
    if len(files) > MAX_FILES:
        raise RepoError(f"{ext_id} 的文件太多")
    clean = []
    for f in files:
        rel = _safe_rel(f, f"{ext_id} 的文件")
        if rel not in clean:
            clean.append(rel)
    if "manifest.json" not in clean:
        raise RepoError(f"{ext_id} 的 files 必须包含 manifest.json")

    perms = raw.get("permissions")
    if not isinstance(perms, list):
        perms = []
    perms = [str(p) for p in perms if isinstance(p, str)][:20]

    deps_raw = raw.get("deps")
    deps = []
    if isinstance(deps_raw, list):
        for d in deps_raw[:24]:
            if isinstance(d, str):
                s = d.strip()
                if s and len(s) <= 120 and DEP_RE.match(s) and s not in deps:
                    deps.append(s)

    color = str(raw.get("color") or "").strip()
    if not COLOR_RE.match(color):
        color = "#4C8DFF"

    return {
        "id": ext_id,
        "name": name,
        "version": version,
        "description": str(raw.get("description") or "")[:300],
        "color": color,
        "permissions": perms,
        "deps": deps,
        "path": path,
        "files": clean,
    }


def _refresh_locked() -> dict:
    global _cache
    cfg = get_config()
    raw = _url_for(INDEX_NAME, cfg)
    data, used = _fetch(raw, MAX_INDEX, INDEX_TIMEOUT, bust=True,
                        use_active=False, cfg=cfg)
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RepoError("index.json 不是合法的 UTF-8 JSON", 400)

    index = _normalise(parsed)
    _cache = {
        "repo": cfg["url"],
        "branch": cfg["branch"],
        "at": int(time.time()),
        "source": used,
        "index": index,
    }
    _write_cache(_cache)
    _log("info", f"仓库清单：{len(index['extensions'])} 个扩展，来源 {urlparse(used).hostname}")
    return {
        "ok": True,
        "at": _cache["at"],
        "source": used,
        "count": len(index["extensions"]),
        "config": cfg,
    }


def _current_index(cfg=None) -> dict:
    cfg = cfg or get_config()
    if (
        _cache is None
        or _cache.get("repo") != cfg["url"]
        or _cache.get("branch") != cfg["branch"]
    ):
        _refresh_locked()
    return _cache["index"]


# ---------------------------------------------------------------- 安装


def _install_locked(ext_id: str) -> dict:
    ext_id = str(ext_id or "").strip()
    cfg = get_config()
    index = _current_index(cfg)
    entry = next((e for e in index["extensions"] if e["id"] == ext_id), None)
    if entry is None:
        raise RepoError(f"仓库里没有扩展 {ext_id or '(空)'}", 404)

    dep = _ctx.kernel.repo.check_deps(entry.get("deps", []))
    if not dep.get("ok"):
        missing = (dep.get("missing") or []) + (dep.get("unknown") or [])
        raise RepoError(
            "缺少运行时库：" + "、".join(missing)
            + "（请到 设置 → 运行时包 安装后重试）",
            409,
        )

    files = {}
    total = 0
    for rel in entry["files"]:
        url = _url_for(entry["path"] + "/" + rel, cfg)
        data, used = _fetch(url, MAX_FILE, FILE_TIMEOUT, cfg=cfg)
        total += len(data)
        if total > MAX_TOTAL:
            raise RepoError("下载内容超过 32 MB 上限", 400)
        files[rel] = data

    man_raw = files.get("manifest.json")
    try:
        man = json.loads(man_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RepoError("manifest.json 不是合法的 UTF-8 JSON", 400)
    if not isinstance(man, dict) or man.get("id") != ext_id:
        raise RepoError("manifest.json 的 id 与仓库清单不一致", 400)
    if str(man.get("version") or "") != entry["version"]:
        _log("warn", f"仓库清单版本 {entry['version']} 与 manifest "
                     f"{man.get('version')} 不一致")

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)

    res = _ctx.kernel.repo.install_zip(
        f"{ext_id}-{entry['version']}.zip", buf.getvalue()
    )
    if isinstance(res, dict):
        res["repo"] = {
            "url": cfg["url"],
            "id": ext_id,
            "version": entry["version"],
            "files": len(files),
            "bytes": total,
        }
    return res


# ---------------------------------------------------------------- 异步任务


def _job_snapshot():
    with _job_lock:
        if _job is None:
            return None
        out = {k: _job.get(k) for k in ("id", "kind", "state", "error", "at")}
        if _job.get("state") == "done":
            out["result"] = _job.get("result")
        return out


def _start_job(kind: str, fn):
    global _job
    with _job_lock:
        if _job is not None and _job.get("state") == "running":
            return {"ok": False, "busy": True, "error": "已有任务在进行中，请稍候"}
        job = {
            "id": str(int(time.time() * 1000)),
            "kind": kind,
            "state": "running",
            "at": int(time.time()),
        }
        _job = job

    def run():
        global _last_fail
        try:
            res = fn()
            with _job_lock:
                job.update(state="done", result=res, at=int(time.time()))
        except RepoError as e:
            _last_fail = time.time()
            with _job_lock:
                job.update(state="error", error=str(e), at=int(time.time()))
            _log("warn", f"{kind} 失败：{e}")
        except Exception as e:
            _last_fail = time.time()
            with _job_lock:
                job.update(state="error", error=f"{type(e).__name__}: {e}",
                           at=int(time.time()))
            _log("error", f"{kind} 异常：{e}")

    threading.Thread(target=run, daemon=True, name=f"core-repo-{kind}").start()
    return {"ok": True, "job": _job_snapshot()}


# ---------------------------------------------------------------- 路由


def _err(e: RepoError):
    return {"ok": False, "error": e.message, "status": e.status}


def route_state():
    return state()


def route_config(url=None, branch=None, mirror=None, source=None):
    return set_config(url=url, branch=branch, mirror=mirror, source=source)


def route_refresh():
    with _op_lock:
        if _job is not None and _job.get("state") == "running":
            return {"ok": False, "busy": True, "error": "已有任务在进行中，请稍候"}
        return _start_job("refresh", _refresh_locked)


def route_install(id=None):
    ext_id = str(id or "").strip()
    if not ext_id:
        return {"ok": False, "error": "缺少扩展 id"}
    with _op_lock:
        if _job is not None and _job.get("state") == "running":
            return {"ok": False, "busy": True, "error": "已有任务在进行中，请稍候"}
        return _start_job("install", lambda: _install_locked(ext_id))


def _route(fn):
    """把 RepoError 统一转成 {ok:false,error}，不让异常冒成 500。

    用 functools.wraps 保留原签名：内核按参数名从请求体注入，wrapper 必须
    让 inspect.signature 看到真实参数名。
    """
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except RepoError as e:
            return _err(e)
    return wrapped


def setup(ctx):
    global _ctx, _stopped, _cache, _active
    if not hasattr(ctx, "kernel") or not hasattr(getattr(ctx, "kernel", None), "can"):
        raise RuntimeError("内核级扩展（type=core）需要支持内核能力的内核版本，请先更新 App")
    _ctx = ctx
    _stopped = False
    _cache = None
    _active = None
    _load_cache()
    ctx.route.get("/state", _route(route_state))
    ctx.route.post("/config", _route(route_config))
    ctx.route.post("/refresh", _route(route_refresh))
    ctx.route.post("/install", _route(route_install))
    ctx.log.info(f"core-repo 已就绪，仓库 {get_config()['url']} @ {get_config()['branch']}")


def teardown(ctx):
    global _stopped
    _stopped = True
