"""运行时包：安装、移除、重置、诊断、下载源与目录管理。

作为内核级扩展运行（manifest type=core, kernel=[pkg]）：
- 实际安装/状态/目录/配置原语在内核 ctx.kernel.pkg（pkgmgr facade）；
  启动期挂载、.so 预加载与扩展依赖检查仍由内核完成；
- 安装/移除/重置/刷新目录都可能超过 5 秒看门狗，放后台线程；安装进度由
  pkgmgr 自己的状态机（status）提供，刷新目录用扩展自己的 job 轮询；
- 仅嵌入式宿主支持运行时包（宿主 capability pkgs=false 时 status 返回
  supported=false，页面显示不支持说明）。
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
    if name.endswith("Error") or name.endswith("Error_"):
        return str(e)
    return f"{name}: {e}"


def _supported() -> bool:
    try:
        return bool(_ctx.kernel.pkg.supported())
    except Exception:
        return False


def _req_body(req):
    body = getattr(req, "body", None)
    return body if isinstance(body, dict) else {}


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

    threading.Thread(target=run, daemon=True, name=f"core-pkg-{kind}").start()
    return {"ok": True, "job": _job_snapshot()}


def _run_install(kind: str, fn, arg):
    """安装类动作：pkgmgr 自己有状态机，起线程后立即返回，页面轮询 status。"""
    def run():
        try:
            fn(arg)
        except Exception as e:
            _log("warn", f"{kind} 失败：{e}")
    threading.Thread(target=run, daemon=True, name=f"core-pkg-{kind}").start()


# ---------------------------------------------------------------- 路由


def route_state():
    return {"ok": True, "supported": _supported(), "job": _job_snapshot()}


def route_status():
    if not _supported():
        return {
            "ok": True, "supported": False, "state": "idle", "stage": "",
            "error": "", "specs": [], "installed": [], "log": "",
        }
    res = dict(_ctx.kernel.pkg.status())
    res["supported"] = True
    return res


def route_diagnose():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    return _ctx.kernel.pkg.diagnose()


def route_catalog():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    return _ctx.kernel.pkg.catalog()


def route_catalog_refresh():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    facade = _ctx.kernel.pkg
    return _start_job("catalog", facade.refresh_catalog)


def route_config_get():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    return _ctx.kernel.pkg.config_state()


def route_config_set(req=None):
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    body = _req_body(req)
    try:
        return _ctx.kernel.pkg.set_config(
            index=body.get("index"),
            gh_proxy=body.get("ghProxy"),
        )
    except Exception as e:
        return (400, {"ok": False, "error": _err_text(e)})


def route_clear_cache():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    return _ctx.kernel.pkg.clear_cache()


def route_clear_log():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    return _ctx.kernel.pkg.clear_log()


def route_add(req=None):
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    body = _req_body(req)
    specs, err = _ctx.kernel.pkg.validate_specs(body.get("specs") or [])
    if err:
        return (400, {"ok": False, "error": err})
    facade = _ctx.kernel.pkg
    _run_install("add", facade.add, specs)
    return {"ok": True, "started": True}


def route_remove(req=None):
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    specs = _req_body(req).get("specs") or []
    facade = _ctx.kernel.pkg
    _run_install("remove", facade.remove, specs)
    return {"ok": True, "started": True}


def route_reset():
    if not _supported():
        return (404, {"ok": False, "error": "当前宿主不支持运行时包"})
    facade = _ctx.kernel.pkg
    _run_install("reset", facade.reset, None)
    return {"ok": True, "started": True}


def setup(ctx):
    global _ctx, _stopped, _job
    if not hasattr(ctx, "kernel") or not hasattr(getattr(ctx, "kernel", None), "can"):
        raise RuntimeError("内核级扩展（type=core）需要支持内核能力的内核版本，请先更新 App")
    _ctx = ctx
    _stopped = False
    _job = None
    ctx.route.get("/state", route_state)
    ctx.route.get("/status", route_status)
    ctx.route.get("/diagnose", route_diagnose)
    ctx.route.get("/catalog", route_catalog)
    ctx.route.post("/catalog/refresh", route_catalog_refresh)
    ctx.route.get("/config", route_config_get)
    ctx.route.post("/config", route_config_set)
    ctx.route.post("/clear-cache", route_clear_cache)
    ctx.route.post("/clear-log", route_clear_log)
    ctx.route.post("/add", route_add)
    ctx.route.post("/remove", route_remove)
    ctx.route.post("/reset", route_reset)
    ctx.log.info("core-pkg 已就绪")


def teardown(ctx):
    global _stopped
    _stopped = True
