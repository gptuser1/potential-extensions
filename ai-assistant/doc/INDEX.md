# ai-assistant 文档索引

按需读取，别一次读完。写脚本前先读与你任务相关的小节。

| 文档 | 何时读 |
|---|---|
| `repl-env.md` | 任何时候写脚本前——解释器、可用库、matplotlib 用法、落盘/产物约定、错误排查 |

读取方式：调 `read_doc({path: "repl-env.md"})`，大文件用 `offset`/`limit` 分页。

约定速记：
- 脚本一律写到 `/home/scripts/<名字>.py`（vfs 共享卷，repl 同一棵树可见）。
- 你只负责生成脚本，**不执行**；执行由用户在扩展页点按钮触发。
- 产物（图等）`savefig` 到 `/home/scripts/`，用户去「Matplotlib 绘图」或产物目录看。
