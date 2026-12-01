"""Runtime REPL — 在手机上把 Python 当交互式解释器用。

设计：
  * ns 是持久命名空间，变量 / 函数 / import 跨多次执行保留（REPL 的灵魂）。
  * 末行若是表达式，单独 eval 回显值；其余语句 exec。
  * stdout / stderr 重定向到缓冲区，随结果一起回传。
  * ctx 注入命名空间，可现场探索 kv / db / bus / store / http / vfs 等全部
    能力，相当于一个运行时控制台，写扩展时调试非常顺手。
  * run_file(path) / POST /run {path}：按「路径」读取源码并执行，复用同一
    命名空间与同一套执行/回显逻辑；路径直接交给 ctx.vfs 的虚拟根。
  * service：ctx.use("repl.run").run_file(path) / .run(code) 同步执行脚本或
    代码片段，复用同一持久命名空间。★ 对外契约见 SERVICE.md（由下方围栏块自动生成）★
    典型用法：别的扩展把脚本写到 vfs 共享卷，再把虚拟路径交给本服务执行。

稳定性：
  * 内核 watchdog 对 /eval 调用有默认 5s 超时，死循环会被注入 CallTimeout
    并停掉扩展。CallTimeout 继承 BaseException，下面只 except Exception，
    不会吞掉超时信号。前端提示「单次约 5 秒上限」，要长任务请用 task。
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
         - {name: path, type: str, required: true, desc: "以 / 开头的 vfs 虚拟绝对路径，如 /home/scripts/plot.py；相对路径/越界/含 .. 一律转 {ok:false}"}
       returns:
         success:
           example: {ok: true, stdout: "", stderr: "", result: null, showed: false, ms: 12.3, vars: ["x", "plt"], path: "/home/scripts/plot.py"}
           notes: ["result 仅末行是表达式时回显其值，否则 null", "vars 为执行后命名空间里非 __ 开头的名字"]
         failure:
           raises: false
           example: {ok: false, error: "FileNotFoundError: /home/scripts/plot.py", ms: 1.0}
       constraints: ["5s 看门狗：同步执行，单次约 5 秒上限", "无沙箱：与 repl UI 共享同一持久命名空间", "只走 vfs 虚拟绝对路径，不碰 ctx.fs 私有区"]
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
     ctx.vfs.write_text("/home/scripts/plot_y_x2.py",
         "import matplotlib; matplotlib.use('Agg')\n"
         "import matplotlib.pyplot as plt, numpy as np\n"
         "plt.plot(np.linspace(-5,5,400), np.linspace(-5,5,400)**2)\n"
         "plt.savefig('/home/scripts/plot_y_x2.png')\n")
     res = ctx.use("repl.run").run_file("/home/scripts/plot_y_x2.py")
     if not res["ok"]:
         ...  # 把 res["error"] 回灌给模型自检改脚本
.. end-service-api::
"""

import ast
import builtins
import codeop
import io
import threading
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
        "  run_file('/home/scripts/demo.py') —— 按路径执行文件，变量留在同一命名空间\n"
        "  ctx.vfs.list('/') 看根下目录；ctx.vfs.list('/home') 看该目录下文件\n"
        "  r = ctx.use('matplotlib-plot.draw').draw(x='1 2 3', y='4 5 6')\n"
        "      —— 跨扩展服务调用：在 repl 里画图，切到绘图扩展能看到\n"
        "      （返回值含 base64 图，建议赋值给变量，别让它作为末行回显）\n"
        "  ctx.http / notify / task / port / store / bus / service —— 已授权\n"
        "  dir(ctx) 列出全部能力；ctx.list_services() 看注册的服务\n"
        "  末行写表达式会回显值；print() 的输出单独显示\n"
        "  for / def / 括号未闭合会进入续行（提示符变 ...），写完再运行\n"
        "  单次执行约 5 秒上限；重活用 ctx.task.every/at\n"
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


