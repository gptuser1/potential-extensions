"""文件管理器 —— 浏览并管理 ctx.vfs 虚拟文件系统。

一棵以 / 为根的树：/ 下是各挂载卷（呈现为目录），卷内是真实文件。
本扩展只做"文件系统操作"，路径语义（/ 开头、越界、..、控制字符）全部
交给 ctx.vfs 裁定，不自己拆首段、不做默认卷、不重复实现路径防线。

能力：
  * 列目录 / 进子目录 / 返回上一级
  * 读文本、写文本（新建文件或保存编辑）
  * 新建目录、重命名、删除（文件和目录）
  * 导入（前端读成文本后写入 vfs）

约束：
  * 单次扩展调用 5 秒看门狗；文本读写用 utf-8，二进制文件不强行当文本展示。
  * 需要 storage 权限；不声明多余权限，不 import 别的扩展。
"""

_VERSION = "1.3.0"


def _ok(**kw):
    return dict(ok=True, **kw)


def _fail(e):
    return {"ok": False, "error": type(e).__name__ + ": " + str(e)}


def _norm(path):
    """空路径归一到根；其余原样交给 ctx.vfs。"""
    if not isinstance(path, str):
        return "/"
    return path.strip() or "/"


def _parent(path):
    """给前端算「返回上一级」；根与卷项本身返回 None。"""
    trimmed = (path or "").rstrip("/")
    if not trimmed:
        return None
    p = trimmed.rsplit("/", 1)[0] or "/"
    return None if p == trimmed else p


def setup(ctx):
    vfs = ctx.vfs

    def state():
        return _ok(version=_VERSION, kernel=ctx.kernel, id=ctx.id)

    def browse(path="/"):
        """列一层目录。返回当前路径、父路径、条目 [{name,dir,size}]。"""
        path = _norm(path)
        try:
            if not vfs.is_dir(path):
                # 传进文件就退回其父目录，保证浏览器停在目录上
                path = path.rstrip("/").rsplit("/", 1)[0] or "/"
            entries = []
            for it in vfs.list(path) or []:
                name = str(it.get("name") or "")
                if not name:
                    continue
                entries.append({
                    "name": name,
                    "dir": bool(it.get("dir")),
                    "size": int(it.get("size") or 0),
                })
            return _ok(path=path, parent=_parent(path), entries=entries)
        except Exception as e:
            return _fail(e)

    def read(path):
        """以 utf-8 读文本文件。二进制由前端按失败提示处理。"""
        path = _norm(path)
        try:
            if not vfs.is_file(path):
                return {"ok": False, "error": "不是文件：" + path}
            text = vfs.read_text(path, "utf-8")
            return _ok(path=path, text=text, size=vfs.size(path))
        except UnicodeDecodeError:
            return {"ok": False, "error": "这是二进制文件，不能用文本方式打开"}
        except Exception as e:
            return _fail(e)

    def write(path, text=""):
        """新建或覆盖写文本文件；父目录不存在由后端按需创建。"""
        path = _norm(path)
        try:
            if not isinstance(text, str):
                return {"ok": False, "error": "文本内容必须是字符串"}
            parent = _parent(path)
            if parent and not vfs.exists(parent):
                vfs.mkdir(parent)
            vfs.write_text(path, text, "utf-8")
            return _ok(path=path, size=vfs.size(path))
        except Exception as e:
            return _fail(e)

    def mkdir(path):
        path = _norm(path)
        try:
            if vfs.exists(path):
                return {"ok": False, "error": "已存在：" + path}
            vfs.mkdir(path)
            return _ok(path=path)
        except Exception as e:
            return _fail(e)

    def rename(src, dst):
        """重命名/移动，走内核原生 vfs.rename（同卷移动原子且保元数据）。

        老内核没有 vfs.rename 时降级成读+写+删，保证扩展在旧 APK 上仍可用。
        UI 层策略：目标已存在一律拒绝（内核 rename 本身是覆盖语义）。
        """
        src, dst = _norm(src), _norm(dst)
        try:
            if src == dst:
                return {"ok": False, "error": "源和目标相同"}
            if not vfs.exists(src):
                return {"ok": False, "error": "源不存在：" + src}
            if vfs.exists(dst):
                return {"ok": False, "error": "目标已存在：" + dst}
            if hasattr(vfs, "rename"):
                vfs.rename(src, dst)
            else:
                _rename_legacy(src, dst)
            return _ok(src=src, dst=dst)
        except Exception as e:
            return _fail(e)

    def _rename_legacy(src, dst):
        """旧内核兜底：读+写+删。失败时清理半成品目标。"""
        try:
            if vfs.is_file(src):
                data = vfs.read_bytes(src)
                parent = _parent(dst)
                if parent and not vfs.exists(parent):
                    vfs.mkdir(parent)
                vfs.write_bytes(dst, data)
            else:
                _copy_dir(src, dst)
            vfs.remove(src)
        except Exception:
            try:
                if vfs.exists(dst):
                    vfs.remove(dst)
            except Exception:
                pass
            raise

    def _copy_dir(src, dst):
        """递归复制目录树（仅旧内核兜底用）。"""
        dst = dst.rstrip("/")

        def rec(s, d):
            if not vfs.exists(d):
                vfs.mkdir(d)
            for it in vfs.list(s) or []:
                name = str(it.get("name") or "")
                if not name:
                    continue
                sf = s.rstrip("/") + "/" + name
                df = d + "/" + name
                if it.get("dir"):
                    rec(sf, df)
                else:
                    data = vfs.read_bytes(sf)
                    vfs.write_bytes(df, data)

        rec(src.rstrip("/"), dst)

    def remove(path):
        path = _norm(path)
        try:
            if not vfs.exists(path):
                return {"ok": False, "error": "不存在：" + path}
            vfs.remove(path)
            return _ok(path=path)
        except Exception as e:
            return _fail(e)

    ctx.route.get("/state", state)
    ctx.route.post("/browse", browse)
    ctx.route.post("/read", read)
    ctx.route.post("/write", write)
    ctx.route.post("/mkdir", mkdir)
    ctx.route.post("/rename", rename)
    ctx.route.post("/remove", remove)
    ctx.log.info("文件管理器就绪：vfs 浏览/读写/建目录/重命名/删除，version " + _VERSION)
