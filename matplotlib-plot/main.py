"""matplotlib 绘图扩展 — 手机上把一组数字画成折线图。

用 Agg 非交互后端在内存里出图，返回 base64 PNG（不返回原始 bytes，跨
WebView 不便），前端塞进 <img src="data:image/png;base64,..."> 显示。依赖
matplotlib 由 runtime pip 提供（见 manifest.json 的 deps）；库未安装时
APP 会禁止启用，页面不会 import 失败。

对外能力一览：
  * service：ctx.use("matplotlib-plot.draw").draw(...) 同步取回 PNG。
             ★ 对外契约（签名 / 返回 / 副作用 / 失败）见 SERVICE.md（由下方围栏块自动生成）★
  * HTTP   ：POST /draw（同 draw 逻辑）、GET /latest、GET /version。
  * shared ：matplotlib-plot.last 存「最近一张」元数据（不含图本体）。
  * bus    ：发布 matplotlib-plot.drawn，payload {points, at}。
  * fs     ：latest.png 落图本体。

分工纪律：service 要结果、bus 发通知、shared 留读模型、fs 放大对象。

.. service-api:: matplotlib-plot.draw
   service: matplotlib-plot.draw
   stability: stable
   summary: 把一组 X/Y 数字用 Agg 后端画成折线图，同步返回 base64 PNG
   permissions: {provider: [service], caller: [service]}
   methods:
     - name: draw
       signature: "draw(x, y, title='', xlabel='', ylabel='', grid=False) -> dict"
       desc: 用 Agg 后端把一组 X/Y 数字画成折线图，同步返回 PNG（base64）。HTTP 路由 POST /draw 与共用同一份逻辑。
       params:
         - {name: x, type: str, required: true, desc: "X 数据，空白或逗号分隔数字，如 '1 2 3'"}
         - {name: y, type: str, required: true, desc: "Y 数据，格式同 x；点数须与 x 一致"}
         - {name: title, type: str, required: false, desc: "图标题，超 80 字符截断"}
         - {name: xlabel, type: str, required: false, desc: "X 轴标签，超 40 字符截断"}
         - {name: ylabel, type: str, required: false, desc: "Y 轴标签，超 40 字符截断"}
         - {name: grid, type: bool/str, required: false, desc: "真值(True/'1'/'true'/'yes'/'on')时显示网格"}
       returns:
         success:
           example: {ok: true, image: "<base64 PNG，无 data: 前缀>", points: 3, at: 1700000000.0, title: "折线图"}
         failure:
           raises: false
           example: {ok: false, error: "X/Y 点数不一致：2 vs 3"}
       constraints: ["单次数据点上限 2000(MAX_POINTS)", "x/y 为空、含非数字、点数不一致都会 {ok:false}"]
   side_effects: {fs: "latest.png 落图本体", shared: "matplotlib-plot.last 存元数据(不含图本体)", bus: "发布 matplotlib-plot.drawn，payload {points, at}"}
   http_routes:
     - {method: GET, path: /latest, desc: "最近一张的 {ok, image, points, at, title}"}
     - {method: GET, path: /version, desc: "{ok, matplotlib: 版本}"}
   example: |
     res = ctx.use("matplotlib-plot.draw").draw(x="1 2 3 4", y="4 1 5 2", title="示例", grid=True)
     if res["ok"]:
         img_html = '<img src="data:image/png;base64,' + res["image"] + '">'
.. end-service-api::
"""

import base64
import io
import time

# Agg 是非交互后端：Android 没有显示服务器，不能开 GUI 窗口。
# 必须在 import pyplot 之前设置。
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# 单次绘图的数据点上限，防止超长输入把内存/看门狗拖垮。
MAX_POINTS = 2000

# 服务名 / 读模型 key / 通知 topic / 图本体路径。
SERVICE = "matplotlib-plot.draw"
LAST_KEY = "matplotlib-plot.last"
DRAWN_TOPIC = "matplotlib-plot.drawn"
LATEST_PNG = "latest.png"


