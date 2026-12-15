"""TMP.link HTTP 客户端。

两套端点的响应格式不一样，这里按真实响应封装，调用方只见 Result：
  upload_cli     -> {"status":1,"data":"<ukey>"}          裸 JSON，没有 debug
  services/direct -> {"status":1,"data":...,"debug":[...]} 带 debug

list_of_direct 的空结果不是空数组，而是 {"data":false,"status":0}——
这是"还没有直链"，不是错误，directs() 把它归一成空列表。
"""

UPLOAD_URL = "https://tmp-cli.vx-cdn.com/app/upload_cli"
DIRECT_URL = "https://tmp-api.vx-cdn.com/services/direct"

# services/direct 的状态码
DIRECT_STATUS = {
    1: "成功",
    0: "失败",
    1001: "文件不存在",
    1002: "内部错误",
    1003: "直链不存在",
    1005: "文件未就绪",
}

# upload_cli 的状态码（和 direct 那套不同）
UPLOAD_STATUS = {
    1: "成功",
    0: "请求无效",
    2: "文件超限",
    3: "服务繁忙",
    4: "私有空间不足",
    5: "当日配额用尽",
    6: "Key 失效",
}

# 存储模式（model 参数）
MODELS = {99: "永久", 0: "24 小时", 1: "3 天", 2: "7 天"}


class Result:
    """统一返回值。ok 为 False 时 error 是人可读的原因。"""

    __slots__ = ("ok", "data", "error")

    def __init__(self, ok, data=None, error=None):
        self.ok = ok
        self.data = data
        self.error = error

    def __repr__(self):
        return f"<Result ok={self.ok} data={self.data!r} error={self.error!r}>"


def _fail(msg):
    return Result(False, None, msg)


