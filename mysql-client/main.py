"""MySQL 客户端：连接远端 MySQL，浏览表、分页取数、跑即时 SQL。

驱动是 vendor 进来的 PyMySQL（纯 Python，随扩展分发，见 pymysql/LICENSE）。
本扩展不开任何权限：直连 MySQL 走的是原始 socket，ctx.http 用不上。

内核把扩展目录合成成包占住 sys.modules[<id>]，入口以 <id>.main 导入，
所以这里用相对导入 .pymysql，重载时 loader 会把 <id>.* 一并清干净。

5 秒看门狗约束 → 每次请求都是「连接 → 单条 SQL → 关连接」，
connect_timeout / read_timeout 都压在 3 秒，结果行数封顶。
"""

import datetime
import decimal
import json

from .pymysql import connect
from .pymysql.err import MySQLError

MAX_ROWS = 200
PAGE_SIZE = 50
MAX_SQL = 64 * 1024
CONN_KW = {"connect_timeout": 3, "read_timeout": 3, "write_timeout": 3,
           "charset": "utf8mb4"}


class ConfigError(Exception):
    pass


def _error(status, message):
    return status, {"ok": False, "error": message}


def _jsonable(v):
    """把 PyMySQL 的原生值转成一定能被 json.dumps 序列化的形式。

    MySQL 的 DECIMAL → decimal.Decimal、DATE/DATETIME → datetime、BLOB → bytes，
    内核用 json.dumps 序列化响应，这些类型会直接抛 TypeError 变成 HTTP 500。
    统一在这里收敛，所有接口都经过 _query，一处修全部受益。
    """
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


def _query(ctx, sql, args=None, cap=MAX_ROWS):
    """连接 → 执行 → 关闭，返回 (columns, rows, affected)。"""
    cfg = _load(ctx)
    if not cfg["host"]:
        raise ConfigError("连接还没配置")
    conn = connect(
        host=cfg["host"], port=cfg["port"], user=cfg["user"],
        password=cfg["password"], database=cfg["db"] or None,
        **CONN_KW,
    )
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


def setup(ctx):
    def state():
        cfg = _load(ctx)
        return {
            "ok": True,
            "host": cfg["host"],
            "port": cfg["port"],
            "db": cfg["db"],
            "user": cfg["user"],
            "password_set": bool(cfg["password"]),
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
            columns, rows, _ = _query(ctx, "SELECT VERSION()")
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {"ok": True, "version": rows[0][0], "message": "连接正常"}

    def tables():
        try:
            _, rows, _ = _query(
                ctx,
                "SELECT table_name, table_rows, "
                "ROUND((data_length + index_length) / 1024) AS kb "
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
        if not table or len(table) > 64 or "`" in table or ";" in table:
            return _error(400, "表名不合法")
        try:
            _, cols, _ = _query(
                ctx,
                "SELECT column_name, column_type, is_nullable, "
                "column_default, column_key, extra "
                "FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s "
                "ORDER BY ordinal_position",
                (table,),
            )
            _, create, _ = _query(ctx, "SHOW CREATE TABLE `%s`" % table)
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {
            "ok": True,
            "table": table,
            "columns": [
                {"name": r[0], "type": r[1], "nullable": r[2],
                 "default": r[3], "key": r[4], "extra": r[5]}
                for r in cols
            ],
            "create": (create[0][1] if create else ""),
        }

    def rows(table, page=1):
        if not table or len(table) > 64 or "`" in table or ";" in table:
            return _error(400, "表名不合法")
        try:
            page = max(1, int(str(page).strip()))
        except (TypeError, ValueError):
            page = 1
        try:
            cfg = _load(ctx)
            if not cfg["host"]:
                raise ConfigError("连接还没配置")
            conn = connect(
                host=cfg["host"], port=cfg["port"], user=cfg["user"],
                password=cfg["password"], database=cfg["db"] or None,
                **CONN_KW,
            )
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
        except ConfigError as exc:
            return _error(400, str(exc))
        except MySQLError as exc:
            return _error(502, _db_error(exc))
        return {
            "ok": True,
            "table": table,
            "page": page,
            "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "total": total,
            "columns": columns,
            "rows": data,
        }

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
                "ok": True,
                "kind": "rows",
                "columns": columns,
                "rows": data,
                "truncated": len(data) >= MAX_ROWS,
            }
        return {
            "ok": True,
            "kind": "affected",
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
    ctx.route.get("/tables", tables)
    ctx.route.get("/schema/{table}", schema)
    ctx.route.get("/rows/{table}", rows)
    ctx.route.post("/run", run)
    ctx.route.get("/card", card)
