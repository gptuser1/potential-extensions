"""能力实验室：B3 的验收对象，同时是「扩展怎么写」的样板。

每一项能力一个路由，页面上点一下就能看到实际结果。
它刻意不抽象、不封装，就是要让人看到最小可用写法：

    ctx.kv.set("k", 1)          一个 JSON 文件
    ctx.fs.write_text("a.txt")  私有目录里的文件
    ctx.cache.write_bytes(...)  可再生的临时产物（主页「存储」能一键清）
    ctx.db.query("SELECT ...")  自己的 SQLite
    ctx.http.get(url)           出站请求
    ctx.notify("标题", "正文")   通知栏
    ctx.task.at(when, fn)       定时
    ctx.port.acquire()          区间内申请端口

路由参数从请求里按名字取：http_test(url) 的 url 可以来自 query，
也可以来自 POST 的 JSON body，扩展这边不用关心。
"""

import io
import re
import time
from datetime import datetime, timedelta


def setup(ctx):
    ctx.log.info("lab 已加载，能力面全开")

    # ---- kv ----

    def kv_test():
        n = ctx.kv.get("runs", 0) + 1
        ctx.kv.set("runs", n)
        ctx.kv.set("at", time.strftime("%H:%M:%S"))
        return {
            "ok": True,
            "runs": n,
            "at": ctx.kv.get("at"),
            "keys": ctx.kv.keys(),
            "note": "杀掉 App 再点一次，runs 会接着涨——说明它落在了磁盘上",
        }

    # ---- fs ----

    def fs_test():
        name = "note.txt"
        ctx.fs.append_text(name, f"第 {int(time.time()) % 100000} 次写入\n")
        text = ctx.fs.read_text(name)
        return {
            "ok": True,
            "size": ctx.fs.size(name),
            "lines": len(text.splitlines()),
            "files": ctx.fs.list(""),
            "guard": _guard(ctx),
            "note": "guard 是越界测试：读 ../manifest.json 必须被拒",
        }

    def _guard(ctx):
        try:
            ctx.fs.read_text("../manifest.json")
            return "❌ 越界没有拦住，这是 bug"
        except PermissionError as e:
            return f"✅ {e}"
        except FileNotFoundError:
            return "❌ 路径没有被拦，只是文件不存在"

    # ---- db ----

    def db_test():
        ctx.db.execute(
            "CREATE TABLE IF NOT EXISTS notes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "title TEXT NOT NULL, amount REAL, at TEXT)"
        )
        ctx.db.execute(
            "INSERT INTO notes (title, amount, at) VALUES (?, ?, ?)",
            ("测试一笔", 12.5, time.strftime("%m-%d %H:%M:%S")),
        )
        return {
            "ok": True,
            "count": ctx.db.scalar("SELECT COUNT(*) FROM notes"),
            "tables": ctx.db.tables(),
            "latest": ctx.db.query(
                "SELECT id, title, amount, at FROM notes ORDER BY id DESC LIMIT 5"
            ),
            "note": "每点一次多一行，数据在 data.sqlite3 里",
        }

    # ---- http ----

    def http_test(url="https://example.com/"):
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        t0 = time.time()
        try:
            r = ctx.http.get(url)
        except (ConnectionError, TimeoutError) as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}", "url": url}

        m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
        return {
            "ok": r.ok,
            "status": r.status,
            "ms": round((time.time() - t0) * 1000),
            "bytes": len(r.content),
            "title": (m.group(1).strip()[:80] if m else ""),
            "url": r.url,
            "note": "走的是 requests，带 UA、超时 15 秒、幂等请求自动重试 2 次",
        }

    # ---- notify ----

    def notify_test(title="来自 lab 的通知", body="看到这条说明 ctx.notify 通了"):
        sent = ctx.notify(title, body)
        return {
            "ok": bool(sent),
            "sent": bool(sent),
            "note": "返回 False 通常是系统通知权限没给，去设置里打开",
        }

    # ---- task ----

    def task_test(seconds=5):
        try:
            seconds = max(1, min(120, int(seconds)))
        except (TypeError, ValueError):
            seconds = 5

        def fire():
            ctx.notify("定时任务", f"{seconds} 秒前订的计划到点了")
            ctx.kv.set("last_fire", time.strftime("%H:%M:%S"))
            ctx.log.info("一次性任务已执行")

        job = ctx.task.at(datetime.now() + timedelta(seconds=seconds), fire, name="一次性")
        return {
            "ok": True,
            "job": job,
            "seconds": seconds,
            "jobs": ctx.task.list(),
            "note": f"{seconds} 秒后会收到一条通知；切后台也照样跑，除非系统把进程杀了",
        }

    # ---- port ----

    def port_test():
        first = ctx.port.acquire()
        second = ctx.port.acquire()
        ctx.port.release(second)
        return {
            "ok": True,
            "first": first,
            "second": second,
            "mine": ctx.port.list(),
            "note": "两次申请拿到不同端口；第二个已归还。区间是 31001–31999",
        }

    # ---- 一次性跑完 ----

    def all_test():
        out = {}
        for name, fn in (
            ("kv", kv_test),
            ("fs", fs_test),
            ("db", db_test),
            ("port", port_test),
            ("http", lambda: http_test()),
        ):
            try:
                out[name] = fn()
            except Exception as e:
                out[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        out["notify"] = notify_test("全量自检", "七项能力跑完，这是通知这一项的证明")
        return {"ok": all(v.get("ok") for v in out.values()), "items": out}

    # ---- 预置依赖 ----

    def deps():
        """检查构建期打进 APK 的第三方库能不能真的用。

        为什么要「真的用一次」而不只是 import：Pillow 的 Python 部分
        import 成功、但 C 扩展加载失败是很常见的一种坏法，
        只有真编一张图才能确认 _imaging.so 加载成功。
        """
        mods = {}
        for name in ("requests", "urllib3", "certifi", "charset_normalizer", "PIL"):
            try:
                m = __import__(name)
                mods[name] = getattr(m, "__version__", "?")
            except Exception as e:
                mods[name] = f"❌ {type(e).__name__}: {e}"

        try:
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (32, 32), (76, 141, 255)).save(buf, format="PNG")
            # 顺手落一份到 cache/：主页「存储」里看得到它，也清得掉。
            # 32×32 的纯色图只有几百字节，放 files/ 也只是几十个测试的零头，
            # 但示范意义在这——可再生产物就该进 cache。
            ctx.cache.write_bytes("deps.png", buf.getvalue())
            mods["pillow_png"] = (
                f"✅ 生成 {len(buf.getvalue())} 字节 PNG"
                f"（cache/deps.png，{ctx.cache.size('deps.png')} 字节已落盘）"
            )
        except Exception as e:
            mods["pillow_png"] = f"❌ {type(e).__name__}: {e}"

        try:
            import requests

            mods["requests_session"] = f"✅ {requests.__version__}"
        except Exception as e:
            mods["requests_session"] = f"❌ {type(e).__name__}: {e}"

        ok = not any(isinstance(v, str) and v.startswith("❌") for v in mods.values())
        return {"ok": ok, "modules": mods}

    # ---- 路由参数 ----

    def echo(name, msg="hi"):
        return {"ok": True, "name": name, "msg": msg}

    def add(a, b=0):
        try:
            return {"ok": True, "sum": float(a) + float(b)}
        except (TypeError, ValueError):
            return {"ok": False, "error": "a 和 b 要是数字"}

    # ---- 注册 ----

    ctx.route.get("/kv", kv_test)
    ctx.route.get("/fs", fs_test)
    ctx.route.get("/db", db_test)
    ctx.route.get("/http", http_test)
    ctx.route.get("/notify", notify_test)
    ctx.route.get("/task", task_test)
    ctx.route.get("/port", port_test)
    ctx.route.get("/all", all_test)
    ctx.route.get("/echo/{name}", echo)
    ctx.route.post("/add", add)
    ctx.route.get("/deps", deps)

    # 每分钟记一次心跳：验证 interval 任务真的在跑，而且重载后不会翻倍
    def heartbeat():
        beats = ctx.kv.get("beats", 0) + 1
        ctx.kv.set("beats", beats)
        ctx.log.info(f"心跳 #{beats}")

    ctx.task.every("1m", heartbeat, name="心跳")

    ctx.log.info("lab 注册完成：11 条路由 + 1 个定时任务")
