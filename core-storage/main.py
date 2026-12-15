"""存储：磁盘占用统计与清理动作。

作为内核级扩展运行（manifest type=core, kernel=[storage]）：
- 统计与清理原语在内核 ctx.kernel.storage（StorageFacade）；
- 扩展自身的清缓存 / 清数据 / 删除仍走内核 /api/exts 路由（与扩展管理页共用）；
- 删除是破坏性操作，页面上必须二次确认。
"""

_ctx = None


def _req_body(req):
    body = getattr(req, "body", None)
    return body if isinstance(body, dict) else {}


def route_overview():
    return _ctx.kernel.storage.overview()


def route_clear(req=None):
    what = str(_req_body(req).get("what") or "")
    try:
        return _ctx.kernel.storage.clear(what)
    except ValueError as e:
        return (400, {"ok": False, "error": str(e)})
    except Exception as e:
        return (500, {"ok": False, "error": f"{type(e).__name__}: {e}"})


def setup(ctx):
    global _ctx
    if not hasattr(ctx, "kernel") or not hasattr(getattr(ctx, "kernel", None), "can"):
        raise RuntimeError("内核级扩展（type=core）需要支持内核能力的内核版本，请先更新 App")
    _ctx = ctx
    ctx.route.get("/overview", route_overview)
    ctx.route.post("/clear", route_clear)
    ctx.log.info("core-storage 已就绪")


def teardown(ctx):
    global _ctx
    _ctx = None
