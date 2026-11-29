"""MySQL 客户端：连远端 MySQL，像轻量 Adminer 那样浏览表、增删改行、跑 SQL。

驱动是 vendor 进来的 PyMySQL（纯 Python，随扩展分发，见 pymysql/LICENSE）。
本扩展不开任何权限：直连 MySQL 走原始 socket，ctx.http 用不上。

内核把扩展目录合成成包占住 sys.modules[<id>]，入口以 <id>.main 导入，
所以这里用相对导入 .pymysql，重载时 loader 会把 <id>.* 一并清干净。

5 秒看门狗约束 → 每次请求都是「连接 → 单条 SQL → 关连接」，
connect_timeout / read_timeout 都压在 3 秒，结果行数封顶。
所有返回前端的值都经 _jsonable 收敛，避免 Decimal/date/bytes 让内核
json.dumps 抛 TypeError 变成 HTTP 500。
"""

import datetime
import decimal
import re

from .pymysql import connect
from .pymysql.err import MySQLError

MAX_ROWS = 200
PAGE_SIZE = 50
MAX_SQL = 64 * 1024
CONN_KW = {"connect_timeout": 3, "read_timeout": 3, "write_timeout": 3,
           "charset": "utf8mb4"}
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(Exception):
    pass


class InputError(Exception):
    pass


def _error(status, message):
    return status, {"ok": False, "error": message}


def _jsonable(v):
    """把 PyMySQL 的原生值转成一定能被 json.dumps 序列化的形式。"""
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, datetime.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", "replace")
    return v


def _load(ctx):
    return {
        "host": ctx.kv.get("my.host", ""),
        "port": ctx.kv.get("my.port", 3306),
        "db": ctx.kv.get("my.db", ""),
        "user": ctx.kv.get("my.user", ""),
        "password": ctx.kv.get("my.password", ""),
    }


def _conn(ctx):
    cfg = _load(ctx)
    if not cfg["host"]:
        raise ConfigError("连接还没配置")
    return connect(
        host=cfg["host"], port=cfg["port"], user=cfg["user"],
        password=cfg["password"], database=cfg["db"] or None, **CONN_KW,
    )


def _query(ctx, sql, args=None, cap=MAX_ROWS):
    """连接 → 执行 → 关闭，返回 (columns, rows, affected)。"""
    conn = _conn(ctx)
    try:
        cur = conn.cursor()
        cur.execute(sql, args or ())
        if cur.description:
            columns = [d[0] for d in cur.description]
            rows = [[_jsonable(x) for x in r] for r in cur.fetchmany(cap)]
            return columns, rows, None
        conn.commit()
        return None, None, cur.rowcount
    finally:
        conn.close()


def _db_error(exc):
    """把 pymysql 异常转成一句能看的话。"""
    code = getattr(exc, "args", [None])[0]
    text = str(exc)
    if code == 1045 or "Access denied" in text:
        return "认证失败：用户名或密码不对"
    if code in (2003, 2002) or "Can't connect" in text:
        return "连不上服务器：地址或端口不对，或网络不通"
    if code == 1049 or "Unknown database" in text:
        return "数据库不存在"
    return "%s: %s" % (type(exc).__name__, text)


def _check_table(table):
    if not table or len(table) > 64 or not IDENT_RE.match(table):
        raise InputError("表名不合法")
    return table


def _check_col(col):
    if not col or len(col) > 64 or not IDENT_RE.match(col):
        raise InputError("列名不合法")
    return col


def _table_meta(ctx, table):
    """列信息，主键排在前面；返回 (columns, primary_key_list)。"""
    _, cols, _ = _query(
        ctx,
        "SELECT column_name, column_type, is_nullable, column_default, "
        "column_key, extra FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = %s "
        "ORDER BY (column_key = 'PRI') DESC, ordinal_position",
        (table,),
    )
    out = [{
        "name": r[0], "type": r[1], "nullable": r[2], "default": r[3],
        "key": r[4], "extra": r[5],
    } for r in cols]
    pk = [c["name"] for c in out if c["key"] == "PRI"]
    return out, pk


