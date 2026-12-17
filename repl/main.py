"""Runtime REPL — 在手机上把 Python 当交互式解释器用。

设计：
  * ns 是持久命名空间，变量 / 函数 / import 跨多次执行保留（REPL 的灵魂）。
  * 末行若是表达式，单独 eval 回显值；其余语句 exec。
  * stdout / stderr 重定向到缓冲区，随结果一起回传。
  * ctx 注入命名空间，可现场探索 kv / db / bus / shared / http / vfs 等全部
    能力，相当于一个运行时控制台，写扩展时调试非常顺手。
  * run_file(path) / POST /run {path}：按「路径」读取源码并执行，复用同一
    命名空间与同一套执行/回显逻辑；路径直接交给 ctx.vfs 的虚拟根。
  * service：ctx.use("repl.run").run_file(path) / .run(code) 同步执行脚本或
    代码片段，复用同一持久命名空间。★ 对外契约见 SERVICE.md（由下方围栏块自动生成）★
    典型用法：别的扩展把脚本写到 vfs 共享卷，再把虚拟路径交给本服务执行。

稳定性：
  * 内核 watchdog 对 /eval 调用有超时（默认 5s，用户可在内核设置里调大），
    死循环会被注入 CallTimeout 并停掉扩展。CallTimeout 继承 BaseException，
    下面只 except Exception，不会吞掉超时信号。长任务用 ctx.task，
    或先请用户把看门狗超时调大。
  * 这是自用扩展，ns 里是用户自己的代码，不做沙箱；能力边界就是 ctx 的权限。

.. service-api:: repl.run
   service: repl.run
   stability: stable
   summary: 端内 Python 脚本/片段执行服务，复用持久命名空间
   permissions: {provider: [service, storage], caller: [service]}
   methods:
     - name: run_file
       signature: "run_file(path) -> dict"
       desc: 按 vfs 虚拟绝对路径读取一份 Python 脚本并执行，复用持久命名空间 ns。
       params:
         - {name: path, type: str, required: true, desc: "以 / 开头的 vfs 虚拟绝对路径，如 /<卷名>/scripts/plot.py（卷名用 ctx.vfs.list('/') 查）；相对路径/越界/含 .. 一律转 {ok:false}"}
       returns:
         success:
           example: {ok: true, stdout: "", stderr: "", result: null, showed: false, ms: 12.3, vars: ["x", "plt"], path: "/<卷名>/scripts/plot.py"}
           notes: ["result 仅末行是表达式时回显其值，否则 null", "vars 为执行后命名空间里非 __ 开头的名字"]
         failure:
           raises: false
           example: {ok: false, error: "FileNotFoundError: /<卷名>/scripts/plot.py", ms: 1.0}
       constraints: ["受内核看门狗限制（默认 5s，用户可调大）：同步执行，超时会被中断并停止扩展；长任务放 ctx.task 或先请用户调大超时", "无沙箱：与 repl UI 共享同一持久命名空间", "只走 vfs 虚拟绝对路径，不碰 ctx.fs 私有区"]
     - name: run
       signature: "run(code) -> dict"
       desc: 直接执行一段 Python 源码字符串（不落盘），签名与返回同 run_file，但无 path 字段。
       params:
         - {name: code, type: str, required: true, desc: "Python 源码字符串"}
       returns:
         success: {example: {ok: true, stdout: "", result: null, ms: 5.0}}
         failure: {raises: false, example: {ok: false, error: "ZeroDivisionError: ..."}}
   side_effects: {ns: "脚本定义的变量/函数/import 在后续调用继续可用", vfs: "读取脚本；产物由脚本自行落共享卷"}
   example: |
     ctx.vfs.write_text("/<卷名>/scripts/plot_y_x2.py",
         "import matplotlib; matplotlib.use('Agg')\n"
         "import matplotlib.pyplot as plt, numpy as np\n"
         "plt.plot(np.linspace(-5,5,400), np.linspace(-5,5,400)**2)\n"
         "plt.savefig('/<卷名>/scripts/plot_y_x2.png')\n")
     res = ctx.use("repl.run").run_file("/<卷名>/scripts/plot_y_x2.py")
     if not res["ok"]:
         ...  # 把 res["error"] 回灌给模型自检改脚本
.. end-service-api::
"""

import ast
import codeop
import io
import time
import traceback
from contextlib import redirect_stdout, redirect_stderr

