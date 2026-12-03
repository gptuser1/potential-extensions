"""webdav — 把 ctx.vfs 的一个挂载点暴露成可读写的 WebDAV 端点。

和 httpd 的区别：httpd 是回环地址上的只读静态站；这个要对外（0.0.0.0）
监听，让别的设备/客户端挂载，所以支持完整的读写方法集，并带可选 Basic
Auth。共享根是 / 下的一个挂载点（如 /home），/ 本身不可作为共享根——
它下面只有自动生成的目录项，没有可写空间。

路径语义全交给 ctx.vfs：URL 只做百分号解码 + 拒绝编码绕过和 . / .. 段，
拼到共享根下之后，存在性、目录判定、读写、防越界一律由 vfs 裁定。扩展
不认识卷、不拆首段、不碰真实文件系统。

实现方法（最小可用集）：
  OPTIONS / PROPFIND / GET / HEAD / PUT / MKCOL / DELETE / MOVE / COPY
  LOCK / UNLOCK 是「假锁」——只回一个 token 让 Windows 资源管理器肯写，
  不阻止并发（和 TinyWebDav 一样，单客户端写没问题，别两人同时改一个文件）。

PROPFIND 的 multistatus 拼装借鉴 wolf71/TinyWebDav 与 like-zdav 的结构，
后端全部换成 ctx.vfs；支持 allprop 与客户端指定的 prop 列表。

端口走 ctx.port.acquire/release 记账，启停可重复，不残留占用。
"""

import base64
import html
import mimetypes
import os
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

HOST = "0.0.0.0"
PORT = 31081
VERSION = "1.0.0"

ROOT_KEY = "root"
TOKEN_KEY = "token"

ALL_PROPS = [
    "resourcetype", "getcontentlength", "getlastmodified",
    "creationdate", "displayname", "getcontenttype", "getetag",
]

DAV_NS = "DAV:"


def _http_date(ts):
    try:
        return formatdate(float(ts or 0), usegmt=True)
    except Exception:
        return formatdate(0, usegmt=True)


def _norm_root(path):
    """共享根必须是 / 下的一级目录（挂载点），/ 本身非法。"""
    s = str(path or "").strip()
    if not s.startswith("/"):
        return ""
    parts = [p for p in s.split("/") if p]
    if len(parts) != 1:
        return ""
    if any(p in (".", "..") for p in parts) or "\\" in s:
        return ""
    return "/" + parts[0]


def _list_roots(vfs):
    try:
        return [
            {"name": it["name"], "path": "/" + it["name"]}
            for it in vfs.list("/") if it.get("dir")
        ]
    except Exception:
        return []


def _ensure_parents(vfs, vpath):
    """逐级建父目录；根 / 与一级目录项本身跳过（它们是视图节点）。"""
    parts = [p for p in vpath.split("/") if p]
    cur = ""
    for seg in parts[:-1]:
        cur += "/" + seg
        if cur.count("/") == 1:
            continue
        try:
            if not vfs.is_dir(cur):
                vfs.mkdir(cur)
        except PermissionError:
            pass


