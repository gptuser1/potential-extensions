# AGENTS.md — Potential 扩展仓库作业手顺（AI Agent 版）

> 本文件只覆盖**本仓库的工作契约与流程**：怎么改、怎么验、怎么发布。
> `manifest.json` 字段、生命周期、`ctx.*` 全部接口、网页端规范、调试与限制，
> 一律以人类完整指南
> [Potential 主仓 docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)
> 为唯一权威，本文不再镜像。内容对应内核 **0.8.0**；升级内核时核对一遍链接文档的版本说明。

Potential 是 Android 上的可编程应用容器。一个扩展就是一个目录：

```
notes/
  manifest.json     清单：id、入口、权限、桌面提示
  main.py           Python 入口，必须提供 setup(ctx)
  web/index.html    可选：扩展界面
  icon.png          可选：图标
```

App 从本仓库按需下载（只拉 `index.json` 里列出的文件），装进 `plugins/` 即出现在桌面。
改代码后在「管理扩展」里点「重载」即可生效，不用重新编译 APK。

---

## 1. 工作契约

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
   `permissions` 五个必填字段齐全。字段语义见主仓 EXTENSIONS.md §2。
6. 用第三方库时在 `manifest.json` 和 `index.json` 条目**都**写 `deps`（包名数组），
   且只能来自允许的库：基线 `requests`/`pillow`，或设置页"可安装清单"里的包
   （`numpy`/`scipy`/`pandas`/`matplotlib`/`lxml`/`cryptography`/`zstandard`/
   `msgpack`/`cffi`/`pyyaml`，以 App 的 `pkgmgr.VERIFIED` 为准）。门控由 App 做：
   缺库则不可获取/启用。**扩展不要自己检测、不要自己 pip install。**
7. 不提交密钥、token、用户数据、`data/`、`__pycache__`、`.git/`、日志。
8. 不 `import` 别的扩展。跨扩展通信用 `ctx.store` / `ctx.bus` / `ctx.service`。
9. 不把长任务放进 `setup()` 或同步 HTTP handler。单次扩展调用上限 **5 秒**（看门狗）。
10. 页面请求自己的 API 一律用相对路径：`fetch('api/...')`。
11. 新扩展复制 `example-remote-demo/` 的结构，但必须换掉 `id`、`name`、`version`、文案和图标。
12. 结束前跑 §5 的自检脚本，必须输出 `OK`。
13. 只声明真正用到的权限；权限只在加载时读一次，改了清单必须重载。

### 路径空间（以 ctx.vfs 为准）

访问用户文件**统一走 `ctx.vfs`**，路径一律 `/` 开头的虚拟绝对路径：

- `/` 恒为根目录；`ctx.vfs.list("/")` 返回根下的目录项，呈现为普通目录
  （`{name, dir:true, ...}`），不带卷名之外的任何元数据。
- `/home` 恒为目录；`/home/a.txt` 就是该目录下的文件。扩展不拆首段、
  不枚举目录项、不设默认项，URL / 表单里的路径直接原样交给 `ctx.vfs`。
- 接口与 `ctx.fs` 同构：`read_text/read_bytes/read_json/write_*/exists/is_file/
  is_dir/size/list/walk`。差别只有路径空间：`ctx.fs` 收相对路径，`ctx.vfs`
  收 `/` 开头路径；越界、`..`、控制字符由 `ctx.vfs` 统一裁定。
- **不要直接用 `ctx.mount`**：它是内核的卷注册表，留给管理页面。扩展侧出现
  `ctx.mount` / `names()` / `get()` 就等于把内核概念漏到了用户视角。
- `ctx.fs` / `ctx.cache` / `ctx.kv` / `ctx.db` 是每个扩展自己的私有数据面，
  **不在这棵树里**，互不可见，也不需要声明权限；别把它们挂进虚拟根。
- 权限：用 `ctx.vfs` 需在 `permissions` 里声明 `storage`。
- 异常：非法路径 / 根或目录项本身不可写 → `PermissionError`；目录项不存在时
  查询类返回 `False`/`[]`/`0`，读写类抛 `FileNotFoundError`。

### 页面导航与刷新契约（内核注入 `Shell.nav`）

内核会在每个扩展 HTML 的 `<head>` 后自动注入 `/shell/nav.js`、`/shell/gestures.js`，扩展不用自己引。

