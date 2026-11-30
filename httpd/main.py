"""httpd — 把 ctx.vfs 暴露成回环地址上的只读静态站点。

文件系统只有一棵树，由内核的 ctx.vfs 提供：
    /                 根目录
    /home             根下的一个目录
    /home/index.html  home 目录里的文件

扩展不认识卷、不拆首段、不枚举目录项：URL 路径就是 ctx.vfs 的虚拟绝对路径，
直接交给 is_dir / is_file / list / read_bytes。根目录列表、index.html 优先、
目录浏览、路径防穿越，全部由 ctx.vfs 与 HTTP 解码层各管一段，不在扩展里
重复实现一遍。

实现要点：
  * HTTP 层只负责百分号解码与拒绝编码绕过；路径语义由 ctx.vfs 统一裁定。
  * 目录有 index.html 时优先返回；没有则生成 Index of 目录浏览页。
  * 只读，不提供上传/删除/脚本执行。
  * 端口走 ctx.port.acquire/release 记账，启停可重复，不残留占用。
"""

import html
import mimetypes
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

HOST = "127.0.0.1"
PORT = 31080
VERSION = "1.2.0"

MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".yaml": "text/plain; charset=utf-8",
    ".yml": "text/plain; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
    ".wasm": "application/wasm",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


class BadPath(Exception):
    """请求路径不合法，统一回 403。"""


