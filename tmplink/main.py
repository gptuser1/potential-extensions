"""TMP.link 扩展入口。

文件从 ctx.vfs（用户授权的挂载卷）读，走 open_stream 分块。

上传由后台线程执行：单次扩展调用有 5 秒看门狗，而网络上传随时可能超时，
同步 handler 一定会被杀。/upload 只登记任务并立即返回 id，/job 轮询结果。

上传通道按文件大小选（和看门狗无关，那才是同步/异步的分界）：
  <= 32 MB  -> 单请求 multipart，整块读入内存
  > 32 MB   -> chunked 流式，从句柄分块读，不整块进内存
两条路都是后台线程执行。
"""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from . import client
from . import store

# 单请求 multipart 的上限。requests 会把整个 body 拼进内存，超过就走 chunked。
MULTIPART_MAX = 32 * 1024 * 1024
MAX_JOBS = 20

_lock = threading.RLock()
_jobs = OrderedDict()
_pool = None


def _client(ctx):
    return client.Client(ctx.http, store.get_config(ctx)["key"])


def _public(job):
    return {
        "id": job["id"],
        "status": job["status"],
        "name": job["name"],
        "size": job["size"],
        "model": job["model"],
        "channel": job["channel"],
        "ukey": job.get("ukey", ""),
        "share_url": client.share_url(job.get("ukey", "")),
        "dkey": job.get("dkey", ""),
        "link": job.get("link", ""),
        "error": job.get("error", ""),
        "created": job["created"],
    }


def _size_of(ctx, path):
    try:
        return int(ctx.vfs.size(path))
    except Exception:
        return 0


def _run(ctx, job):
    """后台线程：上传 + 可选建链。只改 job 字典，不阻塞任何 handler。"""
    c = _client(ctx)
    path = job["path"]
    name = path.rsplit("/", 1)[-1] or "file.bin"
    job["status"] = "running"
    try:
        if job["channel"] == "multipart":
            buf = bytearray()
            with ctx.vfs.open_stream(path, "rb") as s:
                while True:
                    chunk = s.read(1024 * 1024)
                    if not chunk:
                        break
                    buf.extend(chunk)
            up = c.upload(name, bytes(buf), job["model"])
        else:
            with ctx.vfs.open_stream(path, "rb") as s:
                up = c.upload_stream(s, name, job["size"], job["model"])
        if not up.ok:
            job["status"] = "error"
            job["error"] = up.error
            return

        ukey = up.data
        job["ukey"] = ukey
        store.add_record(ctx, name, job["size"], ukey=ukey, model=job["model"])

        if job["link_it"]:
            lr = c.link_add(ukey, job["valid_time"], job["download_limit"])
            if not lr.ok:
                job["status"] = "error"
                job["error"] = "已上传，但建直链失败：" + lr.error
                return
            row = lr.data
            cfg = store.get_config(ctx)
            domain = cfg["domain"] or client.domain_from_link(
                (c.directs().data or [{}])[0].get("link", "")
            )
            link = f"{domain}/files/{row['dkey']}/{row['name']}" if domain else ""
            store.update_record(
                ctx, store.records(ctx, 1)[0]["id"],
                dkey=row["dkey"], link=link,
            )
            job["dkey"] = row["dkey"]
            job["link"] = link
        job["status"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"


def setup(ctx):
    global _pool
    store.setup(ctx)
    _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tmplink")

    # ---- 配置 ----

    def config():
        return {"ok": True, "config": store.get_config(ctx)}

    def save_config(key=None, domain=None, model=None):
        try:
            cfg = store.set_config(ctx, key, domain, model)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        return {"ok": True, "config": cfg}

    def quota():
        r = _client(ctx).quota()
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "quota": r.data}

    # ---- 浏览用户授权卷 ----

    def browse(path="/"):
        try:
            rows = ctx.vfs.list(path) or []
        except Exception as e:
            return {"ok": False, "error": f"列目录失败：{type(e).__name__}"}
        return {"ok": True, "path": path, "items": rows}

    # ---- 上传：登记任务后立即返回，后台线程执行 ----

    def upload(path, model=None, link_it=False, valid_time=None, download_limit=None):
        size = _size_of(ctx, path)
        if size <= 0:
            return {"ok": False, "error": "文件为空或不存在"}
        cfg = store.get_config(ctx)
        if not cfg["key"]:
            return {"ok": False, "error": "请先到「配置」填 API Key"}
        use_model = int(model) if model is not None else cfg["model"]
        jid = f"{int(time.time() * 1000)}-{threading.get_ident() % 10000}"
        job = {
            "id": jid,
            "path": path,
            "name": path.rsplit("/", 1)[-1] or "file.bin",
            "size": size,
            "model": use_model,
            "link_it": bool(link_it),
            "valid_time": valid_time,
            "download_limit": download_limit,
            "channel": "multipart" if size <= MULTIPART_MAX else "chunked",
            "status": "queued",
            "ukey": "", "dkey": "", "link": "", "error": "",
            "created": int(time.time()),
        }
        with _lock:
            _jobs[jid] = job
            _jobs.move_to_end(jid)
            while len(_jobs) > MAX_JOBS:
                _jobs.popitem(last=False)
        _pool.submit(_run, ctx, job)
        return {"ok": True, "id": jid, "channel": job["channel"]}

    def job(id=""):
        with _lock:
            j = _jobs.get(id)
            return {"ok": True, "job": _public(j)} if j else {"ok": False, "error": "没有这个任务"}

    def jobs():
        with _lock:
            return {"ok": True, "jobs": [_public(j) for j in reversed(_jobs.values())]}

    # ---- 仓库文件列表（每个文件都能拼出官网分享页链接）----

    def workspace(page=1):
        r = _client(ctx).workspace(page=page)
        if not r.ok:
            return {"ok": False, "error": r.error}
        items = []
        for it in r.data:
            ukey = it.get("ukey", "")
            items.append({
                "name": it.get("name", ""),
                "size": it.get("size", 0),
                "ukey": ukey,
                "share_url": client.share_url(ukey),
            })
        return {"ok": True, "items": items}

    # ---- 直链管理 ----

    def directs(page=1):
        r = _client(ctx).directs(page=page)
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "items": r.data}

    def add_link(ukey, valid_time=None, download_limit=None):
        r = _client(ctx).link_add(ukey, valid_time, download_limit)
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "link": r.data}

    def del_link(dkey, delete_file=False):
        r = _client(ctx).link_del(dkey, delete_file=bool(delete_file))
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True}

    # ---- 本地历史 ----

    def history(limit=100):
        return {"ok": True, "items": store.records(ctx, limit)}

    def clear_history():
        store.clear_records(ctx)
        return {"ok": True}

    ctx.route.get("/config", config)
    ctx.route.post("/config", save_config)
    ctx.route.get("/quota", quota)
    ctx.route.post("/browse", browse)
    ctx.route.post("/upload", upload)
    ctx.route.get("/job", job)
    ctx.route.get("/jobs", jobs)
    ctx.route.get("/workspace", workspace)
    ctx.route.get("/directs", directs)
    ctx.route.post("/add-link", add_link)
    ctx.route.post("/del-link", del_link)
    ctx.route.get("/history", history)
    ctx.route.post("/clear-history", clear_history)


def teardown(ctx=None):
    global _pool
    if _pool is not None:
        _pool.shutdown(wait=False)
        _pool = None