def setup(ctx):
    def state():
        cfg = _load(ctx)
        return {
            "ok": True,
            "host": cfg["host"], "port": cfg["port"], "db": cfg["db"],
            "user": cfg["user"], "password_set": bool(cfg["password"]),
        }

    def config(host, user, port=3306, db="", password=""):
        """password 留空且已设置时维持旧值；其余字段直接覆盖。"""
        cfg = _load(ctx)
        host = (host or "").strip()
        user = (user or "").strip()
        db = (db or "").strip()
        password = (password or "").strip()
        try:
            port = int(str(port).strip())
        except (TypeError, ValueError):
            return _error(400, "端口必须是数字")
        if not 1 <= port <= 65535:
            return _error(400, "端口要在 1-65535")
        if not host or not user:
            return _error(400, "地址和用户名不能为空")
        if len(host) > 253 or "/" in host or "@" in host:
            return _error(400, "地址不合法")
        if not cfg["password"] and not password:
            return _error(400, "密码还没设置，首次必须填写")

        ctx.kv.set("my.host", host)
        ctx.kv.set("my.port", port)
        ctx.kv.set("my.db", db)
        ctx.kv.set("my.user", user)
        if password:
            ctx.kv.set("my.password", password)
        return {"ok": True, "message": "配置已保存"}

    def ping():
        try:
            _, rows, _ = _query(ctx, "SELECT VERSION()")
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "version": rows[0][0], "message": "连接正常"}

    def databases():
        try:
            _, rows, _ = _query(ctx, "SHOW DATABASES")
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "databases": [r[0] for r in rows]}

    def tables():
        try:
            _, rows, _ = _query(
                ctx,
                "SELECT table_name, table_rows, "
                "CAST(ROUND((data_length + index_length) / 1024) AS SIGNED) AS kb "
                "FROM information_schema.tables "
                "WHERE table_schema = DATABASE() ORDER BY table_name",
            )
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {
            "ok": True,
            "tables": [
                {"name": r[0], "rows": r[1] if r[1] is not None else 0,
                 "kb": r[2] if r[2] is not None else 0}
                for r in rows
            ],
        }

    def schema(table):
        try:
            _check_table(table)
        except InputError as exc:
            return _error(400, str(exc))
        try:
            cols, pk = _table_meta(ctx, table)
            _, create, _ = _query(ctx, "SHOW CREATE TABLE `%s`" % table)
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {
            "ok": True, "table": table, "columns": cols, "primaryKey": pk,
            "create": (create[0][1] if create else ""),
        }

    def rows(table, page=1):
        try:
            _check_table(table)
        except InputError as exc:
            return _error(400, str(exc))
        try:
            page = max(1, int(str(page).strip()))
        except (TypeError, ValueError):
            page = 1
        try:
            cfg = _load(ctx)
            if not cfg["host"]:
                raise ConfigError("连接还没配置")
            conn = _conn(ctx)
            try:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM `%s`" % table)
                total = cur.fetchone()[0]
                cur.execute(
                    "SELECT * FROM `%s` LIMIT %s OFFSET %s"
                    % (table, PAGE_SIZE, (page - 1) * PAGE_SIZE)
                )
                columns = [d[0] for d in cur.description]
                data = [[_jsonable(x) for x in r] for r in cur.fetchmany(PAGE_SIZE)]
            finally:
                conn.close()
            _, pk = _table_meta(ctx, table)
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {
            "ok": True, "table": table, "page": page,
            "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "total": total, "columns": columns, "rows": data, "primaryKey": pk,
        }

    def insert_row(table, values=None):
        """values: {col: value}；自增主键可省略。"""
        try:
            _check_table(table)
            vals = values or {}
            if not isinstance(vals, dict) or not vals:
                raise InputError("没有要写入的字段")
            cols = [_check_col(c) for c in vals]
            sql = "INSERT INTO `%s` (%s) VALUES (%s)" % (
                table, ",".join("`%s`" % c for c in cols),
                ",".join("%s" for _ in cols),
            )
            _, _, affected = _query(ctx, sql, tuple(vals[c] for c in cols))
        except (InputError, ConfigError) as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "affected": affected, "message": "已插入 1 行"}

    def update_row(table, pk=None, values=None):
        """用主键 WHERE 改其余字段；主键为空时拒绝全表更新。"""
        try:
            _check_table(table)
            where_vals = pk or {}
            vals = values or {}
            if not isinstance(where_vals, dict) or not where_vals:
                raise InputError("缺少主键，拒绝全表更新")
            if not isinstance(vals, dict) or not vals:
                raise InputError("没有要修改的字段")
            wcols = [_check_col(c) for c in where_vals]
            scols = [_check_col(c) for c in vals]
            sql = "UPDATE `%s` SET %s WHERE %s" % (
                table,
                ",".join("`%s` = %%s" % c for c in scols),
                " AND ".join("`%s` = %%s" % c for c in wcols),
            )
            args = tuple(vals[c] for c in scols) + tuple(where_vals[c] for c in wcols)
            _, _, affected = _query(ctx, sql, args)
        except (InputError, ConfigError) as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "affected": affected, "message": "已更新 %s 行" % affected}

    def delete_row(table, pk=None):
        try:
            _check_table(table)
            where_vals = pk or {}
            if not isinstance(where_vals, dict) or not where_vals:
                raise InputError("缺少主键，拒绝全表删除")
            wcols = [_check_col(c) for c in where_vals]
            sql = "DELETE FROM `%s` WHERE %s" % (
                table, " AND ".join("`%s` = %%s" % c for c in wcols),
            )
            _, _, affected = _query(ctx, sql, tuple(where_vals[c] for c in wcols))
        except (InputError, ConfigError) as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "affected": affected, "message": "已删除 %s 行" % affected}

    def run(sql):
        sql = (sql or "").strip()
        if not sql:
            return _error(400, "SQL 不能为空")
        if len(sql) > MAX_SQL:
            return _error(400, "SQL 太长（上限 64 KB）")
        if ";" in sql[:-1]:
            return _error(400, "一次只跑一条语句")
        try:
            columns, data, affected = _query(ctx, sql)
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))

        if columns is not None:
            return {
                "ok": True, "kind": "rows", "columns": columns, "rows": data,
                "truncated": len(data) >= MAX_ROWS,
            }
        return {
            "ok": True, "kind": "affected",
            "affected": affected if affected is not None else 0,
        }

    def card():
        cfg = _load(ctx)
        if not cfg["host"]:
            return {"value": "未配置", "hint": "先填连接信息"}
        return {"value": cfg["db"] or cfg["host"], "hint": "MySQL 客户端"}

    ctx.route.get("/state", state)
    ctx.route.post("/config", config)
    ctx.route.get("/ping", ping)
    ctx.route.get("/databases", databases)
    ctx.route.get("/tables", tables)
    ctx.route.get("/schema/{table}", schema)
    ctx.route.get("/rows/{table}", rows)
    ctx.route.post("/insert", insert_row)
    ctx.route.post("/update", update_row)
    ctx.route.post("/delete", delete_row)
    ctx.route.post("/run", run)
    ctx.route.get("/card", card)
