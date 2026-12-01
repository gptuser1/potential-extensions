# matplotlib-plot 对外服务契约

本扩展通过 `ctx.service.provide` 对外暴露绘图能力。凡是别处用
`ctx.use("matplotlib-plot.draw")` 拿到的对象，其方法签名、返回值、副作用与
失败形态**以本文件为准**，不以保证在 `main.py` 注释或调用方代码里。

- 服务名：`matplotlib-plot.draw`
- 权限：提供方与调用方都需在 `manifest.json` 的 `permissions` 声明 `service`
- 发现：`ctx.list_services()` 可确认服务是否已注册
- 稳定性：稳定（1.x）

## 方法

### `draw(x, y, title="", xlabel="", ylabel="", grid=False) -> dict`

用 Agg 后端把一组 X/Y 数字画成折线图，同步返回 PNG（base64）。HTTP 路由
`POST /draw` 与本服务共用同一份逻辑，行为一致。

参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `x` | str | 是 | X 数据，空白或逗号分隔的数字，如 `"1 2 3"` 或 `"1,2,3"` |
| `y` | str | 是 | Y 数据，格式同 `x`；点数须与 `x` 一致 |
| `title` | str | 否 | 图标题，超 80 字符截断 |
| `xlabel` | str | 否 | X 轴标签，超 40 字符截断 |
| `ylabel` | str | 否 | Y 轴标签，超 40 字符截断 |
| `grid` | bool/str | 否 | 真值（`True` / `"1"` / `"true"` / `"yes"` / `"on"`）时显示网格 |

返回（成功）：

```json
{ "ok": true, "image": "<base64 PNG，无 data: 前缀>", "points": 3,
  "at": 1700000000.0, "title": "折线图" }
```

返回（失败，**不抛异常，HTTP 层映射到 400**）：

```json
{ "ok": false, "error": "X/Y 点数不一致：2 vs 3" }
```

约束：

- 单次数据点上限 2000（`MAX_POINTS`），超出报 `ValueError` 转成 `{ok:false}`。
- `x` / `y` 为空、含非数字、点数不一致都会失败，走 `{ok:false, error}`。

副作用（任何一步失败只记日志，**不影响 `draw` 的返回值**）：

- `fs`：`latest.png` 落图本体；
- `store`：key `matplotlib-plot.last` 存元数据（不含图本体，避免 256KB 上限）；
- `bus`：发布 topic `matplotlib-plot.drawn`，payload `{points, at}`。

## 调用示例

```python
# 在 repl 或其他扩展里
res = ctx.use("matplotlib-plot.draw").draw(
    x="1 2 3 4", y="4 1 5 2", title="示例", grid=True)
if res["ok"]:
    img_html = '<img src="data:image/png;base64,' + res["image"] + '">'
else:
    print("绘图失败：", res["error"])
```

## 相关只读接口（非 service，本扩展 HTTP 路由）

- `GET /latest` → 最近一张的 `{ok, image, points, at, title}`；
- `GET /version` → `{ok, matplotlib: "<版本>"}`。

这两个是页面自用路由，不保证作为跨扩展契约，可能随版本调整。
