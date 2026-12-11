"""配置与历史。配置进 kv，上传/建链记录进 db。

API Key 只存 kv，绝不写进 web/ 里的任何静态文件——扩展页面同源可互访，
前端放密钥等于公开。
"""

import time

TABLE = """CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    ukey TEXT,
    dkey TEXT,
    link TEXT,
    model INTEGER NOT NULL,
    created INTEGER NOT NULL
)"""


def setup(ctx):
    ctx.db.execute(TABLE)


def get_config(ctx):
    return {
        "key": ctx.kv.get("key", ""),
        "domain": ctx.kv.get("domain", ""),
        "model": int(ctx.kv.get("model", 0)),
    }


def set_config(ctx, key=None, domain=None, model=None):
    if key is not None:
        # 用户粘贴 Key 时带上首尾空白是常事，存之前去掉。
        ctx.kv.set("key", str(key).strip())
    if domain is not None:
        domain = str(domain).strip().rstrip("/")
        ctx.kv.set("domain", domain)
    if model is not None:
        model = int(model)
        if model not in (99, 0, 1, 2):
            raise ValueError("model 只能是 99/0/1/2")
        ctx.kv.set("model", model)
    return get_config(ctx)


def add_record(ctx, name, size, ukey="", dkey="", link="", model=0):
    ctx.db.execute(
        "INSERT INTO records (name,size,ukey,dkey,link,model,created) "
        "VALUES (?,?,?,?,?,?,?)",
        (name, int(size), ukey, dkey, link, int(model), int(time.time())),
    )


def update_record(ctx, rec_id, **fields):
    """更新一条记录的 dkey/link。只接受白名单字段。"""
    allowed = ("dkey", "link", "ukey")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            sets.append(f"{k}=?")
            vals.append(fields[k])
    if not sets:
        return
    vals.append(rec_id)
    ctx.db.execute(
        f"UPDATE records SET {','.join(sets)} WHERE id=?", tuple(vals)
    )


def remove_record(ctx, rec_id):
    ctx.db.execute("DELETE FROM records WHERE id=?", (rec_id,))


def records(ctx, limit=100):
    return ctx.db.query(
        "SELECT * FROM records ORDER BY id DESC LIMIT ?", (int(limit),)
    )


def clear_records(ctx):
    ctx.db.execute("DELETE FROM records")
