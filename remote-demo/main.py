def setup(ctx):
    def info():
        return {
            "ok": True,
            "source": "remote",
            "version": ctx.kernel,
            "id": ctx.id,
        }

    def state():
        return {"ok": True, "presses": ctx.kv.get("presses", 0)}

    def bump():
        n = ctx.kv.get("presses", 0) + 1
        ctx.kv.set("presses", n)
        return {"ok": True, "presses": n}

    def card():
        return {"value": ctx.kv.get("presses", 0), "hint": "次点击"}

    ctx.route.get("/info", info)
    ctx.route.get("/state", state)
    ctx.route.post("/bump", bump)
    ctx.route.get("/card", card)