- **一个栈**：`Shell.nav.push({id, url?, next?, onOpen?})` 进一层，`Shell.back()` / 右滑退一层；`Shell.nav.depth()`、`Shell.nav.current()` 可查。“上一级”就是栈里下面那条，扩展不用声明 `up`。
- **多页**：入口页挂载时 `Shell.nav.initRoot('xxx.index', {id:'xxx.detail', url:'detail.html'})`；子页 `initRoot('xxx.detail', null)`。没有下一级就不声明 `next`，左滑自然无动作。
- **方向**：右滑 = 返回上一级；左滑 = 进入下一级。手势只从屏幕左右边缘 28dp 起手，`__noSwipeNav = true` 可整页关断（游戏 / 横向滚动页）。
- **跨扩展边界**：扩展不能把跳转指到别的扩展页面，只能回宿主桌面（由 `Shell.back()` 兜底）。
- **刷新**：回到页面要更新数据，统一挂 `window.__onShow = () => {...}`（内核在进栈、右滑返回、从桌面点进、App 切回前台时都会调）。扩展原有的 `setInterval` 轮询继续保留，但 WebView 后台时会被节流，不能只靠它。
- **不做下拉刷新**：需要手动刷新就加页内按钮，不接全局手势。


- **注册**：`ctx.service.provide(name, {"method": callable, ...})`。同名重复注册直接报错，不静默覆盖。
- **调用**：`ctx.use(name).method(...)`（等价 `ctx.service.use(name).method(...)`）。同步执行，直接拿到返回值；提供方抛异常会包成 `ServiceError` 传给调用方。
- **发现**：`ctx.list_services()` 列出现有服务、提供方与方法。
- **权限**：提供与调用都必须在 `permissions` 中声明 `service`；未声明时 `ctx.service` / `ctx.use` 会抛 `PermissionError`。
- **分工**：`service` 要结果（请求—响应），`bus` 发通知（不等回执），`store` 留读模型（最近状态）。三者不互相替代，也不重复存同一份数据。
- **`store` 边界**：只能写自己扩展 id 前缀的 key（如 `matplotlib-plot.last`），读不限；单值上限 256 KB，图片等大对象写进 `ctx.fs`（持久），store 里只放元数据与路径。
- 代理不绑定对象，每次调用按名字现查；提供方重载后调用方手里的代理继续有效。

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

## 2. 仓库结构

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
      "id": "example-remote-demo",
      "name": "远端示例",
      "version": "1.0.0",
      "description": "一句话说明",
      "color": "#7C5CFF",
      "permissions": [],
      "deps": ["matplotlib"],
      "path": "example-remote-demo",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

- `path` 是扩展目录，通常等于 `id`；`files` 相对 `path`，不能是绝对路径、不能含 `..` 或空段。
- `manifest.json` 里的 `id` 必须与清单条目一致；`version` 必须同步。
- `deps` 可选，用第三方库时必填，且必须与 `manifest.json.deps` 一致。
- 单个扩展最多 1000 个文件，单文件 16 MB，单次下载总量 32 MB。

---

## 3. 开发与验证流程

### 3.1 写一个新扩展

1. 复制 `example-remote-demo/` 为 `<id>/`，改掉 id、名称、版本、文案、图标。
2. 按 EXTENSIONS.md §1 的最小示例实现 `setup(ctx)` 与页面。
3. 带界面的扩展记得 `manifest.json` 写 `web`，页面资源用相对路径。

### 3.2 电脑上验证

```bash
# 在主仓 potential 下：
python3.10 tools/dev_server.py --port 31001 --plugins /path/to/potential-extensions/plugins --data ./data
```

更简单的做法是把 `<id>/` 目录拷进主仓 `tools/dev_server.py` 指定的 plugins 目录。
打开 `http://127.0.0.1:31001/` 是桌面，`/ext/<id>/` 是扩展页面。沙箱里 `ctx.notify`
打印到终端；Android 专属能力不可用，但路由、KV、DB、总线、挂载卷、运行时 pip 都能测。
沙箱与真机的差异表见 EXTENSIONS.md §9.3。

### 3.3 真机验证

- 已发布扩展：改 `manifest.json` + `index.json` 版本并推送后，App「扩展仓库」里会显示「更新」。
- 临时调试：把目录打包成 zip（`zip -r ../notes.zip manifest.json main.py web icon.png`），
  主菜单「导入 zip」装上，或直接用「创建扩展」向导粘贴代码。
- 通知、定时任务、挂载卷这类依赖 Android 的能力，沙箱通过不等于真机通过，必须真机验一遍。