# 持久命名空间：跨请求保留。__name__ 设成非 __main__，避免误触 main 守卫。
_ns = {"__name__": "__repl__"}
_ctx = None

def _setup_ns(ctx):
    global _ctx, _ns
    _ctx = ctx
    _ns["ctx"] = ctx
    _ns["help_repl"] = _help
    _ns["run_file"] = run_file


def _help():
    return (
        "REPL 速查：\n"
        "  ctx.kv / ctx.db / ctx.fs   —— 无需权限，直接可用\n"
        "  run_file('/<卷名>/scripts/demo.py') —— 按路径执行文件，变量留在同一命名空间\n"
        "  路径输入框旁点「浏览」可逐级浏览 vfs 目录、点选文件自动填入路径\n"
        "  ctx.vfs.list('/') 看根下当前挂载的卷；再 ctx.vfs.list('/<卷名>') 看该卷内容\n"
        "  r = ctx.use('matplotlib-plot.draw').draw(x='1 2 3', y='4 5 6')\n"
        "      —— 跨扩展服务调用：在 repl 里画图，切到绘图扩展能看到\n"
        "      （返回值含 base64 图，建议赋值给变量，别让它作为末行回显）\n"
        "  ctx.http / notify / task / port / shared / bus / service —— 已授权\n"
        "  dir(ctx) 列出全部能力；ctx.list_services() 看注册的服务\n"
        "  末行写表达式会回显值；print() 的输出单独显示\n"
        "  for / def / 括号未闭合会进入续行（提示符变 ...），写完再运行\n"
        "  单次执行受内核看门狗限制（默认 5s，用户可调大）；重活用 ctx.task.every/at，或先请用户调大超时\n"
        "  /reset 清空命名空间"
    )


def _jsonable(v):
    """把任意对象压成可 JSON 序列化的形式。"""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in list(v)[:200]]
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in list(v.items())[:200]}
    return repr(v)


def _empty_error(error, started):
    """读路径失败时，返回与 run() 同构的结果，前端可直接复用 render()。"""
    return {
        "ok": False,
        "stdout": "",
        "stderr": "",
        "error": error,
        "ms": round((time.perf_counter() - started) * 1000, 1),
        "vars": sorted(k for k in _ns if not k.startswith("__")),
    }


def run_file(path):
    """按路径执行文件中的 Python 源码，结果与 run() 同构。

    直接复用持久命名空间：文件里定义的变量、函数、import，在后续 /eval
    里继续可用。等价于把该文件内容粘贴进 REPL 执行。
    """
    started = time.perf_counter()
    try:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("路径不能为空")
        if _ctx is None:
            raise RuntimeError("REPL 尚未就绪")
        # 路径语义（/ 开头、越界、目录项存在与否）全部由 ctx.vfs 裁定。
        source = _ctx.vfs.read_text(path.strip())
    except Exception as e:
        return _empty_error(type(e).__name__ + ": " + str(e), started)

    d = run(source)
    d["path"] = path
    return d


def browse(path="/"):
    """列一个 vfs 目录，供前端文件浏览器逐级下钻、点选文件填路径。

    只做"列这一层"，不递归、不过滤扩展名——路径语义和越界/..判定全交给
    ctx.vfs，扩展不重复实现。返回 parent 让前端能"返回上一级"，避免前端
    自己拼路径时把卷首段拼错。
    """
    started = time.perf_counter()
    if not isinstance(path, str):
        path = "/"
    path = path.strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    try:
        if _ctx is None:
            raise RuntimeError("REPL 尚未就绪")
        # 传进来的若是文件路径，退回其父目录，浏览器始终停在目录上。
        if not _ctx.vfs.is_dir(path):
            path = path.rstrip("/").rsplit("/", 1)[0] or "/"
        entries = []
        for it in _ctx.vfs.list(path) or []:
            name = str(it.get("name") or "")
            if not name:
                continue
            entries.append({
                "name": name,
                "dir": bool(it.get("dir")),
                "size": int(it.get("size") or 0),
            })
        trimmed = path.rstrip("/")
        if not trimmed:
            parent = None                       # 根目录没有上一级
        else:
            parent = trimmed.rsplit("/", 1)[0] or "/"
            if parent == trimmed:
                parent = None
        return {
            "ok": True,
            "path": path,
            "parent": parent,
            "entries": entries,
            "ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": type(e).__name__ + ": " + str(e),
            "path": path,
            "entries": [],
            "ms": round((time.perf_counter() - started) * 1000, 1),
        }


