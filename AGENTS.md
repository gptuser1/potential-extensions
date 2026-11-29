# AGENTS.md — Potential 扩展开发手顺（AI Agent 版）

> 本文件是这个仓库的作业规范，面向 AI coding agent。
> 人类可读的完整版在 [Potential 主仓库 docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)。
> 适用 Potential **0.7.2+**。动手前先读 §0、§1、§8。

## 0. 工作契约

### MUST

1. 一个扩展只放在一个顶层目录 `<id>/`。只改这个目录和根 `index.json`。
2. `id` = 目录名 = `manifest.json.id` = `index.json.extensions[].id`，正则：
   `^[a-z0-9][a-z0-9-]{0,62}$`。
3. `index.json` 的 `files` 必须列出运行所需**全部**文件，且包含 `manifest.json`。
   没列出的文件 App 不会下载。
4. 改代码就同时升 `manifest.json.version` 和 `index.json` 里的同名 `version`，
   使用 `1.2.3` 形式。不要复用旧版本号覆盖已发布内容。
5. 不提交密钥、token、用户数据、`data/`、`__pycache__`、`.git/`、日志。
6. 不 `import` 别的扩展。跨扩展通信用 `ctx.store` / `ctx.bus` / `ctx.service`。
7. 不把长任务放进 `setup()` 或同步 HTTP handler。单次扩展调用上限 **5 秒**。
8. 页面请求自己的 API 一律用相对路径：`fetch('api/...')`。
9. 新扩展复制 `remote-demo/` 的结构，但必须换掉 `id`、`name`、`version`、文案和图标。
10. 结束前跑 §8 的自检脚本，必须输出 `OK`。

### NEVER

- 不要改别的扩展目录，不要重命名已发布的 `id`。
- 不要声明用不到的权限；缺权限时 `ctx.http` 等会在调用点抛 `PermissionError`。
- 不要把大 JSON 塞进 `ctx.kv`；高频/大量数据用 `ctx.db`。
- 不要把敏感逻辑放前端：所有扩展页面共享同一个 localhost 源，前端不是安全边界。
- 不要依赖运行时 `pip install`；App 里没有 pip。
- 不要在 `setup()` 里死循环或做网络等待。

