"""计数器：订阅 demo.*，每来一个事件就把总数 +1。

B4 的接收侧样板，演示四件事：
  ctx.bus.on("demo.*", fn)      通配订阅，以后加 demo.foo 也会进来
  ctx.shared.get("pulse.last")   读别人写的数据（读不限，写才限前缀）
  ctx.shared.set("counter.*")    写自己的共享键
  ctx.use("pulse.info")         同步调用别人的能力，拿到的不是存下来的旧值

事件是异步的：fire() 返回时，这里可能还没执行。页面因此轮询 state。
"""

import time


def setup(ctx):
    def on_event(payload):
        p = payload or {}
        total = ctx.shared.get("counter.total", 0) + 1
        ctx.shared.set("counter.total", total)
        ctx.shared.set("counter.last", {"n": p.get("n"), "at": time.time()})
        ctx.kv.set("total", total)
        ctx.log.info(f"收到第 {total} 个事件：{p}")

    ctx.bus.on("demo.*", on_event)
    ctx.log.info("计数器已订阅 demo.*")

    def state():
        # 服务是同步调用：脉冲不在时抛 LookupError，页面照样能开
        remote = None
        try:
            remote = ctx.use("pulse.info").snapshot()
        except LookupError as e:
            remote = {"error": str(e)}

        return {
            "ok": True,
            "total": ctx.shared.get("counter.total", 0),
            "last": ctx.shared.get("counter.last"),
            "pulseLast": ctx.shared.get("pulse.last"),
            "service": remote,
            "subs": ctx.bus.subscribers("demo.tick"),
        }

    def reset():
        ctx.shared.set("counter.total", 0)
        ctx.shared.set("counter.last", None)
        ctx.kv.set("total", 0)
        return {"ok": True, "total": 0}

    def card():
        total = ctx.shared.get("counter.total", 0)
        last = ctx.shared.get("counter.last") or {}
        return {
            "value": total,
            "hint": f"最近一次 n={last.get('n')}" if last.get("n") is not None else "还没收到事件",
        }

    ctx.route.get("/state", state)
    ctx.route.post("/reset", reset)
    ctx.route.get("/card", card)
