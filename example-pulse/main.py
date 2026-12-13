"""脉冲：按一下，往总线里扔一个事件。

B4 的发送侧样板，四件事：
  ctx.bus.publish("demo.tick", ...)   广播，不等回执
  ctx.shared.set("pulse.last", ...)    留一份最近状态，没订阅的人也能看到
  ctx.service.provide("pulse.info")   暴露一个可被同步调用的能力
  ctx.kv.set("sent", n)               自己的计数，属于私有数据

为什么计数放 kv 而最近一次放 store：计数只有自己关心，最近一次是给别人读的。
分清「我的数据」和「共享出去的数据」，是这一层唯一的纪律。
"""

import time


def setup(ctx):
    ctx.log.info("脉冲已就绪，等待手动发令")

    def fire():
        n = ctx.kv.get("sent", 0) + 1
        at = time.time()
        listeners = ctx.bus.publish("demo.tick", {"n": n, "at": at})

        ctx.kv.set("sent", n)
        ctx.shared.set(
            "pulse.last", {"n": n, "at": at, "listeners": listeners}
        )
        return {"ok": True, "sent": n, "listeners": listeners, "at": at}

    def snapshot():
        return {"sent": ctx.kv.get("sent", 0), "last": ctx.shared.get("pulse.last")}

    def state():
        return {
            "ok": True,
            "sent": ctx.kv.get("sent", 0),
            "last": ctx.shared.get("pulse.last"),
            "listeners": ctx.bus.subscribers("demo.tick"),
        }

    # 同步能力：别人 ctx.use("pulse.info").snapshot() 直接拿到当前值，
    # 不必读我的私有 kv，也不用猜 store 里哪个键是我写的
    ctx.service.provide(
        "pulse.info",
        {"snapshot": snapshot, "sent": lambda: ctx.kv.get("sent", 0)},
    )

    def card():
        last = ctx.shared.get("pulse.last")
        return {
            "value": ctx.kv.get("sent", 0),
            "hint": f"最近 n={last['n']}" if last else "还没发过",
        }

    ctx.route.post("/fire", fire)
    ctx.route.get("/state", state)
    ctx.route.get("/card", card)