## 1. 仓库结构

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
  "updated": "2026-11-29",
  "extensions": [
    {
      "id": "remote-demo",
      "name": "远端示例",
      "version": "1.0.0",
      "description": "一句话说明",
      "color": "#7C5CFF",
      "permissions": [],
      "path": "remote-demo",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

- `path` 是扩展目录，通常等于 `id`。
- `files` 相对 `path`，路径不能是绝对路径、不能含 `..` 或空段。
- `manifest.json` 里的 `id` 必须与清单条目一致；`version` 建议一致。
- App 只下载选中扩展的 `files`，不会克隆整个仓库。

## 2. 开发流程（严格按序）

1. **读**：`index.json`、一个相邻扩展（推荐 `remote-demo/`）、本文件。
2. **定 id**：小写字母/数字/连字符，例如 `daily-report`。
3. **建目录**：`<id>/manifest.json`、`<id>/main.py`，需要界面再加 `<id>/web/index.html`。
4. **写清单**：先按 §3 的模板填，`entry` 默认 `main`。
5. **写后端**：实现 `setup(ctx)`，只注册路由/任务，不在这里做重活。
6. **写前端**：只有需要界面时；所有 API 用相对路径。
7. **登记**：在 `index.json.extensions` 增加条目，`files` 写全。
8. **自检**：运行 §8 脚本；失败就修，不要跳过。
9. **报告**：说明新增/修改了哪些文件、扩展 id、版本、如何验证。

## 3. manifest.json

最小模板：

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

字段：

| 字段 | 必填 | 规则 |
|---|---|---|
| `id` | 是 | 见 §0；必须等于目录名 |
| `name` | 是 | 非空，桌面显示名 |
| `version` | 是 | `\d+\.\d+\.\d+`，可带 `-beta.1` / `+build` |
| `entry` | 是 | Python 入口，`main` 表示 `main.py` |
| `permissions` | 是 | 字符串数组，可为 `[]` |
| `web` | 否 | 页面文件，相对扩展根；文件必须存在 |
| `icon` | 否 | 图标路径；也可直接放 `icon.svg` / `icon.png` |
| `color` | 否 | `#RRGGBB`，默认 `#4C8DFF` |
| `description` | 否 | 一句话说明 |
| `shortcuts` | 否 | 长按菜单，最多 12 条，`path` 以 `/` 开头 |
| `desktop` | 否 | `{"card": "/card", "group": "工具"}` |
| `type` | 否 | `"theme"` = 主题包（纯样式、不占桌面图标）；省略或 `"app"` = 普通扩展 |
| `theme` | 否 | 主题 CSS 路径，相对扩展根（仅 `type=theme` 用）；文件须存在且列进 `files` |

`id`、`entry`、`web` 写错会让扩展进入 `invalid`，不会执行代码。图标不存在只影响显示。

### 3.1 主题包手顺（`type=theme`）

主题包是一种特殊扩展：纯 CSS、不占桌面图标，装后在「设置 → 个性化 → 主题包」选中即覆盖桌面样式。样式完全外挂、内核源码不变（oh-my-zsh 式换肤）。需要内核 **0.7.3+**。

1. **定 id**：`theme-<名字>`，例如 `theme-midnight`，仍须满足 §0 的正则。
2. **建目录**：`theme-<名字>/` 下放三份文件——`manifest.json`、`theme.css`、`main.py`。
3. **写清单**：`"type": "theme"` + `"theme": "theme.css"`；`entry` 仍填 `main`，`main.py` 用空 `setup(ctx): pass` 占位（装载流程要求入口存在）；`permissions` 用 `[]`。
4. **写主题**：`theme.css` 注入在内置样式之后，同名规则天然覆盖。优先只覆写变量，需要更细的控制再写选择器（见下表）。
5. **登记**：`index.json` 像普通扩展加一条，`"type": "theme"`，`files` 必须含 `theme.css`。
6. **自检与验证**：§8 脚本通过；到 App「设置 → 个性化 → 主题包」选中验证生效，选「内置」回落到默认样式。

主题包不注册路由、不 import、不进沙箱，只是一份 CSS 文本。两个定制层：

**变量层（推荐，只改变量即可整体换肤）：**

| 变量 | 作用 |
|---|---|
| `--bg` `--panel` `--panel2` `--line` | 底色 / 面板 / 面板二级 / 描边 |
| `--text` `--dim` `--accent` | 文字 / 次要文字 / 强调色 |
| `--ok` `--warn` `--err` | 状态色 |
| `--glass` `--glass-bd` | 毛玻璃面板背景 / 描边 |
| `--glow1` `--glow2` | 页面背景两处光晕颜色 |
| `--pane-radius` `--pane-blur` `--pane-sat` | 面板圆角 / 模糊 / 饱和度 |
| `--pane-pad` `--pane-gap` | 面板内边距 / 面板间距 |

**选择器层（按需）：** `.grp` 分组面板、`.gh` 分组标题、`.grid` / `.grid.listview` 宫格/列表容器、`.ti` 图标底块、`.tn` / `.tsub` 名称/副标题、`.card` 数值卡片、`.edbar` 编辑条、`header` 顶栏。

**约束：** 注入前内核会断开 `</style`、去掉 `@import` 与 `expression/javascript:`，单个 CSS 上限 256 KB——别写这些构造，否则会被清洗掉。主题被禁用或从仓库移除后自动回落内置样式，`ui.skin` 里的选择值保留（下次装回来仍生效）。完整规范见主仓 [`docs/THEMES.md`](https://github.com/gptuser1/potential/blob/main/docs/THEMES.md)。

## 4. main.py 与生命周期

```python
def setup(ctx):
    def ping():
        return {"ok": True}

    ctx.route.get("/ping", ping)
    ctx.log.info("hello loaded")
```

- `setup(ctx)` 加载时调用一次，必须存在。
- `teardown()` 可选，停止/重载前调用；不要依赖它保存关键数据。
- 加载失败看管理页日志；改完代码在 App 里点「重载」。
- 进程被杀后，`ctx.task` 的定时任务不会后台恢复，下次 `setup` 重新注册。

## 5. ctx 速查

### 5.1 路由

```python
ctx.route.get("/items", list_items)
ctx.route.post("/items", add_item)
ctx.route.put("/items/{id}", update_item)
ctx.route.delete("/items/{id}", delete_item)
```

- 对外地址：`/ext/<id>/api<path>`。
- handler 参数按名字注入，优先级：路径参数 > JSON body > query > 默认值。
- 需要原始请求时，把参数命名为 `request` 或 `req`。
- 返回 `dict` / `list` → JSON 200；`str` → text；`None` → `{"ok": true}`；
  `(status, body)` → 指定状态码。
- 单次 handler 超过 5 秒会被看门狗停止并返回 504。长任务拆成小步或交给后台线程。

### 5.2 私有数据

```python
ctx.kv.set("theme", "dark")
ctx.kv.get("theme", "light")
ctx.kv.delete("theme")

ctx.fs.write_text("notes/a.md", "# 标题")
ctx.fs.read_text("notes/a.md")
ctx.fs.write_json("config.json", {"a": 1})
ctx.fs.read_json("config.json", default={})
ctx.fs.list("")                 # [{name, dir, size, mtime}]
ctx.fs.remove("notes/a.md")

ctx.db.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
ctx.db.execute("INSERT INTO t (v) VALUES (?)", ("x",))
ctx.db.query("SELECT * FROM t")          # list[dict]
ctx.db.query_one("SELECT * FROM t WHERE id = ?", (1,))
ctx.db.scalar("SELECT COUNT(*) FROM t", default=0)
```

- `ctx.kv`：JSON 值，整份上限 4 MB，每次写都落盘。
- `ctx.fs` / `ctx.cache`：只能访问自己的目录，越界抛 `PermissionError`。
- `ctx.db`：私有 SQLite，`execute` 自动 commit；没有显式事务 API。

### 5.3 网络、通知、任务

```python
# 需要 permissions: ["net"]；不要直接用 requests
r = ctx.http.get("https://api.example.com/items", params={"page": 1})
r.status; r.ok; r.text; r.json()

# 需要 permissions: ["notify"]
ctx.notify("日报", "今天完成了 3 项", tag="daily")

# 需要 permissions: ["task"]
ctx.task.every(30, tick)
ctx.task.every("5m", tick, name="轮询")
ctx.task.cron("30 21 * * *", daily_report, name="日报")
ctx.task.at("09:00", morning)
ctx.task.cancel(job)

# 需要 permissions: ["port"]
port = ctx.port.acquire()      # 31001–31999，自动登记
```

- `ctx.http` 只支持 http/https，默认超时 `(5, 15)`。
- `ctx.notify` 返回 `True/False`，系统拒权时返回 `False`，不抛异常。
- 任务定义不持久化；5 秒超时会被看门狗停止。

### 5.4 跨扩展

```python
# 需要 permissions: ["store"]
# 假设扩展 id = "mynotes"；key 前缀必须等于自己的 id
ctx.store.set("mynotes.last", {"id": 3})
ctx.store.get("other.total", 0)            # 读不限

# 需要 permissions: ["bus"]
sub = ctx.bus.on("demo.tick", on_tick)
ctx.bus.publish("demo.tick", {"n": 1})
ctx.bus.off(sub)

# 需要 permissions: ["service"]
ctx.service.provide("ledger.api", {"total": total})
ledger = ctx.use("ledger.api")
ledger.total()
```

### 5.5 其他

```python
ctx.id; ctx.kernel; ctx.permissions; ctx.can("net")
ctx.device                  # dict
ctx.log.info("...")
ctx.log.exception("出错了")
ctx.list_services()
```

## 6. 网页端规则

- `/ext/<id>/` 返回 `manifest.web`；其余路径先找扩展根，再找 `web/`。
- 页面里的 `fetch('api/items')` 就是 `/ext/<id>/api/items`。
- 静态资源用相对路径，例如 `style.css`、`app.js`、`icon.svg`。
- 所有响应 `Cache-Control: no-store`；改完刷新即可。
- 不会公开：`data/`、`__pycache__`、`.backup`、`.git`、`*.py`。
- 其他文件都是公开可读的，不要在前端文件里写密钥。
- 打开别的扩展用 `Shell.open('other', '/')`，不要直接改 `location.href`。

推荐的 API 封装：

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

## 7. 权限

| 权限 | 解锁 |
|---|---|
| `net` | `ctx.http` |
| `notify` | `ctx.notify` |
| `task` | `ctx.task` |
| `port` | `ctx.port` |
| `store` | `ctx.store` |
| `bus` | `ctx.bus` |
| `service` | `ctx.service` / `ctx.use` |

`ctx.kv`、`ctx.fs`、`ctx.cache`、`ctx.db`、`ctx.route`、`ctx.device`、`ctx.log` 不需要权限。
权限只在加载时读一次，改 `manifest.json` 后必须重载。

## 8. 自检（必须通过）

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
- [ ] 需要权限的能力都在 `permissions` 里声明。
- [ ] 报告里写清楚扩展 id、版本、文件和验证结果。

## 9. 常见错误

| 现象 | 原因 |
|---|---|
| App 里看不到扩展 | `index.json` 没登记，或 `files` 里漏了文件 |
| 「配置无效」 | id/目录不一致、entry 找不到、web 文件不存在、JSON 坏 |
| 页面 404 | `web` 路径写错，或 API 没注册；API 前缀是 `/api` |
| 500 参数不匹配 | handler 参数名在路径/body/query 里都找不到 |
| 504 扩展已停止 | 单次调用超过 5 秒 |
| 更新后还是旧代码 | 版本没升；App 清单/扩展缓存未刷新 |
| 通知不出现 | 没声明 `notify`，或系统通知权限关闭 |
| store 写失败 | key 没以 `<id>.` 开头 |
| 服务调用 `ServiceNotFound` | 提供方未加载或服务名写错 |

## 10. 参考

- 示例扩展：[`remote-demo/`](remote-demo/)（路由、KV、页面、卡片、SVG 图标）
- 示例主题包：[`theme-midnight/`](theme-midnight/)（type=theme + theme.css，套 §3.1 模板）
- 人类完整指南：
  [docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)
- 主题规范：[docs/THEMES.md](https://github.com/gptuser1/potential/blob/main/docs/THEMES.md)
- 仓库清单示例：[`index.json`](index.json)
