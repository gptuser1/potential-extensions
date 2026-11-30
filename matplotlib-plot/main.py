"""matplotlib 绘图扩展 — 手机上把一组数字画成折线图。

移植自 Chaquopy 官方 matplotlib example（plot.py）：用 Agg 后端在内存里画图，
返回 PNG 字节。这里不返回原始 bytes（跨 WebView 不便），改成 base64 PNG，
前端直接塞进 <img src="data:image/png;base64,..."> 显示。

依赖 matplotlib 由 runtime pip 提供（见 manifest.json 的 deps）。本扩展本身
不含任何第三方库代码——库未安装时 APP 会禁止启用，页面不会import失败。
"""

import base64
import io

# Agg 是非交互后端：Android 没有显示服务器，不能开 GUI 窗口。
# 必须在 import pyplot 之前设置。
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# 单次绘图的数据点上限，防止超长输入把内存/看门狗拖垮。
MAX_POINTS = 2000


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
    def draw(x="", y="", title="", xlabel="", ylabel="", grid=False):
        """画折线图，返回 {ok, image(base64 png), points} 或错误。"""
        try:
            png = _plot(x, y, title, xlabel, ylabel, grid)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        except Exception as e:
            return 500, {"ok": False, "error": type(e).__name__ + ": " + str(e)}
        return {
            "ok": True,
            "image": base64.b64encode(png).decode("ascii"),
            "points": len(str(x).replace(",", " ").split()),
        }

    def version():
        return {"ok": True, "matplotlib": matplotlib.__version__}

    ctx.route.post("/draw", draw)
    ctx.route.get("/version", version)
