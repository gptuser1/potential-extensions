# 跨扩展服务契约一览（自动生成）

> 由 `tools/gen_service_docs.py` 从各扩展 main.py 的 `.. service-api::` 围栏生成，**请勿手改**。

| 服务 | 稳定性 | 方法 | 说明 |
|---|---|---|---|
| `gh-mirror-bench.mirror` | beta | `best` | 返回最近一次真实 HTTP 测速选出的最优 GitHub 镜像前缀，供内核扩展下载器弱依赖使用 |
| `matplotlib-plot.draw` | stable | `draw` | 把一组 X/Y 数字用 Agg 后端画成折线图，同步返回 base64 PNG |
| `repl.run` | stable | `run_file`、`run` | 端内 Python 脚本/片段执行服务，复用持久命名空间 |

## `gh-mirror-bench.mirror`

返回最近一次真实 HTTP 测速选出的最优 GitHub 镜像前缀，供内核扩展下载器弱依赖使用

### `best() -> dict`

## `matplotlib-plot.draw`

把一组 X/Y 数字用 Agg 后端画成折线图，同步返回 base64 PNG

### `draw(x, y, title='', xlabel='', ylabel='', grid=False) -> dict`

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `x` | str | 是 | X 数据，空白或逗号分隔数字，如 '1 2 3' |
| `y` | str | 是 | Y 数据，格式同 x；点数须与 x 一致 |
| `title` | str | 否 | 图标题，超 80 字符截断 |
| `xlabel` | str | 否 | X 轴标签，超 40 字符截断 |
| `ylabel` | str | 否 | Y 轴标签，超 40 字符截断 |
| `grid` | bool/str | 否 | 真值(True/'1'/'true'/'yes'/'on')时显示网格 |

## `repl.run`

端内 Python 脚本/片段执行服务，复用持久命名空间

### `run_file(path) -> dict`

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | str | 是 | 以 / 开头的 vfs 虚拟绝对路径，如 /<卷名>/scripts/plot.py（卷名用 ctx.vfs.list('/') 查）；相对路径/越界/含 .. 一律转 {ok:false} |

### `run(code) -> dict`

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `code` | str | 是 | Python 源码字符串 |
