# ai-assistant 文档索引

按需读取，别一次读完。写脚本前先读与你任务相关的小节。

| 文档 | 何时读 |
|---|---|
| `repl-env.md` | 任何时候写脚本前——解释器、可用库、matplotlib 用法、落盘/产物约定、错误排查 |
| `services.md` | 需要跨扩展调用时——全仓 `ctx.use(...)` 服务契约（签名/参数/返回/失败），自动生成 |

读取方式：调 `read_doc({path: "repl-env.md"})`，大文件用 `offset`/`limit` 分页。

> `services.md` 由各扩展 `main.py` 顶部 `.. service-api::` 围栏注释自动生成，
> 与 `SERVICE.md`、`services.registry.json` 同一事实源；接口变更只改注释再跑生成器。

约定速记：
- 脚本写到当前脚本目录（设置里的 script_dir；默认根下第一个可写卷的 `/scripts`）。根下卷名动态，先用 `ctx.vfs.list('/')` 查。
- 你只负责生成脚本，**不执行**；执行由用户在扩展页点按钮触发。
- 产物（图等）`savefig` 到脚本目录，用户去「Matplotlib 绘图」或产物目录看。