def run(code):
    """执行一段 Python，返回结构化结果给前端。"""
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "error": "代码为空"}

    out, err = io.StringIO(), io.StringIO()
    value = None
    showed = False
    started = time.perf_counter()

    # 借鉴 CPython 自带 console 的做法：先用 codeop 判断这段代码是「写完」还是「待续行」。
    # 手机端逐块输入时，for / def / 未闭合括号会让 ast.parse 直接抛 SyntaxError，
    # 体验很差。这里提前识别 incomplete，让前端显示「…」等待下一行，而不是报错。
    #
    # 注意 codeop 用的是交互式语义：复合块要额外的结尾空行才算结束，而手机端
    # 一次性提交的多行块通常没有那个空行。所以 codeop 说「未完成」时，再用
    # ast.parse 复核：ast 能解析就是完整的，只有它也解析不了才算真的待续行。
    try:
        incomplete = codeop.compile_command(code) is None
        if incomplete:
            try:
                ast.parse(code, mode="exec")
                incomplete = False
            except SyntaxError:
                pass
    except SyntaxError:
        incomplete = False  # 真语法错误，交给下面的 exec/traceback 处理
    if incomplete:
        return {
            "ok": False,
            "incomplete": True,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "vars": sorted(k for k in _ns if not k.startswith("__")),
        }

    try:
        tree = ast.parse(code, mode="exec")
        body = tree.body
        last = body[-1] if body else None

        if isinstance(last, ast.Expr):
            # 前面的语句先 exec，末行表达式单独 eval 回显
            head = ast.Module(body=body[:-1], type_ignores=[])
            expr = ast.Expression(body=last.value)
            with redirect_stdout(out), redirect_stderr(err):
                if head.body:
                    exec(compile(head, "<repl>", "exec"), _ns)
                value = eval(compile(expr, "<repl>", "eval"), _ns)
            showed = value is not None
        else:
            with redirect_stdout(out), redirect_stderr(err):
                exec(compile(tree, "<repl>", "exec"), _ns)
    except SystemExit as e:
        # exit()/quit()/sys.exit() 抛 SystemExit（BaseException 子类）。
        # 不接住会打断内核这次 HTTP 派发，前端看到 "Failed to fetch"。
        # 单独接住它、绝不碰 CallTimeout（看门狗要靠它穿透来停死循环）。
        return {
            "ok": False,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "error": "SystemExit: 已忽略退出调用（REPL 里 exit() 不会结束内核）",
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "vars": sorted(k for k in _ns if not k.startswith("__")),
        }
    except Exception:
        # 只捕获 Exception：watchdog 的 CallTimeout 是 BaseException，
        # 会穿透到这里由内核处理（停扩展），符合预期。
        return {
            "ok": False,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "error": traceback.format_exc(limit=12),
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "vars": sorted(k for k in _ns if not k.startswith("__")),
        }

    return {
        "ok": True,
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
        "result": _jsonable(value) if showed else None,
        "showed": showed,
        "ms": round((time.perf_counter() - started) * 1000, 1),
        "vars": sorted(k for k in _ns if not k.startswith("__")),
    }


def reset():
    """清空命名空间，恢复初始 ctx 注入。"""
    global _ns
    keys = [k for k in _ns if not k.startswith("__")]
    _ns.clear()
    _ns["__name__"] = "__repl__"
    if _ctx is not None:
        _ns["ctx"] = _ctx
    _ns["help_repl"] = _help
    _ns["run_file"] = run_file
    return {"ok": True, "cleared": keys, "vars": sorted(k for k in _ns if not k.startswith("__"))}


def state():
    return {
        "vars": sorted(k for k in _ns if not k.startswith("__")),
        "has_ctx": _ctx is not None,
    }


SERVICE = "repl.run"


def setup(ctx):
    _setup_ns(ctx)
    ctx.route.post("/eval", run)
    ctx.route.post("/run", run_file)
    ctx.route.post("/browse", browse)
    ctx.route.post("/reset", reset)
    ctx.route.get("/state", state)
    # 对外暴露跨扩展服务：契约见 SERVICE.md（由顶部 service-api 围栏生成）。
    # 不注册这里，其它扩展 ctx.use("repl.run") 只会拿到 ServiceNotFound。
    ctx.service.provide(SERVICE, {"run_file": run_file, "run": run})
    ctx.log.info("REPL 就绪：POST /eval {code} / POST /run {path} / POST /browse {path} / POST /reset / GET /state；服务 " + SERVICE)