def _read_body(rfile, headers):
    """读请求体；不支持 chunked 上传（返回 -1 让调用方回 411）。"""
    if str(headers.get("Transfer-Encoding") or "").lower() == "chunked":
        return None
    try:
        n = int(headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return 0
    if n < 0:
        return 0
    return rfile.read(n) if n else b""


def _parse_props(body):
    """返回 (wished, allprop)。空体/解析失败 → 全部标准属性。"""
    if not body:
        return ALL_PROPS, True
    try:
        root = ET.fromstring(body)
    except Exception:
        return ALL_PROPS, True
    tag = root.tag.split("}")[-1]
    if tag != "propfind":
        return ALL_PROPS, True
    allprop = False
    wished = []
    for child in root:
        c = child.tag.split("}")[-1]
        if c == "allprop":
            allprop = True
        elif c == "prop":
            for p in child:
                wished.append(p.tag.split("}")[-1])
    if allprop or not wished:
        return ALL_PROPS, True
    return wished, False


def _prop_row(href, is_dir, size, mtime, wished):
    body = ""
    for wp in wished:
        if wp == "resourcetype":
            body += "<D:resourcetype>%s</D:resourcetype>" % (
                "<D:collection/>" if is_dir else ""
            )
        elif wp == "getcontentlength":
            if not is_dir:
                body += "<D:getcontentlength>%d</D:getcontentlength>" % int(size or 0)
            else:
                body += "<D:getcontentlength/>"
        elif wp == "getlastmodified":
            body += "<D:getlastmodified>%s</D:getlastmodified>" % _http_date(mtime)
        elif wp == "creationdate":
            body += "<D:creationdate>%s</D:creationdate>" % _http_date(mtime)
        elif wp == "displayname":
            name = href.rstrip("/").split("/")[-1] or "/"
            body += "<D:displayname>%s</D:displayname>" % html.escape(unquote(name))
        elif wp == "getcontenttype":
            if is_dir:
                body += "<D:getcontenttype>httpd/unix-directory</D:getcontenttype>"
            else:
                ctype = mimetypes.guess_type(unquote(href))[0] or "application/octet-stream"
                body += "<D:getcontenttype>%s</D:getcontenttype>" % html.escape(ctype)
        elif wp == "getetag":
            body += '<D:getetag>"%s-%s"</D:getetag>' % (int(size or 0), int(mtime or 0))
        else:
            body += "<D:%s/>" % wp
    uri = quote(unquote(href), safe="/")
    return (
        "<D:response><D:href>%s</D:href><D:propstat><D:prop>%s</D:prop>"
        "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
    ) % (html.escape(uri), body)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "potential-webdav/" + VERSION

    def log_message(self, fmt, *args):
        pass

    # ---- 基础 ----

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("MS-Author-Via", "DAV")
        extra = dict(extra or {})
        # extra 里的头优先生效（HEAD 用它声明真实大小，避免发重复的 Content-Length）
        if not any(k.lower() == "content-length" for k in extra):
            self.send_header("Content-Length", str(len(body)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _auth_ok(self):
        token = self.server.token
        if not token:
            return True
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
            _, _, pwd = decoded.partition(":")
            return pwd == token
        except Exception:
            return False

    def _deny(self):
        self._send(
            401, b"unauthorized",
            extra={"WWW-Authenticate": 'Basic realm="potential-webdav"'},
        )

    def _map(self, url_path):
        """URL 路径 → vfs 虚拟路径（拼到共享根下），None 表示非法。"""
        dec = unquote(urlsplit(url_path).path)
        if "\\" in dec or any(s in (".", "..") for s in dec.split("/")):
            return None
        root = self.server.root
        rel = dec.strip("/")
        return root if not rel else root + "/" + rel

    def _path(self):
        """鉴权 + 解析 URL 到 vfs 虚拟路径；失败时已回响应并返回 None。"""
        if not self._auth_ok():
            self._deny()
            return None
        mapped = self._map(self.path)
        if mapped is None:
            self._send(403, b"forbidden")
        return mapped

    def _dest(self):
        dest = self.headers.get("Destination") or ""
        return self._map(dest) if dest else None

    @staticmethod
    def _map_err(e):
        if isinstance(e, PermissionError):
            return 403
        if isinstance(e, FileNotFoundError):
            return 404
        return 500

    # ---- WebDAV 方法 ----

    def do_OPTIONS(self):
        if not self._auth_ok():
            return self._deny()
        self._send(200, b"", extra={
            "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, PROPFIND, "
                     "PROPPATCH, MOVE, COPY, LOCK, UNLOCK",
            "DAV": "1, 2",
        })

    def do_PROPFIND(self):
        vpath = self._path()
        if vpath is None:
            return
        body = _read_body(self.rfile, self.headers)
        if body is None:
            return self._send(411, b"chunked request body not supported")
        wished, _ = _parse_props(body)
        vfs = self.server.vfs
        depth = (self.headers.get("Depth") or "1").strip().lower()
        if depth not in ("0", "1"):
            depth = "1"  # infinity 当 1 处理，避免递归爆量
        try:
            if not vfs.exists(vpath):
                return self._send(404, b"not found")
            is_dir = vfs.is_dir(vpath)
            rows = [_prop_row(
                urlsplit(self.path).path, is_dir,
                vfs.size(vpath) if not is_dir else 0,
                self._mtime(vfs, vpath), wished,
            )]
            if depth == "1" and is_dir:
                for it in vfs.list(vpath) or []:
                    name = str(it.get("name") or "")
                    if not name:
                        continue
                    child = vpath.rstrip("/") + "/" + name
                    href = urlsplit(self.path).path.rstrip("/") + "/" + name
                    rows.append(_prop_row(
                        href, bool(it.get("dir")), int(it.get("size") or 0),
                        it.get("mtime") or 0, wished,
                    ))
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">' + "".join(rows) + "</D:multistatus>"
            )
            self._send(207, xml, ctype="application/xml; charset=utf-8")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    @staticmethod
    def _mtime(vfs, vpath):
        """取文件/目录自身的 mtime：父目录 list 里按名字找对应项。"""
        parent = vfs_dir_of(vpath)
        name = vpath.rstrip("/").split("/")[-1]
        try:
            for it in vfs.list(parent) or []:
                if str(it.get("name") or "") == name:
                    return it.get("mtime") or 0
        except Exception:
            pass
        return 0

    def do_GET(self):
        vpath = self._path()
        if vpath is None:
            return
        vfs = self.server.vfs
        try:
            if not vfs.exists(vpath):
                return self._send(404, b"not found")
            if vfs.is_dir(vpath):
                return self._send(405, b"collection", extra={"Allow": "OPTIONS, PROPFIND, MKCOL, DELETE"})
            data = vfs.read_bytes(vpath)
        except Exception as e:
            return self._send(self._map_err(e), str(e))
        ctype = mimetypes.guess_type(unquote(vpath))[0] or "application/octet-stream"
        rng = self.headers.get("Range") or ""
        extra = {"Accept-Ranges": "bytes"}
        if rng.startswith("bytes="):
            try:
                spec = rng[6:].strip()
                if "-" in spec:
                    a, _, b = spec.partition("-")
                    start = int(a) if a else 0
                    end = int(b) if b else len(data) - 1
                    end = min(end, len(data) - 1)
                    if 0 <= start <= end < len(data):
                        data = data[start:end + 1]
                        extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, end + 1)
                        return self._send(206, data, ctype, extra)
            except (ValueError, TypeError):
                pass
        self._send(200, data, ctype, extra)

    def do_HEAD(self):
        vpath = self._path()
        if vpath is None:
            return
        vfs = self.server.vfs
        try:
            if not vfs.exists(vpath) or vfs.is_dir(vpath):
                return self._send(404, b"")
            size = vfs.size(vpath)
        except Exception as e:
            return self._send(self._map_err(e), b"")
        ctype = mimetypes.guess_type(unquote(vpath))[0] or "application/octet-stream"
        self._send(200, b"", ctype, {"Content-Length": str(size)})

    def do_PUT(self):
        vpath = self._path()
        if vpath is None:
            return
        data = _read_body(self.rfile, self.headers)
        if data is None:
            return self._send(411, b"chunked not supported")
        vfs = self.server.vfs
        try:
            _ensure_parents(vfs, vpath)
            existed = vfs.exists(vpath)
            vfs.write_bytes(vpath, data)
            self._send(204 if existed else 201, b"")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    def do_MKCOL(self):
        vpath = self._path()
        if vpath is None:
            return
        vfs = self.server.vfs
        try:
            if vfs.exists(vpath):
                return self._send(405, b"exists")
            _ensure_parents(vfs, vpath)
            vfs.mkdir(vpath)
            self._send(201, b"")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    def do_DELETE(self):
        vpath = self._path()
        if vpath is None:
            return
        vfs = self.server.vfs
        try:
            if not vfs.exists(vpath):
                return self._send(404, b"not found")
            vfs.remove(vpath)
            self._send(204, b"")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    def do_MOVE(self):
        src = self._path()
        if src is None:
            return
        dst = self._dest()
        if not dst:
            return self._send(400, b"bad destination")
        vfs = self.server.vfs
        overwrite = self.headers.get("Overwrite", "T").strip().upper() != "F"
        try:
            if not vfs.exists(src):
                return self._send(404, b"not found")
            if vfs.exists(dst) and not overwrite:
                return self._send(412, b"precondition failed")
            _ensure_parents(vfs, dst)
            vfs.rename(src, dst)
            self._send(201 if vfs.exists(dst) else 204, b"")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    def do_COPY(self):
        src = self._path()
        if src is None:
            return
        dst = self._dest()
        if not dst:
            return self._send(400, b"bad destination")
        vfs = self.server.vfs
        overwrite = self.headers.get("Overwrite", "T").strip().upper() != "F"
        try:
            if not vfs.exists(src):
                return self._send(404, b"not found")
            if vfs.exists(dst) and not overwrite:
                return self._send(412, b"precondition failed")
            _ensure_parents(vfs, dst)

            def rec(s, d):
                if vfs.is_dir(s):
                    if not vfs.exists(d):
                        vfs.mkdir(d)
                    for it in vfs.list(s) or []:
                        nm = str(it.get("name") or "")
                        if nm:
                            rec(s.rstrip("/") + "/" + nm, d.rstrip("/") + "/" + nm)
                else:
                    vfs.write_bytes(d, vfs.read_bytes(s))

            rec(src, dst)
            self._send(201, b"")
        except Exception as e:
            self._send(self._map_err(e), str(e))

    def do_PROPPATCH(self):
        vpath = self._path()
        if vpath is None:
            return
        _read_body(self.rfile, self.headers)
        try:
            if not self.server.vfs.exists(vpath):
                return self._send(404, b"not found")
        except Exception as e:
            return self._send(self._map_err(e), str(e))
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:"><D:response>'
            '<D:href>%s</D:href><D:propstat><D:prop/>'
            '<D:status>HTTP/1.1 200 OK</D:status></D:propstat>'
            '</D:response></D:multistatus>'
        ) % html.escape(quote(urlsplit(self.path).path, safe="/"))
        self._send(207, xml, ctype="application/xml; charset=utf-8")

    def do_LOCK(self):
        vpath = self._path()
        if vpath is None:
            return
        try:
            if not self.server.vfs.exists(vpath):
                return self._send(404, b"not found")
        except Exception as e:
            return self._send(self._map_err(e), str(e))
        token = "opaquelocktoken:potential-" + str(abs(hash(vpath)))
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
            '<D:locktype><D:write/></D:locktype><D:lockscope><D:exclusive/></D:lockscope>'
            '<D:depth>0</D:depth><D:timeout>Second-3600</D:timeout>'
            '<D:locktoken><D:href>%s</D:href></D:locktoken>'
            '</D:activelock></D:lockdiscovery></D:prop>'
        ) % html.escape(token)
        self._send(200, xml, ctype="application/xml; charset=utf-8")

    def do_UNLOCK(self):
        vpath = self._path()
        if vpath is None:
            return
        self._send(204, b"")


