# AGENTS.md — Potential 扩展开发手顺（AI Agent 版）

> 本文件面向 AI coding agent，是人读版
> [Potential 主仓 docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)
> 的完整镜像：两边语义一致，本文件按「先契约、再接口、最后发布」重排，便于直接执行。
> 适用 Potential **0.7.3+**（命名挂载卷需要包含 `ctx.mount` 的内核）。

Potential 是 Android 上的可编程应用容器。一个扩展就是一个目录：

```
notes/
  manifest.json     清单：id、入口、权限、桌面提示
  main.py           Python 入口，必须提供 setup(ctx)
  web/index.html    可选：扩展界面
  icon.png          可选：图标
```

装进 `plugins/` 或通过主菜单导入 zip，桌面就会出现它。改代码后在设置页「管理扩展」里点「重载」即可生效，不用重新编译 APK。

---

## 0. 工作契约

### MUST

1. 一个扩展只放在一个顶层目录 `<id>/`。只改这个目录和根 `index.json`。
2. `id` = 目录名 = `manifest.json.id` = `index.json.extensions[].id`，正则：
   `^[a-z0-9][a-z0-9-]{0,62}$`。只能用小写字母、数字、连字符。
   **不要用要 import 的第三方包或标准库名当 id**（如 `matplotlib`、`numpy`、`json`）：
   内核会把 id 注册进 `sys.modules`，扩展里的 `import matplotlib` 会命中扩展自身，
   典型报错是 `module 'matplotlib' has no attribute 'use'`。
3. `index.json` 的 `files` 必须列出运行所需**全部**文件，且包含 `manifest.json`。
   没列出的文件 App 不会下载。
4. 改代码就同时升 `manifest.json.version` 和 `index.json` 里的同名 `version`，
   使用 `1.2.3` 形式（可带 `-beta.1` / `+build`）。不要复用旧版本号覆盖已发布内容。
5. `manifest.json` 是 UTF-8、JSON 合法；`id` / `name` / `version` / `entry` /
   `permissions` 五个必填字段齐全。
6. 用第三方库时在 `manifest.json` 和 `index.json` 条目**都**写 `deps`（包名数组），
   且只能来自允许的库：基线 `requests`/`pillow`，或设置页"可安装清单"里的包
   （`numpy`/`scipy`/`pandas`/`matplotlib`/`lxml`/`cryptography`/`zstandard`/
   `msgpack`/`cffi`/`pyyaml`）。App 负责检测与门控：缺库则不可获取/启用，
   扩展不要自己检测或安装。版本约束只提示、不强制比对。详见 §2.6。
7. 不提交密钥、token、用户数据、`data/`、`__pycache__`、`.git/`、日志。
8. 不 `import` 别的扩展。跨扩展通信用 `ctx.store` / `ctx.bus` / `ctx.service`。
9. 不把长任务放进 `setup()` 或同步 HTTP handler。单次扩展调用上限 **5 秒**。
10. 页面请求自己的 API 一律用相对路径：`fetch('api/...')`。
11. 新扩展复制 `remote-demo/` 的结构，但必须换掉 `id`、`name`、`version`、文案和图标。
12. 结束前跑 §13 的自检脚本，必须输出 `OK`。
13. 只声明真正用到的权限；权限只在加载时读一次，改了清单必须重载。

### NEVER

- 不要改别的扩展目录，不要重命名已发布的 `id`。
- 不要把大 JSON 塞进 `ctx.kv`；高频/大量数据用 `ctx.db`。
- 不要把敏感逻辑放前端：所有扩展页面共享同一个 localhost 源，前端不是安全边界。
- 不要直接暴露 Android / Java API（Activity、Context、Intent）；需要系统能力就让内核加接口。
- 不要在扩展里自己 `pip install` 或下载库；用 `deps` 声明，交给 App 的门控与设置页安装。
- 不要在 `setup()` 里死循环、做网络等待或长时间计算。
- 不要用绝对路径或 `../` 访问 `ctx.fs` / `ctx.cache` / `ctx.mount`，会被 `PermissionError` 拦下。
- 不要把唯一副本放进 `ctx.cache`，用户随时可能清缓存。

---

## 1. 快速开始

### 1.1 目录

```
hello/
  manifest.json
  main.py
  web/index.html
```

### 1.2 manifest.json

```json
{
  "id": "hello",
  "name": "问候",
  "version": "1.0.0",
  "entry": "main",
  "permissions": [],
  "web": "web/index.html",
  "color": "#4C8DFF",
  "description": "最小可用的扩展"
}
```

### 1.3 main.py

```python
def setup(ctx):
    def greet(name="世界"):
        return {"ok": True, "text": f"你好，{name}"}

    ctx.route.get("/greet", greet)
    ctx.log.info("问候扩展已加载")
```

- `setup(ctx)` 是唯一必须实现的函数，加载时调用一次。
- `ctx.route.get(path, handler)` 注册接口，实际地址是 `/ext/hello/api/greet`。
- handler 的参数按名字从路径、请求体、查询串里取；也可以直接返回 dict。

### 1.4 web/index.html

```html
<!doctype html>
<html lang="zh">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>问候</title>
</head>
<body>
  <input id="name" placeholder="名字">
  <button id="go">打招呼</button>
  <p id="out"></p>
  <script>
    document.querySelector('#go').onclick = async () => {
      const name = document.querySelector('#name').value || '世界';
      // 相对路径：页面在 /ext/hello/，所以这里请求 /ext/hello/api/greet
      const r = await fetch('api/greet?name=' + encodeURIComponent(name));
      const d = await r.json();
      document.querySelector('#out').textContent = d.text;
    };
  </script>
</body>
</html>
```

### 1.5 安装与重载

- 真机：主菜单 →「导入 zip」，选中打包好的 zip。
- 设置页 →「创建扩展」按步骤填写基本信息、`main.py`、`index.html`，最后确认生成；也可以只建纯后台扩展。
- 设置页 →「管理扩展」→「编辑代码」可直接修改入口 `.py`、`manifest.json` 和清单声明的页面；每次保存自动留一份备份。
- 电脑：把目录放进 `--plugins` 指定的目录，在主菜单点「重扫」。

### 1.6 电脑上开发

```bash
python3.10 tools/dev_server.py --port 31001 --plugins ./plugins --data ./data
```

打开 `http://127.0.0.1:31001/` 是桌面，`http://127.0.0.1:31001/ext/hello/` 是扩展页面。
沙箱里 `ctx.notify` 打印到终端；Android 专属能力不可用，但路由、KV、DB、总线、挂载卷等都能测。

### 1.7 仓库结构

