"""matplotlib 绘图扩展 — 手机上把一组数字画成折线图。

移植自 Chaquopy 官方 matplotlib example（plot.py）：用 Agg 后端在内存里画图，
返回 PNG 字节。这里不返回原始 bytes（跨 WebView 不便），改成 base64 PNG，
前端直接塞进 <img src="data:image/png;base64,..."> 显示。

依赖 matplotlib 由 runtime pip 提供（见 manifest.json 的 deps）。本扩展本身
不含任何第三方库代码——库未安装时 APP 会禁止启用，页面不会 import 失败。

扩展间能力（本次新增）：
  * service：别的扩展（如 repl）用 ctx.use("matplotlib-plot.draw").draw(...) 同步取回 PNG。
  * store  ：写一份「最近一张」的读模型，只存元数据，不存图本体。
  * bus    ：发布 matplotlib-plot.drawn，供其他扩展订阅通知。
  * fs     ：图本体落在扩展私有持久目录，/latest 供本扩展页面读取。

分工纪律：service 要结果、bus 发通知、store 留读模型、fs 放大对象。
这样「在 repl 里画一张图、切到本扩展能看到」是同一套机制的直接结果，
不需要 repl import 本扩展，也不需要在两边各存一份数据。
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
            # store 只放元数据：单值上限 256 KB，base64 图本体塞进去会超限。
            ctx.store.set(LAST_KEY, {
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
        """本扩展页面读取「最近一张」：图本体在 fs，元数据在 store。"""
        meta = None
        try:
            meta = ctx.store.get(LAST_KEY)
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