def vfs_dir_of(vpath):
    """取父路径；一级目录项的父是 /，用 list('/') 拿它的 mtime（恒为 0）。"""
    parts = [p for p in vpath.split("/") if p]
    return "/" if len(parts) <= 1 else "/" + "/".join(parts[:-1])


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, vfs, root, token, logger):
        self.vfs = vfs
        self.root = root
        self.token = token
        self.logger = logger
        self.hits = 0
        super().__init__(addr, Handler)


_boot_lock = threading.Lock()
_lock = threading.RLock()
_server = None
_thread = None
_ctx = None
_error = ""
_started_at = 0.0
_port = 0


def _url(port=None):
    return "http://<设备IP>:%d/" % (port or _port or PORT)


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
    global _server, _thread, _error, _started_at, _port
    with _boot_lock:
        if _running():
            return True, ""
        _stop()
        root = _norm_root(ctx.kv.get(ROOT_KEY))
        if not root:
            msg = "请先在「共享目录」里选择一个 / 下的目录后再启动。"
            _set_error(msg)
            return False, msg
        try:
            if not ctx.vfs.is_dir(root):
                msg = "共享目录 %s 不存在或不可用。" % root
                _set_error(msg)
                return False, msg
        except Exception as e:
            msg = "读取共享目录失败：%s" % e
            _set_error(msg)
            return False, msg
        try:
            port = ctx.port.acquire(PORT)
        except Exception as e:
            msg = "申请端口失败：%s" % e
            _set_error(msg)
            return False, msg
        token = str(ctx.kv.get(TOKEN_KEY) or "")
        try:
            srv = Server((HOST, port), ctx.vfs, root, token, ctx.log)
        except OSError as e:
            ctx.port.release(port)
            msg = "无法监听 %s:%d：%s" % (HOST, port, e)
            _set_error(msg)
            return False, msg
        except Exception as e:
            ctx.port.release(port)
            msg = "启动失败：%s: %s" % (type(e).__name__, e)
            _set_error(msg)
            return False, msg
        th = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="webdav",
            daemon=True,
        )
        with _lock:
            _server, _thread = srv, th
            _port = port
            _started_at = time.time()
            _error = ""
        th.start()
        ctx.log.info("webdav 已启动 %s，共享目录 %s" % (_url(port), root))
        return True, ""