```
index.json                 仓库清单，App 先读它
AGENTS.md                  本文件
README.md                  仓库说明
<id>/                      一个扩展一个目录
  manifest.json            必填
  main.py                  必填（entry 可指向别的模块）
  web/index.html           可选，有 web 字段才需要
  icon.svg                 可选，也可用 icon.png / icon.webp
```

`index.json` 结构：

```json
{
  "schema": 1,
  "name": "Potential 扩展仓库",
  "updated": "2026-11-30",
  "extensions": [
    {
      "id": "remote-demo",
      "name": "远端示例",
      "version": "1.0.0",
      "description": "一句话说明",
      "color": "#7C5CFF",
      "permissions": [],
      "deps": ["matplotlib"],
      "path": "remote-demo",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

- `path` 是扩展目录，通常等于 `id`。
- `files` 相对 `path`，路径不能是绝对路径、不能含 `..` 或空段。
- `manifest.json` 里的 `id` 必须与清单条目一致；`version` 必须同步。
- `deps` 可选，用第三方库时必填，且必须与 `manifest.json.deps` 一致（见 §2.7）。
- App 只下载选中扩展的 `files`，不会克隆整个仓库。

---

## 2. manifest.json 参考

### 2.1 字段

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `id` | 是 | string | `^[a-z0-9][a-z0-9-]{0,62}$`；必须等于目录名（zip 导入时按清单重命名） |
| `name` | 是 | string | 桌面显示名，不能为空 |
| `version` | 是 | string | `1.2.3` 形式，可带 `-beta.1` / `+build` 后缀 |
| `entry` | 是 | string | Python 入口模块，`main` 表示 `main.py` 或 `main/__init__.py` |
| `type` | 否 | string | `app`（默认，普通扩展）或 `theme`（主题包，不占桌面图标；见 2.6 与 THEMES.md） |
| `theme` | 否 | string | 主题包 CSS 路径，相对扩展根；配合 `type: theme` 使用 |
| `permissions` | 是 | array | 权限字符串数组，可为空 `[]` |
| `deps` | 否 | array | 运行时库依赖，如 `["matplotlib", "numpy==1.26.2"]`；详见 [2.7](#27-运行时库依赖) |
| `web` | 否 | string | 界面入口文件，相对扩展根；有它才会显示网页 |
| `icon` | 否 | string | 图标路径，相对扩展根 |
| `color` | 否 | string | 主题色 `#RRGGBB`，默认 `#4C8DFF` |
| `description` | 否 | string | 一句话说明，管理页显示 |
| `shortcuts` | 否 | array | 长按菜单直达项，最多 12 条 |
| `desktop` | 否 | object | 桌面提示：`{"card": "/card", "group": "工具"}` |

### 2.2 图标

按顺序查找第一个存在的文件：

1. `icon` 字段指定的路径
2. `icon.png`
3. `icon.webp`
4. `icon.svg`
5. `web/icon.png`
6. `web/icon.svg`

支持 png / jpg / jpeg / webp / svg，单文件不超过 **512 KB**。SVG 直接交给 WebView 渲染。
`icon` 不存在不会阻断加载，只是桌面显示默认图标。

### 2.3 快捷方式

```json
"shortcuts": [
  {"name": "新建", "path": "/?new=1"},
  {"name": "搜索", "path": "/search.html"}
]
```

- 长按桌面图标弹出，最多 12 条。
- `path` 是扩展页面内的路径，不是 API 路径；可以带查询串。
- 点击后打开 `/ext/<id><path>`，页面自己读 `location.search` 处理。

### 2.4 桌面卡片

```json
"desktop": {"card": "/card", "group": "工具"}
```

- `card` 必须是以 `/` 开头的路由路径，桌面会以 `GET` 调用它。
- 卡片 handler 返回 `{"value": ..., "hint": ..., "title": ...}`，桌面取这三个字段。
- `group` 只是安装时的分组建议，用户拖动后以用户布局为准。

### 2.5 清单校验

清单错误会让扩展进入 `invalid`，不会 import 代码。常见错误：

- 缺少必填字段、JSON 语法错误、UTF-8 编码错误
- `id` 格式不对或与目录名不一致
- `entry` 找不到对应 `.py` / `__init__.py`
- `web` 指向不存在的文件
- `permissions` 不是字符串数组

错误原因会显示在扩展页面和设置页里。

### 2.6 主题包（`type=theme`）

主题包是纯 CSS，不占桌面图标，装后在「设置 → 个性化 → 主题包」选中即覆盖桌面样式。
需要内核 **0.7.3+**。

1. `id` 用 `theme-<名字>`，仍须满足 §0 的正则。
2. 目录放三份文件：`manifest.json`、`theme.css`、`main.py`。
3. 清单写 `"type": "theme"` + `"theme": "theme.css"`；`entry` 仍填 `main`，
   `main.py` 用空 `setup(ctx): pass` 占位；`permissions` 用 `[]`。
4. `theme.css` 注入在内置样式之后，同名规则天然覆盖。优先只覆写变量。
5. `index.json` 加条目，`"type": "theme"`，`files` 必须含 `theme.css`。
6. 到 App「设置 → 个性化 → 主题包」选中验证，选「内置」回落默认样式。

变量层（推荐）：`--bg` `--panel` `--panel2` `--line`、`--text` `--dim` `--accent`、
`--ok` `--warn` `--err`、`--glass` `--glass-bd`、`--glow1` `--glow2`、
`--pane-radius` `--pane-blur` `--pane-sat`、`--pane-pad` `--pane-gap`。

选择器层：`.grp`、`.gh`、`.grid` / `.grid.listview`、`.ti`、`.tn` / `.tsub`、
`.card`、`.edbar`、`header`。