---

## 4. 发布清单

- [ ] 目录名与 `id` 一致
- [ ] `manifest.json` 是 UTF-8、JSON 合法、五个必填字段齐全
- [ ] `entry` 指向的文件存在，`setup(ctx)` 可调用
- [ ] `web` 指向的文件存在，页面内资源用相对路径
- [ ] `permissions` 只声明真正用到的能力
- [ ] 用 `ctx.service.provide` 对外提供服务的扩展，在 `main.py` 顶部 docstring 写了 `service-api` 围栏块（单一事实源），并已运行 `python3 tools/gen_service_docs.py` 生成 `SERVICE.md` 与 `services.registry.json`；只声明 `service` 权限做调用（`ctx.use`）的不要求。格式见下方「对外接口文档」一节，契约字段口径见主仓 EXTENSIONS.md §5.12
- [ ] `deps`（如用到）在 `manifest.json` 与 `index.json` 两处一致
- [ ] 没有把密钥、口令写进静态文件或 `manifest.json`
- [ ] 长任务没有放在 HTTP handler / `setup` 里
- [ ] `manifest.json.version` 与 `index.json.version` 已同步升级
- [ ] 新文件都在 `index.json` 的 `files` 里，且包含 `manifest.json`
- [ ] 通知、定时任务、挂载卷在真机上验证过（如用到）
- [ ] 自检脚本输出 `OK`

主题包特殊约定（`type=theme`）：`id` 用 `theme-<名字>`，目录三份文件
`manifest.json` + `theme.css` + 空 `setup` 的 `main.py`；`files` 必须含 `theme.css`。
CSS 变量层与选择器层的完整规范见主仓
[docs/features/themes/README.md](https://github.com/gptuser1/potential/blob/main/docs/features/themes/README.md)。

---

## 4.1 对外接口文档（service-api 围栏块）

对外提供服务的扩展（`ctx.service.provide`），**接口信息的单一事实源是
`main.py` 顶部 docstring 里的一段围栏块**，不另建 service.json / 不手写
SERVICE.md。这样接口变更只改一处，脚本负责派生，杜绝多处漏改。

围栏格式（YAML，写在模块 docstring 内）：

```python
"""...扩展说明...

.. service-api:: <service 名>
   service: <service 名>
   stability: stable | beta | deprecated
   summary: 一句话说明
   permissions: {provider: [...], caller: [service]}
   methods:
     - name: <方法名>
       signature: "method(a, b) -> dict"
       desc: 做什么
       params:
         - {name: a, type: str, required: true, desc: "..."}
       returns:
         success: {example: {...}, notes: ["..."]}
         failure: {raises: false, example: {ok: false, error: "..."}}
       constraints: ["5s 看门狗", "..."]
   side_effects: {store: "...", bus: "...", fs: "..."}   # 可选
   http_routes: [{method: GET, path: /latest, desc: "..."}]  # 可选
   example: |
     ctx.use("<service>").method(...)
.. end-service-api::
"""
```

生成与校验（仓库根目录）：

```bash
python3 tools/gen_service_docs.py            # 从注释生成 <id>/SERVICE.md + services.registry.json
python3 tools/gen_service_docs.py --check    # CI/发布前校验：与注释不一致则退出码 1
```

- `SERVICE.md` 和 `services.registry.json` **都是生成物，勿手改**；改接口只编辑 `main.py` 注释。
- `services.registry.json` 是聚合注册表，供 App 与 ai-assistant 的 `read_doc` 消费（渐进式披露的语料源）。
- 发布前必须 `--check` 通过，即注释与生成物一致。范本见 `repl/main.py`、`matplotlib-plot/main.py`。

## 5. 自检（必须通过）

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

# 再跑接口文档一致性校验（有 service-api 围栏块时生效）：
python3 tools/gen_service_docs.py --check
```

---

## 6. 参考

- 示例扩展：[`example-remote-demo/`](example-remote-demo/)（路由、KV、页面、卡片、SVG 图标）
- 示例主题包：[`theme-midnight/`](theme-midnight/)（type=theme + theme.css）
- 人类完整指南（manifest / ctx 接口 / 网页 / 调试 / 发布的唯一权威）：
  [Potential docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)
- 主题包规范：
  [Potential docs/features/themes/README.md](https://github.com/gptuser1/potential/blob/main/docs/features/themes/README.md)
- 仓库清单：[`index.json`](index.json)
