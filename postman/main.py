"""轻量 Postman — 后端代发 HTTP 请求。

扩展页面跑在独立 WebView，直接 fetch 外部 URL 会撞浏览器 CORS。
这里借 ctx.http 在 Python 侧代发，绕开 CORS、可携带任意自定义头并读完整响应。

移植自 kbox 的同名插件：kbox 由 Cloudflare Worker 代发，这里由 App 内核的
HttpClient 代发。接口保持一致（POST /request），前端 UX 也一并移植并做手机适配。
"""

import ipaddress
import socket

# 单次响应体上限：防止超大响应撑爆内存 / WebView。kbox 版是 5MB，这里保持一致。
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

# 单次请求读取超时（秒）。扩展 handler 看门狗上限 5 秒，读取给 8 秒，
# 让「连得上但服务端慢」的请求有机会完成，但仍受内核整体超时约束。
READ_TIMEOUT = 8


def _is_private_host(host: str) -> bool:
    """轻量 SSRF 防护：拒绝内网/回环/链路本地/保留地址。

    和 kbox 版同样只允许公网 http/https。在手机上作用域有限，但能防止
    恶意 URL 借扩展探测设备局域网服务，保留这层是低成本的稳妥做法。
    """
    h = host.lower().strip("[]")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    # 先试 IP 字面量（含 IPv6）
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback or ip.is_link_local \
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    except ValueError:
        pass
    # 域名：解析后逐个 IP 判断，挡住指向内网的 DNS 记录（DNS rebinding 的静态部分）
    try:
        infos = socket.getaddrinfo(h, None)
    except OSError:
        return False  # 解析失败交给实际请求报错
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if ip.is_private or ip.is_loopback or ip.is_link_local \
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                return True
        except ValueError:
            continue
    return False


def _safe_url(raw: str):
    """校验 URL：只接受 http/https 且目标不是内网地址。"""
    from urllib.parse import urlsplit

    raw = (raw or "").strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("URL 格式无效，仅支持 http/https")
    host = parts.hostname or ""
    if not host:
        raise ValueError("URL 缺少主机名")
    if _is_private_host(host):
        raise ValueError("不允许访问内网/本地地址: " + host)
    return raw


def setup(ctx):
    def request(method="GET", url="", headers=None, body=""):
        """代发一个 HTTP 请求。

        参数由内核从 POST JSON body 按名注入：
          method  — 请求方法
          url     — 目标地址
          headers — 自定义请求头 dict
          body    — 请求体文本（仅 POST/PUT/PATCH）
        返回 {status, statusText, headers, body}；错误返回 (status, {error})。
        """
        method = str(method or "GET").upper()
        url = str(url or "")
        headers = headers if isinstance(headers, dict) else {}
        # 头名/值统一成字符串，避免注入非字符串导致 requests 抛异常
        headers = {str(k): str(v) for k, v in headers.items()}
        body = "" if body is None else str(body)

        if not url:
            return 400, {"error": "缺少 URL"}
        try:
            safe = _safe_url(url)
        except ValueError as e:
            return 400, {"error": str(e)}

        send_body = body if method in ("POST", "PUT", "PATCH") and body else None
        resp = None
        try:
            resp = ctx.http.request(
                method, safe,
                headers=headers,
                data=send_body,
                timeout=(5, READ_TIMEOUT),
                allow_redirects=True,
            )
        except TimeoutError:
            return 504, {"error": "请求超时（服务端响应太慢）"}
        except ConnectionError as e:
            return 502, {"error": "连接失败: " + str(e)}
        except Exception as e:
            return 502, {"error": type(e).__name__ + ": " + str(e)}

        # 按字节截断再解码，避免半个字符导致的乱码；替换不可解码字节。
        raw = resp.content[:MAX_RESPONSE_BYTES]
        text = raw.decode("utf-8", "replace")
        if len(resp.content) > MAX_RESPONSE_BYTES:
            text += "\n…(响应体已截断至 %d KB)" % (MAX_RESPONSE_BYTES // 1024)

        return {
            "ok": True,
            "status": resp.status,
            "statusText": resp.reason or "",
            "headers": dict(resp.headers),
            "body": text,
        }

    ctx.route.post("/request", request)
