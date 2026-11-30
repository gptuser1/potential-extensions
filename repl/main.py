"""Runtime REPL — 在手机上把 Python 当交互式解释器用。

设计：
  * ns 是持久命名空间，变量 / 函数 / import 跨多次执行保留（REPL 的灵魂）。
  * 末行若是表达式，单独 eval 回显值；其余语句 exec。
  * stdout / stderr 重定向到缓冲区，随结果一起回传。
  * ctx 注入命名空间，可现场探索 kv / db / bus / store / http 等全部能力，
    相当于一个运行时控制台，写扩展时调试非常顺手。

本次新增：
  * run_file(path) / POST /run {path}：按「路径」读取源码并执行，复用同一
    命名空间与同一套执行/回显逻辑。路径是一棵以 / 为根的目录树：首段是
    根下的目录项，其余段是该项内的相对路径；未写目录项时用默认目录项。
    用户视角里只有「路径」，目录项的选择留在内核边界，不暴露给用户。
  * 帮助文本补上跨扩展服务调用示例（ctx.use(...)），与 AGENTS.md 的
    跨扩展调用契约一致。

稳定性：
  * 内核 watchdog 对 /eval 调用有默认 5s 超时，死循环会被注入 CallTimeout
    并停掉扩展。CallTimeout 继承 BaseException，下面只 except Exception，
    不会吞掉超时信号。前端提示「单次约 5 秒上限」，要长任务请用 task。
  * 这是自用扩展，ns 里是用户自己的代码，不做沙箱；能力边界就是 ctx 的权限。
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

# 未显式写目录项时的默认项。仅内部使用，不出现在帮助文本与前端文案里。
DEFAULT_DIR = "home"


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
        "  run_file('scripts/demo.py') —— 按路径执行文件，变量保留在同一命名空间\n"
        "  路径首段可指定根目录项，如 run_file('photos/a/b.py')\n"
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


def _resolve_source(path):
    """把用户给的路径解析成 (源码, 目录项, 相对路径)。

    路径空间与 httpd 一致：根目录下是目录项，首段命中目录项就作为该项，
    否则落默认项；其余段是项内相对路径。绝对路径、.. 、控制字符的拦截
    全部交给内核的卷适配器，这里不重复实现一遍防线。
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("路径不能为空")
    if _ctx is None:
        raise RuntimeError("REPL 尚未就绪")

    p = path.strip().lstrip("/")
    if not p:
        raise ValueError("路径不能为空")
    parts = p.split("/")

    names = _ctx.mount.names()
    if not names:
        raise RuntimeError("还没有可用的目录，请先到设置里添加")
    if parts[0] in names:
        directory = parts[0]
        rel = "/".join(parts[1:])
    else:
        directory = DEFAULT_DIR if DEFAULT_DIR in names else names[0]
        rel = p
    if not rel:
        raise ValueError("路径指向目录，请给出具体的文件")

    vol = _ctx.mount.get(directory)
    try:
        source = vol.read_text(rel)
    except PermissionError as e:
        raise PermissionError(f"无法读取路径 «{p}»：{e}") from e
    except (OSError, ValueError) as e:
        raise RuntimeError(f"无法读取路径 «{p}»：{type(e).__name__}: {e}") from e
    return source, directory, rel


def run_file(path):
    """按路径执行文件中的 Python 源码，结果与 run() 同构。

    直接复用持久命名空间：文件里定义的变量、函数、import，在后续 /eval
    里继续可用。等价于把该文件内容粘贴进 REPL 执行。
    """
    started = time.perf_counter()
    try:
        source, _, _ = _resolve_source(path)
    except Exception as e:
        return _empty_error(type(e).__name__ + ": " + str(e), started)

    d = run(source)
    d["path"] = path
    return d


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


def setup(ctx):
    _setup_ns(ctx)
    ctx.route.post("/eval", run)
    ctx.route.post("/run", run_file)
    ctx.route.post("/reset", reset)
    ctx.route.get("/state", state)
    ctx.log.info("REPL 就绪：POST /eval {code} / POST /run {path} / POST /reset / GET /state")
