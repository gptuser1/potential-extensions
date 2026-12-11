"""TMP.link 扩展入口。

文件从 ctx.vfs（用户授权的挂载卷）读，走 open_stream 分块；内核 read()
已对齐标准语义，但这里仍用显式 read(n) 循环，大文件不整块吃进内存。
"""

import client
import store

# v1 单请求 multipart 的上限。requests 会把整个 body 拼进内存，
# 再大就该走 v2 的分片协议，不在本扩展 v1 范围内。
MAX_UPLOAD = 32 * 1024 * 1024


def _client(ctx):
    return client.Client(ctx.http, store.get_config(ctx)["key"])


def _read_vfs(ctx, path):
    """分块读一个 vfs 文件，返回 (bytes, 错误)。"""
    try:
        size = ctx.vfs.size(path)
    except Exception as e:
        return None, f"读文件失败：{type(e).__name__}"
    if size <= 0:
        return None, "文件为空或不存在"
    if size > MAX_UPLOAD:
        return None, f"文件 {size // 1024 // 1024} MB 超过 {MAX_UPLOAD // 1024 // 1024} MB 上限"
    buf = bytearray()
    try:
        with ctx.vfs.open_stream(path, "rb") as s:
            while True:
                chunk = s.read(1024 * 1024)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_UPLOAD:
                    return None, "文件在读取中变大，超过上限"
    except Exception as e:
        return None, f"读文件失败：{type(e).__name__}"
    return bytes(buf), None


def setup(ctx):
    store.setup(ctx)

    # ---- 配置 ----

    def config():
        return {"ok": True, "config": store.get_config(ctx)}

    def save_config(key=None, domain=None, model=None):
        try:
            cfg = store.set_config(ctx, key, domain, model)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        return {"ok": True, "config": cfg}

    def quota():
        r = _client(ctx).quota()
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "quota": r.data}

    # ---- 浏览用户授权卷（和 file-manager 同构，供前端选文件）----

    def browse(path="/"):
        try:
            rows = ctx.vfs.list(path) or []
        except Exception as e:
            return {"ok": False, "error": f"列目录失败：{type(e).__name__}"}
        return {"ok": True, "path": path, "items": rows}

    # ---- 上传与建链 ----

    def upload(path, model=None, link_it=True, valid_time=None, download_limit=None):
        data, err = _read_vfs(ctx, path)
        if err:
            return {"ok": False, "error": err}
        name = path.rsplit("/", 1)[-1] or "file.bin"
        cfg = store.get_config(ctx)
        use_model = int(model) if model is not None else cfg["model"]
        c = _client(ctx)

        r = c.upload(name, data, use_model)
        if not r.ok:
            return {"ok": False, "error": r.error}
        ukey = r.data
        store.add_record(ctx, name, len(data), ukey=ukey, model=use_model)

        # 默认顺手建直链：用户点了上传通常就要链接。
        if link_it:
            lr = c.link_add(ukey, valid_time=valid_time, download_limit=download_limit)
            if not lr.ok:
                return {"ok": True, "ukey": ukey, "link_error": lr.error}
            row = lr.data
            domain = cfg["domain"] or client.domain_from_link(
                (c.directs().data or [{}])[0].get("link", "")
            )
            link = f"{domain}/files/{row['dkey']}/{row['name']}" if domain else ""
            store.update_record(
                ctx, store.records(ctx, 1)[0]["id"], dkey=row["dkey"], link=link
            )
            return {"ok": True, "ukey": ukey, "dkey": row["dkey"], "link": link}
        return {"ok": True, "ukey": ukey}

    def directs(page=1):
        r = _client(ctx).directs(page=page)
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "items": r.data}

    def add_link(ukey, valid_time=None, download_limit=None):
        r = _client(ctx).link_add(ukey, valid_time, download_limit)
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True, "link": r.data}

    def del_link(dkey, delete_file=False):
        r = _client(ctx).link_del(dkey, delete_file=bool(delete_file))
        if not r.ok:
            return {"ok": False, "error": r.error}
        return {"ok": True}

    # ---- 本地历史 ----

    def history(limit=100):
        return {"ok": True, "items": store.records(ctx, limit)}

    def clear_history():
        store.clear_records(ctx)
        return {"ok": True}

    ctx.route.get("/config", config)
    ctx.route.post("/config", save_config)
    ctx.route.get("/quota", quota)
    ctx.route.post("/browse", browse)
    ctx.route.post("/upload", upload)
    ctx.route.get("/directs", directs)
    ctx.route.post("/add-link", add_link)
    ctx.route.post("/del-link", del_link)
    ctx.route.get("/history", history)
    ctx.route.post("/clear-history", clear_history)