class Client:
    """无状态客户端。http 是 ctx.http，key 是当前 API Key。

    每次请求都带 key，所以换 Key 只要换一个 Client 实例，不用重建内核能力。
    """

    def __init__(self, http, key):
        self.http = http
        self.key = str(key or "").strip()

    def _direct(self, action, **extra):
        """POST services/direct，返回原始 body dict；网络/解析错误返回 None。"""
        if not self.key:
            return None
        form = {"action": action, "key": self.key}
        for k, v in extra.items():
            if v is not None:
                form[k] = str(v)
        try:
            r = self.http.post(DIRECT_URL, data=form)
            body = r.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    @staticmethod
    def _status(body):
        """把 status 码翻成人可读原因；成功返回 (True, None)。"""
        if body is None:
            return False, "网络或响应解析失败"
        code = body.get("status")
        if code == 1:
            return True, None
        msg = DIRECT_STATUS.get(code) or UPLOAD_STATUS.get(code) or f"状态码 {code}"
        return False, msg

    # ---- 查询 ----

    def quota(self):
        """返回配额字节数。"""
        body = self._direct("quota")
        ok, err = self._status(body)
        if not ok:
            return _fail(err)
        data = body.get("data") or {}
        return Result(True, int(data.get("quota") or 0))

    def workspace(self, page=1):
        """返回 [{name, size, ukey}]。

        和 list_of_direct 一样，空仓库返回 data=false + status=0，
        这表示「还没上传过文件」，不是错误，归一成空列表。
        """
        body = self._direct("list_of_workspace", page=page)
        if body is None:
            return _fail("网络或响应解析失败")
        if body.get("status") == 1:
            return Result(True, body.get("data") or [])
        if body.get("status") == 0 and not body.get("data"):
            return Result(True, [])
        ok, err = self._status(body)
        return _fail(err)

    def directs(self, page=1):
        """返回 [{dkey, name, size, etime, link}]。

        data=false + status=0 表示还没有直链，归一成空列表。
        """
        body = self._direct("list_of_direct", page=page)
        if body is None:
            return _fail("网络或响应解析失败")
        if body.get("status") == 1:
            return Result(True, body.get("data") or [])
        if body.get("status") == 0 and body.get("data") is False:
            return Result(True, [])
        ok, err = self._status(body)
        return _fail(err)

    # ---- 写操作 ----

    def upload(self, name, data, model=0):
        """multipart 上传字节，成功返回 ukey。

        data 必须是完整 bytes（≤32 MB）。ctx.http 默认读超时 15s 对大文件
        偏短，这里放宽到 120s。
        """
        if not self.key:
            return _fail("未设置 API Key")
        if not data:
            return _fail("文件为空")
        try:
            r = self.http.post(
                UPLOAD_URL,
                data={"key": self.key, "model": str(model)},
                files={"file": (name or "file.bin", data)},
                timeout=(10, 120),
            )
            body = r.json()
        except Exception as e:
            return _fail(f"上传失败：{type(e).__name__}")
        if not isinstance(body, dict):
            return _fail("上传响应解析失败")
        ok, err = self._status(body)
        if not ok:
            return _fail(err)
        ukey = body.get("data")
        return Result(True, str(ukey)) if ukey else _fail("上传未返回 ukey")

    def upload_stream(self, opened, name, size, model=0):
        """chunked 流式上传大文件。opened 是已打开的 ctx.vfs.open_stream 句柄。

        手写 multipart boundary，用生成器喂 data=，requests 自动走
        Transfer-Encoding: chunked（实测 upload_cli 接受）。分块从句柄读，
        不把整个文件拼进内存。size 已知，但 chunked 不需要 Content-Length。
        """
        if not self.key:
            return _fail("未设置 API Key")
        boundary = "----PotentialTmpLinkBoundary"
        head = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="key"\r\n\r\n'
            f"{self.key}\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"{model}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")

        def chunks():
            yield head
            while True:
                block = opened.read(1024 * 1024)
                if not block:
                    break
                yield block
            yield tail

        try:
            r = self.http.post(
                UPLOAD_URL,
                data=chunks(),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                timeout=(10, 600),
            )
            body = r.json()
        except Exception as e:
            return _fail(f"流式上传失败：{type(e).__name__}")
        if not isinstance(body, dict):
            return _fail("上传响应解析失败")
        ok, err = self._status(body)
        if not ok:
            return _fail(err)
        ukey = body.get("data")
        return Result(True, str(ukey)) if ukey else _fail("上传未返回 ukey")

    def link_add(self, ukey, valid_time=None, download_limit=None, _ready_retries=3):
        """给文件加直链，成功返回 {dkey, name}。

        上传刚完成时服务端可能还报 1005「文件未就绪」（实测毫秒级延迟），
        只对这一个码重试，其他错误立即返回。
        """
        body = None
        for attempt in range(_ready_retries):
            body = self._direct(
                "link_add",
                ukey=ukey,
                valid_time=valid_time,
                download_limit=download_limit,
            )
            if body is None or body.get("status") != 1005:
                break
            if attempt < _ready_retries - 1:
                import time
                time.sleep(1)
        ok, err = self._status(body)
        if not ok:
            return _fail(err)
        rows = body.get("data") or []
        if not rows:
            return _fail("建链未返回 dkey")
        row = rows[0]
        return Result(True, {"dkey": row.get("dkey"), "name": row.get("name")})

    def link_del(self, dkey, delete_file=False):
        """删直链。delete_file=True 时连文件一起删。"""
        body = self._direct(
            "link_del", dkey=dkey, delete=1 if delete_file else 0
        )
        ok, err = self._status(body)
        if not ok:
            return _fail(err)
        return Result(True)


def domain_from_link(link):
    """从 list_of_direct 的 link 里提取直链域名，省一次手填。"""
    if not link:
        return ""
    # https://tmp.bytes.dpdns.org/files/<dkey>/<name> -> https://tmp.bytes.dpdns.org
    marker = "/files/"
    i = link.find(marker)
    return link[:i] if i > 0 else ""


# 官网分享页：上传返回的 ukey 就是这个 id。实测 https://tmp.link/f/<ukey>
# 会跳到 www.ttttt.link/file/<ukey>，是 TMP.link 的非直链分享链接，
# 不依赖自己的域名，也不需要 API Key。
SHARE_PAGE = "https://tmp.link/f/{ukey}"


def share_url(ukey):
    return SHARE_PAGE.format(ukey=ukey) if ukey else ""