# ---------------------------------------------------------------- vfs 路径桥
# 脚本里写 open('/home/scripts/x.png','wb') 或 matplotlib/PIL 的 savefig，
# 最终都落到内置 open()。但 /home/scripts 是 ctx.vfs 的虚拟路径（底层走 SAF
# 授权树），真机文件系统里并不存在，原生 open 必然 FileNotFoundError。
# 执行脚本期间临时把 builtins.open 换成桥接版：命中「/挂载卷名/...」的虚拟
# 绝对路径就转给 ctx.vfs，其它路径一律透传给原生 open（库内部读字体/配置
# 等真实文件不受影响）。用锁串行化，避免并发请求互相覆盖 hook。

_open_hook_lock = threading.RLock()
_real_open = builtins.open


def _vfs_roots(ctx):
    """当前挂载的顶层目录项名（如 home、data）。"""
    try:
        return {item["name"] for item in ctx.vfs.list("/") if item.get("dir")}
    except Exception:
        return set()


class _VfsFile:
    """内存文件对象：write 攒在内存，close 时一次性写回 ctx.vfs。"""

    def __init__(self, ctx, vpath, mode, encoding=None):
        self._ctx = ctx
        self._vpath = vpath
        self._mode = mode
        self._encoding = encoding or "utf-8"
        self._binary = "b" in mode
        self._writable = any(c in mode for c in "wax+")
        self._closed = False
        data = b"" if self._binary else ""
        if any(c in mode for c in "ra+"):
            try:
                data = (ctx.vfs.read_bytes(vpath) if self._binary
                        else ctx.vfs.read_text(vpath, self._encoding))
            except FileNotFoundError:
                data = b"" if self._binary else ""
        self._buf = io.BytesIO(data) if self._binary else io.StringIO(data)
        if "a" in mode:
            self._buf.seek(0, io.SEEK_END)

    @property
    def name(self):
        return self._vpath

    @property
    def mode(self):
        return self._mode

    def write(self, s):
        return self._buf.write(s)

    def writelines(self, lines):
        return self._buf.writelines(lines)

    def read(self, *a):
        return self._buf.read(*a)

    def readline(self, *a):
        return self._buf.readline(*a)

    def readlines(self, *a):
        return self._buf.readlines(*a)

    def seek(self, *a):
        return self._buf.seek(*a)

    def tell(self):
        return self._buf.tell()

    def truncate(self, *a):
        return self._buf.truncate(*a)

    def flush(self):
        pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._writable:
            data = self._buf.getvalue()
            if self._binary:
                self._ctx.vfs.write_bytes(self._vpath, data)
            else:
                self._ctx.vfs.write_text(self._vpath, data, self._encoding)
        self._buf.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False

    def __iter__(self):
        return iter(self._buf)

    def __getattr__(self, name):
        return getattr(self._buf, name)


def _make_open(ctx, roots):
    """造一个只拦截 vfs 虚拟路径的 open；非虚拟路径原样透传。"""
    if not roots:
        return _real_open

    def _open(file, mode="r", *args, **kwargs):
        p = file
        if isinstance(p, bytes):
            try:
                p = p.decode("utf-8")
            except Exception:
                return _real_open(file, mode, *args, **kwargs)
        if isinstance(p, str) and p.startswith("/"):
            first = p[1:].split("/", 1)[0]
            if first in roots:
                enc = kwargs.get("encoding")
                if enc is None and len(args) >= 2:
                    enc = args[1]
                return _VfsFile(ctx, p, mode, enc)
        return _real_open(file, mode, *args, **kwargs)

    return _open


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

        # 执行期间把 open 桥接到 vfs：脚本里 savefig/open 写 /<卷名>/... 虚拟路径时
        # 落到共享卷，而不是真机上不存在的绝对路径。锁内安装，结束必恢复。
        with _open_hook_lock:
            builtins.open = _make_open(_ctx, _vfs_roots(_ctx))
            try:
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
            finally:
                builtins.open = _real_open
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


def setup(ctx):
    _setup_ns(ctx)
    ctx.route.post("/eval", run)
    ctx.route.post("/run", run_file)
    ctx.route.post("/reset", reset)
    ctx.route.get("/state", state)
    ctx.log.info("REPL 就绪：POST /eval {code} / POST /run {path} / POST /reset / GET /state")