def _parse_series(raw, label):
    """把空白/逗号分隔的数字串解析成 float 列表。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError(label + " 不能为空")
    parts = [p for p in text.replace(",", " ").split() if p]
    if len(parts) > MAX_POINTS:
        raise ValueError(f"{label} 最多 {MAX_POINTS} 个点")
    out = []
    for p in parts:
        try:
            out.append(float(p))
        except ValueError:
            raise ValueError(f"{label} 含有非数字：{p}")
    if not out:
        raise ValueError(label + " 至少要有一个数字")
    return out


def _plot(x_raw, y_raw, title, xlabel, ylabel, grid):
    xs = _parse_series(x_raw, "X 数据")
    ys = _parse_series(y_raw, "Y 数据")
    if len(xs) != len(ys):
        raise ValueError(f"X/Y 点数不一致：{len(xs)} vs {len(ys)}")

    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=110)
    try:
        ax.plot(xs, ys, marker="o", markersize=3, linewidth=1.8, color="#4C8DFF")
        title = str(title or "").strip()
        if title:
            ax.set_title(title[:80])
        xlabel = str(xlabel or "").strip()
        ylabel = str(ylabel or "").strip()
        if xlabel:
            ax.set_xlabel(xlabel[:40])
        if ylabel:
            ax.set_ylabel(ylabel[:40])
        if str(grid).lower() in ("1", "true", "yes", "on"):
            ax.grid(True, alpha=0.3)
        fig.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()
    finally:
        plt.close(fig)


def setup(ctx):
    def draw_core(x="", y="", title="", xlabel="", ylabel="", grid=False):
        """画折线图。统一返回 dict，HTTP 路由与扩展间服务共用这一份逻辑。

        返回 {ok, image(base64 png), points, at}，失败时 {ok, error}。
        """
        try:
            png = _plot(x, y, title, xlabel, ylabel, grid)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__ + ": " + str(e)}

        image = base64.b64encode(png).decode("ascii")
        points = len(str(x).replace(",", " ").split())
        at = time.time()
        result = {"ok": True, "image": image, "points": points, "at": at,
                  "title": str(title or "").strip()[:80]}

        # 副作用与返回值解耦：存图、留读模型、发通知各自独立。
        # 任何一步失败都只记日志，不能让已经画好的图返回失败。
        try:
            ctx.fs.write_bytes(LATEST_PNG, png)
        except Exception as e:
            ctx.log.warn("保存最新图失败：" + type(e).__name__ + ": " + str(e))
        try:
            # shared 只放元数据：单值上限 256 KB，base64 图本体塞进去会超限。
            ctx.shared.set(LAST_KEY, {
                "points": points,
                "at": at,
                "title": result["title"],
                "image": LATEST_PNG,
            })
        except Exception as e:
            ctx.log.warn("写入最近图读模型失败：" + type(e).__name__ + ": " + str(e))
        try:
            ctx.bus.publish(DRAWN_TOPIC, {"points": points, "at": at})
        except Exception as e:
            ctx.log.warn("发布绘图通知失败：" + type(e).__name__ + ": " + str(e))

        return result

    def draw_route(x="", y="", title="", xlabel="", ylabel="", grid=False):
        """HTTP /draw：把统一结果翻译成状态码 + 响应体。"""
        d = draw_core(x, y, title, xlabel, ylabel, grid)
        return (200 if d["ok"] else 400), d

    def latest():
        """本扩展页面读取「最近一张」：图本体在 fs，元数据在 shared。"""
        meta = None
        try:
            meta = ctx.shared.get(LAST_KEY)
        except Exception:
            meta = None
        try:
            png = ctx.fs.read_bytes(LATEST_PNG)
        except (OSError, PermissionError, ValueError):
            return {"ok": False, "error": "还没有图表"}
        out = {"ok": True, "image": base64.b64encode(png).decode("ascii")}
        if isinstance(meta, dict):
            out.update({
                "points": meta.get("points"),
                "at": meta.get("at"),
                "title": meta.get("title", ""),
            })
        return out

    def version():
        return {"ok": True, "matplotlib": matplotlib.__version__}

    ctx.route.post("/draw", draw_route)
    ctx.route.get("/latest", latest)
    ctx.route.get("/version", version)

    # 扩展间服务：repl 里 ctx.use("matplotlib-plot.draw").draw(...) 直接拿到结果。
    # 注册与调用都需要 service 权限，见 manifest.json。
    ctx.service.provide(SERVICE, {"draw": draw_core})