def _mime(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in MIME:
        return MIME[ext]
    guess, _ = mimetypes.guess_type(name)
    if guess:
        if guess.startswith("text/") and "charset" not in guess:
            return guess + "; charset=utf-8"
        return guess
    return "application/octet-stream"


def _fmt_size(n):
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"


def _fmt_time(ts):
    try:
        ts = int(ts or 0)
        if ts <= 0:
            return "—"
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return "—"


def _decode_path(raw_path):
    """返回 (ctx.vfs 的虚拟绝对路径, 是否以 / 结尾)，非法 URI 抛 BadPath。

    这里只做 HTTP 该做的事：百分号解码 + 拒绝编码绕过。路径本身的合法性
    （/ 开头、控制字符、. / .. 段、反斜杠）由 ctx.vfs 统一裁定，不在这层
    重复一遍防线。做两次解码是为了拦住 %252e%252e 这类二次编码穿越，
    服务时只使用第一次解码后的路径。
    """
    if any(ord(c) < 32 for c in raw_path):
        raise BadPath()
    try:
        path = urlsplit(raw_path).path
        path = unquote(path, encoding="utf-8", errors="strict")
        twice = unquote(path, encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError):
        raise BadPath()

    if "\x00" in path or "\\" in path or "\x00" in twice or "\\" in twice:
        raise BadPath()

    def bad(p):
        return any(seg in (".", "..") for seg in p.split("/"))

    if bad(path) or bad(twice):
        raise BadPath()
    if not path.startswith("/"):
        path = "/" + path
    return path, path.endswith("/")


def _page(title, body):
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root{{color-scheme:dark}}
*{{box-sizing:border-box}}
body{{margin:0;background:#0B0D10;color:#E8ECF2;
  font:14px/1.6 -apple-system,"Noto Sans SC","PingFang SC",system-ui,sans-serif}}
.wrap{{max-width:920px;margin:0 auto;padding:28px 18px 60px}}
h1{{font-size:19px;margin:0 0 4px;font-weight:650}}
.sub{{color:#7F8B99;font-size:12px;margin-bottom:18px}}
table{{width:100%;border-collapse:collapse;background:#141920;
  border:1px solid #252C35;border-radius:12px;overflow:hidden}}
th,td{{padding:9px 12px;text-align:left;border-bottom:1px solid #20262E;
  font-size:13px;white-space:nowrap}}
th{{color:#7F8B99;font-weight:550;font-size:11.5px;letter-spacing:.3px}}
tr:last-child td{{border-bottom:0}}
td.name{{white-space:normal;word-break:break-word}}
td.name a{{color:#E8ECF2;text-decoration:none}}
td.name a:hover{{color:#4C8DFF}}
.dir a{{color:#9CC0FF;font-weight:550}}
td.size,td.time{{color:#7F8B99;font-variant-numeric:tabular-nums}}
.empty{{padding:26px;text-align:center;color:#5C6773}}
footer{{margin-top:18px;color:#4B535C;font-size:11.5px}}
</style></head><body><div class="wrap">{body}</div></body></html>"""


def _error_body(status, message):
    return _page(
        f"{status}",
        f"<h1>{status}</h1><div class='sub'>{html.escape(message)}</div>"
        f"<footer>Potential httpd · 只读静态服务</footer>",
    )


def _listing_body(display, items, show_parent=True):
    rows = []
    if show_parent:
        rows.append(
            "<tr><td class='name dir'><a href='../'>../</a></td>"
            "<td class='size'>—</td><td class='time'>—</td></tr>"
        )
    for it in sorted(
        items, key=lambda x: (not bool(x.get("dir")), str(x.get("name", "")).lower())
    ):
        name = str(it.get("name") or "")
        if not name:
            continue
        is_dir = bool(it.get("dir"))
        href = quote(name, safe="") + ("/" if is_dir else "")
        label = html.escape(name) + ("/" if is_dir else "")
        size = "—" if is_dir else _fmt_size(it.get("size"))
        mtime = _fmt_time(it.get("mtime"))
        cls = "name dir" if is_dir else "name"
        rows.append(
            f"<tr><td class='{cls}'><a href='{href}'>{label}</a></td>"
            f"<td class='size'>{size}</td><td class='time'>{mtime}</td></tr>"
        )
    if not rows:
        rows.append("<tr><td colspan='3' class='empty'>空目录</td></tr>")
    body = (
        f"<h1>Index of {html.escape(display)}</h1>"
        f"<div class='sub'>{html.escape(display)}</div>"
        "<table><thead><tr><th>名称</th><th>大小</th><th>修改时间</th></tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table>"
        "<footer>Potential httpd · 只读静态服务</footer>"
    )
    return _page("Index of " + display, body)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PotentialHTTPD/" + VERSION
    sys_version = ""

    def do_GET(self):
        self._serve(head=False)

    def do_HEAD(self):
        self._serve(head=True)

    def log_message(self, fmt, *args):
        # 本地静态服务，不逐条刷日志；启动/停止/错误由扩展 logger 记录。
        pass

    def _serve(self, head):
        srv = self.server
        with srv.hit_lock:
            srv.hits += 1

        try:
            path, trailing = _decode_path(self.path)
        except BadPath:
            return self._error(403, "路径不合法", head)

        vfs = srv.vfs
        try:
            if vfs.is_dir(path):
                if not trailing and path != "/":
                    loc = quote(path + "/", safe="/")
                    self.send_response(301)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                index = path.rstrip("/") + "/index.html"
                if vfs.is_file(index):
                    return self._file(vfs, index, head)
                return self._listing_html(
                    path, vfs.list(path), head, show_parent=(path != "/")
                )
            if vfs.is_file(path):
                return self._file(vfs, path, head)
            return self._error(404, "找不到 " + path, head)
        except PermissionError:
            return self._error(403, "没有权限读取该路径", head)
        except (FileNotFoundError, OSError):
            return self._error(404, "找不到 " + path, head)
        except ValueError as e:
            return self._error(413, str(e), head)

    def _file(self, vfs, vpath, head):
        ctype = _mime(vpath.rsplit("/", 1)[-1])
        if head:
            self._headers(200, ctype, vfs.size(vpath))
            return
        data = vfs.read_bytes(vpath)
        self._headers(200, ctype, len(data))
        self.wfile.write(data)

    def _listing_html(self, display, items, head, show_parent=True):
        body = _listing_body(display, items, show_parent).encode("utf-8")
        self._headers(200, "text/html; charset=utf-8", len(body))
        if not head:
            self.wfile.write(body)

    def _error(self, status, message, head):
        body = _error_body(status, message).encode("utf-8")
        self._headers(status, "text/html; charset=utf-8", len(body))
        if not head:
            self.wfile.write(body)

    def _headers(self, status, ctype, length):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(int(length)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, vfs, logger):
        self.vfs = vfs
        self.logger = logger
        self.hits = 0
        self.hit_lock = threading.Lock()
        super().__init__(addr, handler)


_boot_lock = threading.Lock()
_lock = threading.RLock()
_server = None
_thread = None
_ctx = None
_error = ""
_started_at = 0.0
_port = 0


def _url(port=None):
    return f"http://{HOST}:{port or _port or PORT}/"


def _running():
    with _lock:
        return _server is not None and _thread is not None and _thread.is_alive()


def _set_error(msg):
    global _error
    with _lock:
        _error = str(msg or "")


def _stop():
    global _server, _thread, _started_at, _port
    with _lock:
        srv, th = _server, _thread
        port, _port = _port, 0
        _server = None
        _thread = None
        _started_at = 0.0
    if port and _ctx is not None:
        try:
            _ctx.port.release(port)
        except Exception:
            pass
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
    if th is not None and th.is_alive() and th is not threading.current_thread():
        th.join(timeout=2)


def _boot(ctx):
    """启动静态服务；失败时记录 _error，不抛给加载器。"""
    global _server, _thread, _error, _started_at, _port
    with _boot_lock:
        if _running():
            return True, ""
        _stop()
        try:
            port = ctx.port.acquire(PORT)
        except Exception as e:
            msg = f"申请端口失败：{e}"
            _set_error(msg)
            ctx.log.error("httpd: " + msg)
            return False, msg
        try:
            srv = Server((HOST, port), Handler, ctx.vfs, ctx.log)
        except OSError as e:
            ctx.port.release(port)
            msg = f"无法监听 {HOST}:{port}：{e}"
            if getattr(e, "errno", None) in (48, 98):
                msg += "。端口已被占用；请释放后重试。"
            _set_error(msg)
            ctx.log.error("httpd: " + msg)
            return False, msg
        except Exception as e:
            ctx.port.release(port)
            msg = f"启动失败：{type(e).__name__}: {e}"
            _set_error(msg)
            ctx.log.error("httpd: " + msg)
            return False, msg

        th = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="httpd",
            daemon=True,
        )
        with _lock:
            _server, _thread = srv, th
            _port = port
            _started_at = time.time()
            _error = ""
        th.start()
        try:
            count = len(ctx.vfs.list("/"))
        except Exception:
            count = 0
        ctx.log.info(f"httpd 已启动 {_url(port)}，根目录 /，{count} 个目录项")
        return True, ""


def _status(ctx):
    with _lock:
        running = _server is not None and _thread is not None and _thread.is_alive()
        started_at = _started_at
        hits = _server.hits if _server is not None else 0
        error = _error
        port = _port or PORT
    out = {
        "ok": True,
        "running": running,
        "url": _url(port),
        "host": HOST,
        "port": port,
        "root": "/",
        "entries": 0,
        "hits": hits,
        "kernel": ctx.kernel,
        "version": VERSION,
        "started_at": _fmt_time(started_at),
        "error": error,
    }
    try:
        out["entries"] = len(ctx.vfs.list("/"))
    except Exception as e:
        out["ok"] = False
        if not out["error"]:
            out["error"] = str(e)
    return out


def setup(ctx):
    global _ctx
    _ctx = ctx

    def status():
        return _status(ctx)

    def start():
        ok, msg = _boot(ctx)
        return {"ok": ok, "error": msg, "status": _status(ctx)}

    def stop():
        _stop()
        return {"ok": True, "status": _status(ctx)}

    def restart():
        _stop()
        ok, msg = _boot(ctx)
        return {"ok": ok, "error": msg, "status": _status(ctx)}

    ctx.route.get("/status", status)
    ctx.route.post("/start", start)
    ctx.route.post("/stop", stop)
    ctx.route.post("/restart", restart)
    _boot(ctx)


def teardown(ctx=None):
    _stop()
    if ctx is not None:
        ctx.log.info("httpd 已停止")


# 平台实际调用 setup / teardown；保留 run / shutdown 别名，方便按需求描述阅读。
run = setup
shutdown = teardown