约束：注入前内核会断开 `</style`、去掉 `@import` 与 `expression/javascript:`，
单个 CSS 上限 **256 KB**。主题被禁用或移除后自动回落内置样式。
完整规范见主仓 [`docs/THEMES.md`](https://github.com/gptuser1/potential/blob/main/docs/THEMES.md)。

### 2.7 运行时库依赖

扩展用第三方库时在 `manifest.json` 和 `index.json` 条目**都**声明 `deps`：

```json
"deps": ["matplotlib", "numpy==1.26.2"]
```

- **允许的库**：基线 `requests` / `pillow`（随 APK 内置），以及设置页"可安装清单"
  里的包（`numpy`、`scipy`、`pandas`、`matplotlib`、`lxml`、`cryptography`、
  `zstandard`、`msgpack`、`cffi`、`pyyaml`，以 APP 的 `pkgmgr.VERIFIED` 为准）。
  写别的名字算"未知库"，扩展无法启用。
- **版本约束**（`==1.26.2`）仅用于提示，不强制比对；全局单版本，以 APP 清单为准。
- **门控由 App 做**：获取前检查 `index.json.deps`（缺库拒绝获取）、启用时再查
  `manifest.json.deps`（缺库拒绝启用）、加载时兜底（缺库不 import）。
  **扩展不要自己检测、不要自己 pip install**。
- 装齐库后刷新页面即可启用，无需重装扩展。
- 带 `.so` 的原生库（matplotlib/numpy 等）由 App 预加载依赖，兼容性以真机为准。
  参考实现：`matplotlib-plot/`（Agg 后端出 PNG，前端 `<img src="data:image/png;base64,...">`）。

---

## 3. 生命周期

### 3.1 setup 与 teardown

```python
def setup(ctx):
    ctx.route.get("/state", state)
    ctx.task.every("5m", tick, name="轮询")

def teardown(ctx=None):
    # 可选。路由、任务、端口、总线订阅、服务注册由内核自动撤销，
    # 这里只处理你自己创建的线程、连接、临时文件。
    pass
```

- `setup(ctx)`：加载时调用；在这里注册路由、订阅、任务、服务。
- `teardown`：卸载 / 重载 / 停止前调用；不要依赖它做关键数据落盘。
- `setup` 应该很快。不要在 `setup` 里做网络请求、死循环或长时间计算，否则加载会被卡住。
- `setup` 里抛异常 → 扩展进入 `error`，页面显示 traceback。

### 3.2 状态

| 状态 | 含义 | 页面访问会怎样 |
|---|---|---|
| `idle` | 还没加载 | 自动加载 |
| `running` | 已加载 | 正常服务 |
| `error` | 加载或调用出错 | 显示错误页，不自动重试 |
| `invalid` | 清单不合法 | 显示清单错误页 |
| `stopped` | 被看门狗或用户停止 | 显示「扩展已停止」，**不会自动拉起**，只能手动「加载 / 重载」 |

### 3.3 看门狗

扩展的一次 HTTP 调用、总线回调、定时任务、卡片调用默认有 **5 秒**上限。超时后：

1. 内核 dump 调用栈并中断该调用；
2. 扩展被 teardown、摘掉模块，状态变成 `stopped`；
3. HTTP 返回 504，页面提示超时；
4. 其他扩展与桌面继续工作。

因此：

- 不要在 HTTP handler 里做超过 5 秒的同步工作。长任务请起线程或注册定时任务后立刻返回。
- `setup()` 里的死循环不在看门狗范围内；它会卡住加载。
- 阻塞在 C 扩展里的代码只能等回到 Python 字节码后才会被中断。

### 3.4 代码与数据分离

扩展代码在 `plugins/<id>/`，数据在 `filesDir/extdata/<id>/`。
重新导入 zip 只替换代码，不碰数据；删除扩展默认也保留数据。

### 3.5 不要直接 import 别的扩展

扩展之间用 `ctx.store`（共享状态）、`ctx.bus`（事件）、`ctx.service`（同步调用）通信。
直接 `import other` 会把两个扩展的加载顺序、卸载和版本绑死。

---

## 4. 数据目录与限制

### 4.1 目录

| 路径 | 用途 | 卸载扩展时 |
|---|---|---|
| `plugins/<id>/` | 代码、页面、图标 | 删除（或备份） |
| `extdata/<id>/kv.json` | `ctx.kv` 的 JSON 文件 | 保留 |
| `extdata/<id>/data.sqlite3` | `ctx.db` 的 SQLite | 保留 |
| `extdata/<id>/files/` | `ctx.fs` 的用户文件 | 保留 |
| `extdata/<id>/cache/` | `ctx.cache` 的可再生文件 | 保留，可一键清 |
| `logs/<id>.log` | 扩展日志 | 保留，可清 |

`ctx.fs` 和 `ctx.cache` 是同一个 FS 类，只是根目录不同。
`cache/` 里的东西随时可能被用户在「存储」里清掉，不要放唯一副本。

### 4.2 限制

| 项 | 上限 |
|---|---|
| 导入 zip | 32 MB，最多 3000 个文件，解压后 96 MB |
| 编辑器单文件 | 512 KB |
| `ctx.fs` 单次读取 | 64 MB |
| `ctx.kv` 整份 | 4 MB |
| `ctx.store` 单值 | 256 KB，key 最长 200 字符 |
| 请求体 | 40 MB |
| 定时任务并发 | 4 个线程 |
| 一次扩展调用 | 5 秒（看门狗） |

---

## 5. ctx 接口

`setup(ctx)` 拿到的 `ctx` 是所有能力的入口。

### 5.1 基础

| 成员 | 说明 |
|---|---|
| `ctx.id` | 扩展 id |
| `ctx.kernel` | 内核版本字符串 |
| `ctx.log` | 日志对象，见 5.13 |
| `ctx.permissions` | 已声明的权限元组 |
| `ctx.can(perm)` | 是否声明了某项权限，返回 bool |
| `ctx.data_dir` | 数据目录绝对路径（一般不需要直接用） |
| `ctx.device` | 设备信息 dict，见 5.13 |
| `ctx.kv` | 私有键值，见 5.2 |
| `ctx.fs` / `ctx.cache` | 私有文件，见 5.3 |
| `ctx.db` | 私有 SQLite，见 5.4 |
| `ctx.route` | HTTP 路由，见 5.9 |
| `ctx.http` | 出站 HTTP（需 `net`），见 5.5 |
| `ctx.notify` | 通知（需 `notify`），见 5.6 |
| `ctx.task` | 定时任务（需 `task`），见 5.7 |
| `ctx.port` | 端口申请（需 `port`），见 5.8 |
| `ctx.store` | 跨扩展 KV（需 `store`），见 5.10 |
| `ctx.bus` | 事件总线（需 `bus`），见 5.11 |
| `ctx.service` / `ctx.use` | 跨扩展同步调用（需 `service`），见 5.12 |
| `ctx.mount` | 命名挂载卷（需 `storage`），见 5.14 |

没有声明权限时，对应对象是一个「替身」：第一次访问方法就抛 `PermissionError`，
错误信息会告诉你该在 `manifest.json` 里加哪个权限。

### 5.2 ctx.kv：私有键值

一个扩展一个 `kv.json`，值必须能 JSON 序列化，整份上限 **4 MB**。
每次 `set` 都会原子落盘，适合设置项、上次位置、少量缓存；高频数据用 `ctx.db`。

```python
ctx.kv.set("theme", "dark")
ctx.kv.get("theme", "light")      # 取不到返回默认值
ctx.kv.has("theme")
ctx.kv.keys()                     # ["theme"]
ctx.kv.items()                    # [(key, value)]
ctx.kv.all()                      # dict 副本
ctx.kv.update({"a": 1, "b": 2})
ctx.kv.delete("theme")            # bool
ctx.kv.pop("theme", None)
ctx.kv.clear()
len(ctx.kv)
```

也支持下标：`ctx.kv["theme"]`、`ctx.kv["theme"] = "dark"`、`del ctx.kv["theme"]`。

### 5.3 ctx.fs / ctx.cache：私有文件

所有路径都是相对根目录的；绝对路径、`../`、符号链接越界都会被 `PermissionError` 拦下。

```python
ctx.fs.write_text("notes/a.md", "# 标题")
ctx.fs.read_text("notes/a.md")
ctx.fs.write_bytes("img/a.png", data)
ctx.fs.read_bytes("img/a.png")
ctx.fs.write_json("config.json", {"a": 1}, indent=2)
ctx.fs.read_json("config.json", default={})
ctx.fs.append_text("log.txt", "一行\n")

ctx.fs.exists("notes/a.md")
ctx.fs.is_file("notes/a.md")
ctx.fs.is_dir("notes")
ctx.fs.size("notes/a.md")
ctx.fs.list("")                   # [{name, dir, size, mtime}]
ctx.fs.list("notes")

ctx.fs.mkdir("notes/archive")
ctx.fs.rename("notes/a.md", "notes/b.md")
ctx.fs.copy("notes/b.md", "notes/backup.md")
ctx.fs.remove("notes/backup.md")  # 目录会递归删除
ctx.fs.path("notes/b.md")         # 绝对路径，给需要真实路径的库用
ctx.fs.usage()                    # {"bytes": ..., "files": ...}
```

`ctx.cache` 的用法完全一样，根目录是 `cache/`。

### 5.4 ctx.db：私有 SQLite

一个扩展一个文件，自动开 WAL，每线程一个连接。不做 ORM，直接写 SQL。

```python
ctx.db.execute(
    "CREATE TABLE IF NOT EXISTS notes ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "title TEXT NOT NULL, "
    "created INTEGER NOT NULL)"
)

res = ctx.db.execute(
    "INSERT INTO notes (title, created) VALUES (?, ?)", ("买菜", 1730000000)
)
# {"rows": 1, "lastrowid": 1}

ctx.db.executemany(
    "INSERT INTO notes (title, created) VALUES (?, ?)",
    [("写文档", 1730000001), ("跑步", 1730000002)],
)

rows = ctx.db.query("SELECT * FROM notes ORDER BY id DESC")  # list[dict]
one = ctx.db.query_one("SELECT * FROM notes WHERE id = ?", (1,))
count = ctx.db.scalar("SELECT COUNT(*) FROM notes", default=0)

ctx.db.tables()                # 表名列表
ctx.db.columns("notes")        # 列名列表
ctx.db.vacuum()
ctx.db.usage()                 # {"bytes": ..., "file": ...}
```

`execute` / `executemany` / `script` 会自动 commit；当前没有显式事务方法，
需要跨语句事务时把写操作合并成一条 SQL，或接受逐条提交。

### 5.5 ctx.http：出站 HTTP

需要 `"permissions": ["net"]`。

```python
r = ctx.http.get("https://api.example.com/items", params={"page": 1})
r.status          # int
r.ok              # bool
r.text            # str
r.content         # bytes
r.headers         # dict
r.json()          # 解析 JSON
r.raise_for_status()

ctx.http.post("https://api.example.com/items", json={"title": "x"})
ctx.http.put(url, data=b"...", headers={"X-Token": "..."})
ctx.http.delete(url)
ctx.http.request("PATCH", url, json={...})
```

- 只支持 `http://` / `https://`。
- 默认超时 `(连接 5s, 读取 15s)`，可以传 `timeout=`。
- `GET` / `HEAD` / `OPTIONS` 对 5xx 自动重试 2 次；`POST` 不自动重试，避免重复副作用。
- 抛出的异常是 `TimeoutError` / `ConnectionError`，不是 requests 的异常类型。

### 5.6 ctx.notify：通知

需要 `"permissions": ["notify"]`。

```python
ctx.notify("日报", "今天完成了 3 项")
ctx.notify.send("日报", "今天完成了 3 项", tag="daily")
ctx.notify.cancel("daily")
ctx.notify.cancel()          # 撤销该扩展的默认通知
```

- 返回 `True` / `False`；系统权限被拒、渠道被关时返回 `False`，不抛异常。
- 未声明 `notify` 权限时，调用点会抛 `PermissionError`。
- 同一个 `tag` 会覆盖上一条；不传 `tag` 时用扩展 id。
- 点击通知总是打开该扩展的首页，不会带具体路径。
- Android 13+ 需要用户在系统里授予通知权限；扩展无法代用户授权。

### 5.7 ctx.task：定时任务

需要 `"permissions": ["task"]`。任务定义不持久化，每次 `setup` 重新注册；
扩展卸载 / 重载时自动撤销。

```python
# 每 30 秒
job1 = ctx.task.every(30, tick)
job2 = ctx.task.every("5m", tick, name="五分钟轮询")

# 每天 21:30（本机时区）
job3 = ctx.task.cron("30 21 * * *", daily_report, name="日报")

# 下一个 09:00，或指定 datetime
job4 = ctx.task.at("09:00", morning)
job5 = ctx.task.at(datetime(2027, 1, 1, 0, 0), new_year)

ctx.task.cancel(job3)
ctx.task.cancel_all()
ctx.task.list()      # [{id, owner, kind, spec, name, nextAt, runs, errors, ...}]
```

间隔写法：数字（秒）、`30s`、`5m`、`2h`、`1d`。

cron 是五字段：`分 时 日 月 周`，支持 `*`、`*/n`、`a,b`、`a-b`、`a-b/n`。
周字段 0 和 7 都是周日。**日和周的语义是 AND**：`0 9 1 * 1` 表示「每月 1 号且是周一」，
不是「1 号或周一」。

行为约定：

- 错过超过 60 秒的周期任务不补跑，直接跳到下一个周期。
- 任务在 4 个线程的池里执行，彼此不阻塞。
- 一次任务执行超过 5 秒会被看门狗中断，扩展被停止。
- 进程被杀后任务不会在后台继续；下次启动重新 `setup` 才会恢复。
  v1 没有 WorkManager 兜底，重要任务请在打开 App 时补算。

### 5.8 ctx.port：端口

需要 `"permissions": ["port"]`。只分配和登记，不替你 bind。

```python
port = ctx.port.acquire()           # 自动分配 31001–31999
port = ctx.port.acquire(31234)      # 指定优先端口；被占则顺延
ctx.port.list()                     # [{"port": 31234, "owner": "myext"}]
ctx.port.release(port)
```

扩展卸载时自动归还。绕过 `ctx.port` 直接 `socket.bind` 会在日志里留下未登记警告。

### 5.9 ctx.route：HTTP 接口

```python
ctx.route.get("/items", list_items)
ctx.route.post("/items", add_item)
ctx.route.put("/items/{id}", update_item)
ctx.route.delete("/items/{id}", delete_item)
```

对外地址：`/ext/<id>/api<path>`。例如 `/items` → `/ext/notes/api/items`。

**参数注入**：按 handler 的参数名，优先级为

1. 路径参数（`{id}` 或 `<id>`）
2. JSON 请求体字段
3. 查询参数
4. 参数默认值

```python
def add_item(title, amount=0):
    ...

ctx.route.post("/items", add_item)
# POST /ext/notes/api/items  {"title":"买菜","amount":32.5}
# → add_item("买菜", 32.5)
```

需要完整请求时，把参数命名为 `request` 或 `req`：

```python
def upload(request):
    request.method      # "POST"
    request.path        # "/upload"
    request.params      # 路径参数 dict
    request.query       # 查询参数 dict（同名只取第一个）
    request.body        # 解析后的 JSON（解析失败为 None）
    request.raw         # 原始 bytes
    request.headers     # dict
```

**返回值**：

| 返回 | 响应 |
|---|---|
| `dict` / `list` | JSON 200 |
| `str` | text/plain 200 |
| `None` | `{"ok": true}` |
| `(status, dict/list/str)` | 指定状态码 |
| 抛异常 | JSON 500，异常写入扩展日志 |
| 超过 5 秒 | JSON 504，扩展被停止 |

同一个 method + path 重复注册时，先注册的优先。

### 5.10 ctx.store：跨扩展共享 KV

需要 `"permissions": ["store"]`。全局一个 SQLite 表，值存 JSON。
写和删只能操作自己的前缀 `<id>.`；读不限。

```python
ctx.store.set("notes.last", {"id": 3})     # 实际 key 是 notes.last
ctx.store.get("notes.last")
ctx.store.get("other.total", 0)            # 可以读别人的
ctx.store.has("other.total")
ctx.store.delete("notes.last")

ctx.store.keys()                           # 所有 key
ctx.store.keys("notes.")                   # 按前缀
ctx.store.items("notes.")
ctx.store.mine()                           # 自己前缀下的所有键值
ctx.store.prefix                           # "notes."
```

限制：单值 JSON 后不超过 **256 KB**；key 最长 **200 字符**，
不能有首尾空白或控制字符。

### 5.11 ctx.bus：事件总线

需要 `"permissions": ["bus"]`。进程内、异步、at-most-once，不持久化。

```python
def on_tick(payload):
    ctx.log.info(f"收到 {payload}")

sub = ctx.bus.on("demo.tick", on_tick)     # 返回订阅 id
ctx.bus.on("demo.*", on_any_demo)          # 末尾通配
ctx.bus.on("*", on_everything)

ctx.bus.publish("demo.tick", {"n": 1})     # 返回此刻匹配的订阅者数量
ctx.bus.off(sub)
ctx.bus.subscribers("demo.tick")           # [{"id":..., "pattern":..., "owner":...}]
```

topic 规则：

- 不能为空、不能含空白，最长 120 字符。
- 订阅模式只支持末尾通配：`*` 匹配全部，`demo.*` 匹配 `demo` 和 `demo.x.y`。
- 中间通配 `a.*.c` 不允许。

投递语义：

- `publish` 立即返回，派发在自己的线程里做。
- 一个订阅者抛异常或超时，不影响其他订阅者。
- 队列上限 1024 条，满了丢最旧的事件。
- 进程退出时队列中的事件丢失。

### 5.12 ctx.service：跨扩展同步调用

需要 `"permissions": ["service"]`。

提供方：

```python
def setup(ctx):
    def total():
        return ctx.kv.get("total", 0)

    ctx.service.provide("ledger.api", {"total": total, "add": add})
```

调用方：

```python
ledger = ctx.use("ledger.api")     # 等价于 ctx.service.use(...)
ledger.total()                     # 同步执行，直接拿到返回值
ledger.add(10)
ctx.list_services()                # 当前所有服务
ctx.service.withdraw("ledger.api")
```

规则：

- 服务名由字母、数字、点、连字符、下划线组成，以字母开头，最长 64。
- 同名服务不能重复注册，后注册者会报错。
- 调用在调用方线程同步执行；提供方抛异常会变成 `ServiceError`。
- 服务不存在抛 `ServiceNotFound`（`LookupError` 子类）。
- 代理按名字现查，提供方重载后调用方手里的代理仍然有效。
- 一个服务可以调用的方法 = 对象的公开可调用属性，或者 dict 里的公开可调用值。

### 5.13 设备、日志与其他

```python
ctx.device
# Android:
# {"model": "Pixel 7", "brand": "google", "manufacturer": "Google",
#  "sdk": 34, "release": "14"}
# 沙箱: {"model": "...", "brand": "sandbox", "sdk": 0, "platform": "linux"}

ctx.log.debug("...")
ctx.log.info("...")
ctx.log.warn("...")
ctx.log.error("...")
ctx.log.exception("出错了")        # 附带当前 traceback
```

日志每个扩展一个文件，超过 256 KB 自动砍掉前一半；设置页「管理扩展」可以看最近 200 行。

`ctx.list_subscribers(topic)` 是 `ctx.bus.subscribers(topic)` 的短入口（仍需 `bus` 权限）。

### 5.14 ctx.mount：命名挂载卷

需要 `"permissions": ["storage"]`。

用户在「设置 → 挂载卷」里通过系统授权选一个文件夹，起一个卷名。卷名只能用英文、数字、
下划线和减号（1–32 个字符），添加后可在设置页重命名。扩展只看到卷名和相对路径，
拿不到真实路径，也拼不出授权范围之外的地址：

```python
ctx.mount.names()                    # ["photos", "docs"]
ctx.mount.has("photos")
vol = ctx.mount.get("photos")        # 拿到一个和 ctx.fs 同构的对象

vol.read_text("2024/summer/a.txt")
vol.list("2024")                     # [{name, dir, size, mtime}, ...]
vol.write_text("2024/note.txt", "hi")   # 只读卷会抛 PermissionError
vol.exists("a.jpg"); vol.is_dir("2024"); vol.size("a.jpg")
vol.mkdir("backup"); vol.remove("old.txt")
vol.walk("")                         # 递归遍历，目录/文件同一接口
```

`get()` 返回的对象满足和 `ctx.fs` 一样的读写接口（`read_text` / `write_json` / `list` /
`mkdir` … 见 5.3），所以同一段文件处理代码可以在私有区和挂载卷之间互换。

约定：

- 卷名只允许 `A–Z a–z 0–9 _ -`，长度 1–32；重名会加 `-2`、`-3` 后缀。
- 路径只接受相对形式；绝对路径、`..`、控制字符一律 `PermissionError`。
- 卷默认是只读；在设置页可切为可写。
- 卷不存在、授权被系统收回时，`get()` 返回一个替身对象，在**调用点**抛
  `PermissionError` 并提示去重新授权——不会静默返回空内容。
- 挂载配置存在 `mounts.json`，随「备份与恢复」一起迁移。
- treeUri 的持久化权限由系统保存，用户可在系统设置里随时收回。

在 manifest 里加权限：

```json
"permissions": ["storage"]
```

---

## 6. 网页端

### 6.1 页面如何被服务

- `/ext/<id>/` 返回清单里 `web` 指向的文件。
- 其他路径先按扩展根目录找，再按 `web/` 目录找。所以 `web/index.html` 里写
  `style.css`、`app.js`、`icon.png` 都能直接加载。
- 目录路径会自动找该目录下的 `index.html`。
- 所有响应都带 `Cache-Control: no-store`，改完刷新即见。
- 以下内容不会被静态服务：`data/`、`__pycache__`、`.backup`、`.git`、
  所有 `.py` / `.pyc` / `.pyo` / `.pyd`。
- **扩展目录里其余文件都是公开可读的**，包括 `manifest.json`。不要把密钥、口令写进
  静态文件；需要保密的数据放在 `extdata` 里，由 Python 接口决定给不给。

### 6.2 调用自己的 API

页面在 `/ext/notes/`，用相对路径：

```js
const r = await fetch('api/items');
const data = await r.json();
```

等价于 `fetch('/ext/notes/api/items')`。建议统一封一个 `api()`：

```js
async function api(path, opt = {}) {
  const r = await fetch(path, {
    headers: {'Content-Type': 'application/json'},
    ...opt,
  });
  const d = await r.json();
  if (!r.ok || d.ok === false) throw new Error(d.error || ('HTTP ' + r.status));
  return d;
}
```

### 6.3 window.Shell 桥

扩展页面里有 `window.Shell`（由宿主注入），但不是所有方法都可用：

| 方法 | 扩展页可用 | 说明 |
|---|---|---|
| `Shell.open(id, path)` | 是 | 打开另一个扩展的页面，例如 `Shell.open('pulse', '/')` |
| `Shell.back()` | 是 | 返回上一个 WebView（等价于系统返回） |
| `Shell.version()` | 是 | 返回内核 / Python / 平台状态字符串 |
| `Shell.pickZip()` | 否 | 桌面专用，扩展页调用无效 |
| `Shell.pickMount()` | 否 | 桌面专用，发起目录授权，扩展页调用无效 |
| `Shell.pickBackup()` | 否 | 桌面专用，扩展页调用无效 |
| `Shell.restartKernel()` | 否 | 桌面专用，扩展页调用无效 |
| `Shell.clearWebCache()` | 否 | 桌面专用，扩展页调用无效 |

`Shell.open` 应该走桥而不是 `location.href = '/ext/other/'`：后者会绕过宿主的扩展隔离，
A 的 WebView 里可能加载 B 的页面。

### 6.4 页面栈与返回

每个扩展一个独立 WebView 和独立历史栈。桌面点图标 → 打开扩展；扩展里 `Shell.open`
另一个扩展 → 新 WebView；系统返回 → 逐层退回。不要在页面里试图操作宿主的返回栈。

### 6.5 同源提醒

所有扩展页面共享同一个 `http://127.0.0.1:<port>` 源。这意味着 A 的页面可以
`fetch('/ext/b/api/...')`、读取 B 的公开静态文件。内核没有在浏览器层做扩展间鉴权，
隔离边界在 Python 侧：不要在前端放敏感逻辑，后端接口自己校验。

### 6.6 通知点击

通知点击打开 `/ext/<id>/` 首页，不带路径参数。如果需要跳到具体页面，把目标写在
`ctx.kv`，页面加载时读出来再跳。

---

## 7. 权限

| 权限 | 解锁 | 不声明的表现 |
|---|---|---|
| `net` | `ctx.http` | 访问即 `PermissionError` |
| `notify` | `ctx.notify` | 同上 |
| `task` | `ctx.task` | 同上 |
| `port` | `ctx.port` | 同上 |
| `store` | `ctx.store` | 同上 |
| `bus` | `ctx.bus` | 同上 |
| `service` | `ctx.service` / `ctx.use` | 同上 |
| `storage` | `ctx.mount`（用户授权的挂载卷） | 同上 |

不需要声明的：`ctx.kv`、`ctx.fs`、`ctx.cache`、`ctx.db`、`ctx.route`、`ctx.device`、`ctx.log`。

权限只在加载时读一次；改了 `manifest.json` 需要重载扩展。未声明的权限不能靠运行时判断绕过，
`ctx.can()` 只用于提前分流。

---

## 8. 完整示例：便签

一个带 KV 持久化、列表 / 新建 / 删除、桌面卡片和快捷方式的扩展。

### 8.1 manifest.json

```json
{
  "id": "notes",
  "name": "便签",
  "version": "1.0.0",
  "entry": "main",
  "permissions": [],
  "web": "web/index.html",
  "color": "#F5A623",
  "description": "最小可用的便签，演示 route + kv + 卡片",
  "shortcuts": [
    {"name": "新建", "path": "/?new=1"}
  ],
  "desktop": {
    "card": "/card",
    "group": "工具"
  }
}
```

### 8.2 main.py

```python
import time


def setup(ctx):
    def items():
        return ctx.kv.get("items", [])

    def list_items():
        return {"ok": True, "items": items()}

    def add_item(title):
        title = str(title or "").strip()
        if not title:
            return 400, {"ok": False, "error": "title 不能为空"}

        rows = items()
        rows.insert(0, {
            "id": int(time.time() * 1000),
            "title": title[:200],
            "at": int(time.time()),
        })
        rows = rows[:200]
        ctx.kv.set("items", rows)
        return {"ok": True, "items": rows}

    def remove_item(item_id):
        rows = [x for x in items() if str(x["id"]) != str(item_id)]
        ctx.kv.set("items", rows)
        return {"ok": True, "items": rows}

    def card():
        return {"value": len(items()), "hint": "条便签"}

    ctx.route.get("/items", list_items)
    ctx.route.post("/items", add_item)
    ctx.route.delete("/items/{item_id}", remove_item)
    ctx.route.get("/card", card)
```

路径参数名是 `item_id`，所以 handler 也写 `item_id`；写成 `id` 会遮蔽内置函数，不推荐。

### 8.3 web/index.html

```html
<!doctype html>
<html lang="zh">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>便签</title>
  <style>
    body { font: 15px/1.5 system-ui, sans-serif; margin: 0; padding: 16px;
           background: #12161c; color: #e8ecf2; }
    .row { display: flex; gap: 8px; margin-bottom: 12px; }
    input { flex: 1; padding: 10px; border-radius: 8px; border: 1px solid #2a3441;
            background: #1a212b; color: inherit; }
    button { padding: 10px 14px; border-radius: 8px; border: 0;
             background: #4c8dff; color: white; }
    li { display: flex; justify-content: space-between; align-items: center;
         padding: 10px 0; border-bottom: 1px solid #232c38; }
    li button { background: transparent; color: #ff6b6b; padding: 6px; }
    .empty { color: #7f8b99; text-align: center; padding: 32px 0; }
  </style>
</head>
<body>
  <div class="row">
    <input id="title" placeholder="写点什么">
    <button id="add">添加</button>
  </div>
  <ul id="list"></ul>

  <script>
    const $ = s => document.querySelector(s);

    async function api(path, opt = {}) {
      const r = await fetch(path, {
        headers: {'Content-Type': 'application/json'},
        ...opt,
      });
      const d = await r.json();
      if (!r.ok || d.ok === false) throw new Error(d.error || ('HTTP ' + r.status));
      return d;
    }

    function esc(s) {
      return String(s).replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      })[c]);
    }

    function render(items) {
      if (!items.length) {
        $('#list').innerHTML = '<div class="empty">还没有便签</div>';
        return;
      }
      $('#list').innerHTML = items.map(x => (
        '<li><span>' + esc(x.title) + '</span>' +
        '<button data-id="' + x.id + '">删除</button></li>'
      )).join('');
    }

    async function load() {
      const d = await api('api/items');
      render(d.items);
    }

    $('#add').onclick = async () => {
      const title = $('#title').value.trim();
      if (!title) return;
      try {
        const d = await api('api/items', {
          method: 'POST',
          body: JSON.stringify({title}),
        });
        $('#title').value = '';
        render(d.items);
      } catch (e) {
        alert(e.message);
      }
    };

    $('#list').onclick = async e => {
      const id = e.target.dataset.id;
      if (!id) return;
      const d = await api('api/items/' + encodeURIComponent(id), {method: 'DELETE'});
      render(d.items);
    };

    // 快捷方式「新建」会带 ?new=1
    if (new URLSearchParams(location.search).has('new')) {
      setTimeout(() => $('#title').focus(), 50);
    }

    load().catch(e => alert('加载失败：' + e.message));
  </script>
</body>
</html>
```

---

## 9. 调试

### 9.1 常用入口

| 位置 | 用途 |
|---|---|
| 设置页 → 管理扩展 → 日志 | 最近 200 行，含 traceback |
| `GET /api/exts/<id>/logs` | JSON：`{text, lines}` |
| `GET /api/exts/<id>/logs.txt` | 纯文本日志 |
| `GET /api/exts/<id>/source` | 入口 `.py` 源码 |
| `POST /api/exts/<id>/reload` | 重载扩展 |
| `POST /api/exts/<id>/load` | 手动加载 |
| `POST /api/exts/<id>/unload` | 卸载 |

### 9.2 常见问题

| 现象 | 原因与处理 |
|---|---|
| 扩展显示「配置无效」 | 看 manifest 错误页；id 与目录名不一致、entry 找不到、web 文件不存在最常见 |
| 页面 403 | 访问了 `data/`、`.py` 或越界路径；不要把源码当静态资源 |
| 页面 404 | `web` 路径写错，或请求的 API 没注册；API 地址是 `/ext/<id>/api/<path>` |
| 500 参数不匹配 | handler 参数在路径 / body / query 里都找不到；检查参数名是否一致 |
| 504 并显示「扩展已停止」 | 单次调用超过 5 秒，看门狗已停止扩展；修代码后手动重载 |
| 通知不出现 | 没声明 `notify`、系统通知权限被关、渠道被禁；`ctx.notify` 返回 `False` 时记日志 |
| 定时任务不跑 | 没声明 `task`、扩展没在运行、进程被系统杀掉；前台打开 App 后检查任务列表 |
| 改了代码没生效 | 点「重载」；重载会清 `__pycache__`，但不会清你的数据 |
| store 写失败 | key 没以 `<id>.` 开头；这是故意的，防止覆盖别人的数据 |
| 服务调用报 `ServiceNotFound` | 提供方未加载或服务名写错；先 `ctx.list_services()` 看清单 |
| 挂载卷报 `PermissionError` | 没声明 `storage`、卷名写错、授权被系统收回；去设置页「挂载卷」检查或重新授权 |

### 9.3 沙箱与真机的差异

| 能力 | 沙箱 | 真机 |
|---|---|---|
| 通知 | 打印到 stderr，`ctx.notify` 返回 `True` | 走 Android 通知栏 |
| 设备信息 | 主机信息，`sdk = 0` | Build 信息 |
| 端口 | 可申请、可 bind | 同左，受 Android 网络权限约束 |
| 定时任务 | 进程存活期间有效 | 同左，后台可能被 ROM 冻结 |
| 看门狗 | 有效 | 有效 |
| 挂载卷 | `treeUri` 当本地目录 | SAF 授权目录（需系统授权） |

---

## 10. 边界与刻意不做的事

1. **不暴露 Android / Java API**。扩展拿不到 Activity、Context、任意 Intent；
   需要系统能力的，由内核提供新接口。
2. **不允许任意文件路径**。`ctx.fs` 只能访问自己的 `files/`，`ctx.cache` 只能访问自己的
   `cache/`；`ctx.mount` 只能访问用户授权的卷内相对路径。
3. **没有跨扩展 import**。用 store / bus / service，别把加载顺序绑死。
4. **没有持久化任务**。定时任务定义在 `setup` 里，进程被杀后不后台执行、不补跑。
5. **没有真正的后台服务**。v1 不接 WorkManager；息屏后任务可能被 ROM 冻结。
6. **单次调用 5 秒上限**。HTTP handler、总线回调、定时任务、卡片都受看门狗约束；
   长任务请拆分或异步化。
7. **`setup()` 不受看门狗保护**。不要在 `setup` 里死循环或做长耗时操作。
8. **扩展页面同源**。前端不是安全边界，敏感数据放 Python 侧。
9. **静态目录基本全公开**。除了 `data/`、源码和缓存目录，扩展目录里的文件都能被同源页面读取。
10. **服务调用同步**。提供方慢，调用方就慢；提供方异常会以 `ServiceError` 传回。

---

## 11. 发布清单

打包前检查：

- [ ] 目录名与 `id` 一致
- [ ] `manifest.json` 是 UTF-8、JSON 合法、五个必填字段齐全
- [ ] `entry` 指向的文件存在，`setup(ctx)` 可调用
- [ ] `web` 指向的文件存在，页面内资源用相对路径
- [ ] `permissions` 只声明真正用到的能力
- [ ] 没有把密钥、口令写进静态文件或 `manifest.json`
- [ ] 长任务没有放在 HTTP handler / `setup` 里
- [ ] 通知、定时任务在真机上验证过（沙箱通过不等于真机通过）
- [ ] 删除扩展后数据仍保留，重新导入能继续用
- [ ] 挂载卷在真机上验证过（如用到 `storage`）

打包：

```bash
cd notes
zip -r ../notes.zip manifest.json main.py web icon.png
```

zip 里可以直接是 `manifest.json`，也可以套一层 `notes/` 目录；导入时以清单里的 `id` 为准。

---

## 12. 发布到远端仓库

除了打包 zip 手动导入，扩展也可以放到远端仓库供 App 直接获取。默认仓库：

```
https://github.com/gptuser1/potential-extensions
```

### 12.1 目录约定

```
index.json                 仓库清单
<path>/manifest.json       每个扩展一个目录
<path>/main.py
<path>/web/index.html
<path>/icon.svg
```

`index.json` 示例：

```json
{
  "schema": 1,
  "name": "Potential 扩展仓库",
  "updated": "2026-11-30",
  "extensions": [
    {
      "id": "remote-demo",
      "name": "远端示例",
      "version": "1.0.0",
      "description": "从远端仓库按需下载的扩展",
      "color": "#7C5CFF",
      "permissions": [],
      "path": "remote-demo",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

规则：

- `path` 是扩展目录，`files` 是相对该目录的文件列表。
- App 只下载被选中扩展的 `files`，不会克隆整个仓库。
- `files` 必须包含 `manifest.json`，其中的 `id` 必须与清单条目一致。
- 清单里的 `version` 用于列表展示；安装后的真实版本以 `manifest.json` 为准。
- 路径不能是绝对路径，不能包含 `..`、空段或控制字符。
- 单个扩展最多 1000 个文件，单文件 16 MB，单次下载总量 32 MB。

### 12.2 发布与更新

1. 在仓库里新建 `<path>/`，放入清单、入口、页面和图标。
2. 在根目录 `index.json` 增加或更新条目，`files` 列出全部需要的文件。
3. 修改 `manifest.json` 的 `version`，同步更新 `index.json` 的 `version`。
4. 提交并推送到默认分支（默认 `main`）。

App 里刷新清单后，已安装旧版本的扩展会显示「更新」；更新沿用导入流程，保留扩展数据。

### 12.3 镜像与自定义地址

GitHub 仓库的文件地址是：

```
https://raw.githubusercontent.com/<owner>/<repo>/<branch>/<path>
```

「自动」会先直连，再尝试 jsDelivr（cdn / fastly / gcore），
然后依次 ghfast.top、ghproxy.cn、gh-proxy.com、gh-proxy.org、ghproxy.net。
也可以在「扩展仓库」面板里直接指定线路：自动 / 直连 GitHub / jsDelivr / 某个内置镜像。
镜像可能有缓存延迟；确认要最新清单时选「直连 GitHub」或稍后重试。

自定义镜像可以是：

- 前缀：`https://ghproxy.net/`，最终地址是「前缀 + 原始 URL」；
- 模板：`https://example.com/?url={url}`，`{url}` 会被替换成原始 URL。

仓库地址、分支、更新线路和镜像在「扩展仓库」面板里配置，保存在 App 私有目录，重启后仍在。
非 GitHub 地址按普通静态目录处理：`<仓库地址>/index.json` 与 `<仓库地址>/<path>/<file>`。

### 12.4 安全提醒

远端扩展与手动导入 zip 一样，会在 App 进程里执行完整 Python 代码，没有额外沙箱。
仓库应只包含你信任的代码；App 会在获取前提示这一点。不要把仓库当成权限边界。

---

## 13. 自检（必须通过）

在仓库根目录运行：

```bash
python3 - <<'PY'
import json, re, sys, py_compile
from pathlib import Path

root = Path('.')
id_re = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')
idx = json.loads((root / 'index.json').read_text(encoding='utf-8'))
seen = set()

for e in idx['extensions']:
    eid, path = e['id'], e.get('path', e['id'])
    assert id_re.match(eid), f'bad id: {eid}'
    assert eid not in seen, f'duplicate id: {eid}'
    seen.add(eid)
    d = root / path
    assert d.is_dir(), f'missing dir: {d}'
    man = json.loads((d / 'manifest.json').read_text(encoding='utf-8'))
    assert man['id'] == eid, f'{eid}: manifest id mismatch'
    assert man['version'] == e['version'], f'{eid}: version mismatch'
    files = e.get('files') or []
    assert 'manifest.json' in files, f'{eid}: files must include manifest.json'
    for rel in files:
        assert (d / rel).is_file(), f'{eid}: missing file {rel}'
    for key in ('web', 'icon'):
        rel = (man.get(key) or '').lstrip('/')
        if rel:
            assert rel in files, f'{eid}: {key} not listed in files: {rel}'
    for py in d.rglob('*.py'):
        py_compile.compile(str(py), doraise=True)

print(f'OK: {len(idx["extensions"])} extensions')
PY
```

然后检查：

- [ ] 新文件都在 `files` 里，且包含 `manifest.json`。
- [ ] `manifest.json`、`index.json` 是 UTF-8 且 JSON 合法。
- [ ] 没有密钥、用户数据、`data/`、`__pycache__`。
- [ ] 改过的扩展已升版本，`index.json` 已同步。
- [ ] 页面只用相对 `api/...`；没有把长任务放同步 handler。
- [ ] 需要权限的能力都在 `permissions` 里声明（含 `storage`）。
- [ ] 报告里写清楚扩展 id、版本、文件和验证结果。

---

## 14. 参考

- 示例扩展：[`remote-demo/`](remote-demo/)（路由、KV、页面、卡片、SVG 图标）
- 示例主题包：[`theme-midnight/`](theme-midnight/)（type=theme + theme.css，套 §2.6 模板）
- 人类完整指南：[Potential docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)
- 主题规范：[Potential docs/THEMES.md](https://github.com/gptuser1/potential/blob/main/docs/THEMES.md)
- 仓库清单：[`index.json`](index.json)
