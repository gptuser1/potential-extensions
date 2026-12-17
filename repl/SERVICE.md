# repl.run 对外服务契约

本扩展通过 `ctx.service.provide` 对外暴露能力。凡是别处用 `ctx.use("repl.run")` 拿到的对象，其方法签名、返回值、副作用与失败形态**以本文件为准**。

> 本文件由 `main.py` 顶部 docstring 的 `service-api` 围栏块自动生成，**请勿手改**；改接口请编辑 `main.py` 注释后运行 `python3 tools/gen_service_docs.py`。

- 服务名：`repl.run`
- 权限：提供方需声明 `['service', 'storage']`；调用方需声明 `['service']`
- 发现：`ctx.list_services()` 可确认服务是否已注册
- 稳定性：stable

## 方法

### `run_file(path) -> dict`

按 vfs 虚拟绝对路径读取一份 Python 脚本并执行，复用持久命名空间 ns。

参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | str | 是 | 以 / 开头的 vfs 虚拟绝对路径，如 /<卷名>/scripts/plot.py（卷名用 ctx.vfs.list('/') 查）；相对路径/越界/含 .. 一律转 {ok:false} |


返回（成功）：

```json
{
  "ok": true,
  "stdout": "",
  "stderr": "",
  "result": null,
  "showed": false,
  "ms": 12.3,
  "vars": [
    "x",
    "plt"
  ],
  "path": "/<卷名>/scripts/plot.py"
}
```
- result 仅末行是表达式时回显其值，否则 null
- vars 为执行后命名空间里非 __ 开头的名字

返回（失败，**不抛异常**）：

```json
{
  "ok": false,
  "error": "FileNotFoundError: /<卷名>/scripts/plot.py",
  "ms": 1.0
}
```

约束：

- 受内核看门狗限制（默认 5s，用户可调大）：同步执行，超时会被中断并停止扩展；长任务放 ctx.task 或先请用户调大超时
- 无沙箱：与 repl UI 共享同一持久命名空间
- 只走 vfs 虚拟绝对路径，不碰 ctx.fs 私有区

### `run(code) -> dict`

直接执行一段 Python 源码字符串（不落盘），签名与返回同 run_file，但无 path 字段。

参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `code` | str | 是 | Python 源码字符串 |


返回（成功）：

```json
{
  "ok": true,
  "stdout": "",
  "result": null,
  "ms": 5.0
}
```

返回（失败，**不抛异常**）：

```json
{
  "ok": false,
  "error": "ZeroDivisionError: ..."
}
```

## 副作用

- `ns`：脚本定义的变量/函数/import 在后续调用继续可用
- `vfs`：读取脚本；产物由脚本自行落共享卷

## 调用示例

```python
ctx.vfs.write_text("/<卷名>/scripts/plot_y_x2.py",
    "import matplotlib; matplotlib.use('Agg')\n"
    "import matplotlib.pyplot as plt, numpy as np\n"
    "plt.plot(np.linspace(-5,5,400), np.linspace(-5,5,400)**2)\n"
    "plt.savefig('/<卷名>/scripts/plot_y_x2.png')\n")
res = ctx.use("repl.run").run_file("/<卷名>/scripts/plot_y_x2.py")
if not res["ok"]:
    ...  # 把 res["error"] 回灌给模型自检改脚本
```