def _status(ctx):
    with _lock:
        running = _server is not None and _thread is not None and _thread.is_alive()
        hits = _server.hits if _server is not None else 0
        error = _error
        port = _port or PORT
        started_at = _started_at
    root = _norm_root(ctx.kv.get(ROOT_KEY))
    token = str(ctx.kv.get(TOKEN_KEY) or "")
    return {
        "ok": True,
        "running": running,
        "url": _url(port),
        "host": HOST,
        "port": port,
        "root": root,
        "roots": _list_roots(ctx.vfs),
        "has_token": bool(token),
        "hits": hits,
        "kernel": ctx.kernel,
        "version": VERSION,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started_at)) if started_at else "",
        "error": error,
    }


def setup(ctx):
    global _ctx
    _ctx = ctx

    def status():
        return _status(ctx)

    def set_root(path=""):
        root = _norm_root(path)
        if not root:
            return {"ok": False, "error": "共享目录需为 / 下的一级目录，/ 本身不可选。", "status": _status(ctx)}
        try:
            if not ctx.vfs.is_dir(root):
                return {"ok": False, "error": "%s 不存在或不是目录。" % root, "status": _status(ctx)}
        except Exception as e:
            return {"ok": False, "error": str(e), "status": _status(ctx)}
        ctx.kv.set(ROOT_KEY, root)
        running = _running()
        if running:
            _stop()
            ok, msg = _boot(ctx)
            if not ok:
                return {"ok": False, "error": msg, "status": _status(ctx)}
        return {"ok": True, "root": root, "restarted": running, "status": _status(ctx)}

    def set_token(token=""):
        ctx.kv.set(TOKEN_KEY, str(token or "").strip())
        running = _running()
        if running:
            _stop()
            ok, msg = _boot(ctx)
            if not ok:
                return {"ok": False, "error": msg, "status": _status(ctx)}
        return {"ok": True, "status": _status(ctx)}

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
    ctx.route.get("/roots", lambda: {"ok": True, "roots": _list_roots(ctx.vfs)})
    ctx.route.post("/root", set_root)
    ctx.route.post("/token", set_token)
    ctx.route.post("/start", start)
    ctx.route.post("/stop", stop)
    ctx.route.post("/restart", restart)

    if _norm_root(ctx.kv.get(ROOT_KEY)):
        _boot(ctx)


def teardown(ctx=None):
    _stop()
    if ctx is not None:
        ctx.log.info("webdav 已停止")


run = setup
shutdown = teardown
