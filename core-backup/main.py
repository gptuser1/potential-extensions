"""备份与恢复：生成全量备份、从备份 zip 整份恢复。

作为内核级扩展运行（manifest type=core, kernel=[backup]）：
- 打包/还原原语在内核 ctx.kernel.backup（create / restore / last_restore）；
- 两个动作都可能超过 5 秒看门狗，放后台线程，前端轮询 /state；
- 恢复会卸载并重载全部扩展（包括自己），结果由内核 facade 的 last_restore
  保留，重载后的新实例仍能把结果交给页面。
"""

import threading
import time

_ctx = None
_stopped = False
_job = None
_job_lock = threading.RLock()


def _log(level, msg):
    try:
        getattr(_ctx.log, level)(str(msg))
    except Exception:
        pass


def _err_text(e):
    name = type(e).__name__
    if name == "BackupError_":
        return str(e)
    return f"{name}: {e}"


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
        try:
            res = fn()
            with _job_lock:
                job.update(state="done", result=res, at=int(time.time()))
        except Exception as e:
            with _job_lock:
                job.update(state="error", error=_err_text(e), at=int(time.time()))
            _log("warn", f"{kind} 失败：{e}")

    threading.Thread(target=run, daemon=True, name=f"core-backup-{kind}").start()
    return {"ok": True, "job": _job_snapshot()}


# ---------------------------------------------------------------- 路由


def route_state():
    last = None
    try:
        last = _ctx.kernel.backup.last_restore()
    except Exception:
        pass
    return {"ok": True, "job": _job_snapshot(), "restore": last}


def route_create():
    with _job_lock:
        if _job is not None and _job.get("state") == "running":
            return {"ok": False, "busy": True, "error": "已有任务在进行中，请稍候"}

    def do_create():
        res = _ctx.kernel.backup.create()
        if isinstance(res, dict):
            res.setdefault("ok", True)
        return res

    return _start_job("create", do_create)


def route_restore(req=None):
    raw = getattr(req, "raw", b"") or b""
    headers = getattr(req, "headers", None) or {}
    filename = ""
    for k, v in headers.items():
        if str(k).lower() == "x-filename":
            filename = str(v or "")
            break
    if not raw:
        return {"ok": False, "error": "文件是空的"}
    try:
        facade = _ctx.kernel.backup
        last = facade.last_restore()
        baseline = int(last.get("seq") or 0) if isinstance(last, dict) else 0
    except Exception as e:
        return {"ok": False, "error": f"内核能力不可用：{e}"}

    def run():
        try:
            facade.restore(filename or "backup.zip", raw)
        except Exception as e:
            _log("warn", f"恢复失败：{e}")

    threading.Thread(target=run, daemon=True, name="core-backup-restore").start()
    return {"ok": True, "started": True, "baseline": baseline}


def setup(ctx):
    global _ctx, _stopped, _job
    if not hasattr(ctx, "kernel") or not hasattr(getattr(ctx, "kernel", None), "can"):
        raise RuntimeError("内核级扩展（type=core）需要支持内核能力的内核版本，请先更新 App")
    _ctx = ctx
    _stopped = False
    _job = None
    ctx.route.get("/state", route_state)
    ctx.route.post("/create", route_create)
    ctx.route.post("/restore", route_restore)
    ctx.log.info("core-backup 已就绪")


def teardown(ctx):
    global _stopped
    _stopped = True
