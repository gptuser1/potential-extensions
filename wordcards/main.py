"""单词卡：从 CSV 导入词库，按单元和顺序过词。

数据放在扩展私有目录的 lists/<词库名>.csv，文件就是唯一事实来源。
没有账号、评分和调度，只负责导入、分单元和学习页取词。
"""

import base64
import csv
import io
import os
import time
import uuid

LISTS_DIR = "lists"
MAX_UPLOAD = 2 * 1024 * 1024
MAX_ROWS = 20000
MAX_NAME = 60
FORBIDDEN = set('/\\:*?"<>|')


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


def encode_key(name):
    """查询串里只放 ASCII，避免中文在请求行里被错误解码。"""
    raw = base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def decode_key(value, check_name=True):
    if not value:
        raise BadRequest("词库标识不合法")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        name = raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise BadRequest("词库标识不合法")
    if check_name and not valid_name(name):
        raise BadRequest("词库名不合法")
    return name


def valid_name(name):
    """词库名同时是文件名，必须能安全落在 lists/ 下。"""
    if not name or len(name) > MAX_NAME:
        return False
    if name != name.strip() or name.startswith("."):
        return False
    if any(ord(ch) < 32 for ch in name):
        return False
    return not any(ch in FORBIDDEN for ch in name)


def _decode(data):
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        raise BadRequest("文件既不是 UTF-8 也无法按 GBK 解码")


def _field(row, index):
    if index < 0 or index >= len(row):
        return ""
    return row[index].strip()


def parse_csv(data):
    """返回 (words, report)，规则与 Go 版保持一致。"""
    if not data:
        raise BadRequest("文件是空的")
    if len(data) > MAX_UPLOAD:
        raise BadRequest("CSV 超过 2 MB，请拆分后再导入")

    text = _decode(data)
    lines = text.splitlines()
    if not lines:
        raise BadRequest("文件是空的")

    first = lines[0]
    delimiter = "\t" if "," not in first and "\t" in first else ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter, skipinitialspace=True)
    try:
        header = next(reader)
    except StopIteration:
        raise BadRequest("文件是空的")
    except csv.Error as exc:
        raise BadRequest("读取表头失败：%s" % exc)

    front_col = back_col = -1
    for i, cell in enumerate(header):
        label = cell.strip().lower()
        if label == "front":
            front_col = i
        elif label == "back":
            back_col = i
    if front_col < 0 or back_col < 0:
        raise BadRequest("第一行需要是表头 Front,Back（逗号或制表符分隔）")

    words = []
    report = {"total": 0, "empty": 0, "delimiter": delimiter}
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            raise BadRequest("第 %d 行解析失败：%s" % (report["total"] + 2, exc))

        report["total"] += 1
        if report["total"] > MAX_ROWS:
            raise BadRequest("单次最多导入 %d 行，请拆分后再导入" % MAX_ROWS)

        front = _field(row, front_col)
        back = _field(row, back_col)
        if not front and not back:
            report["empty"] += 1
            continue
        words.append({"front": front, "back": back})

    if not words:
        raise BadRequest("没有解析到有效单词")
    return words, report


def build_csv(words):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["Front", "Back"])
    for word in words:
        writer.writerow([word["front"], word["back"]])
    return buf.getvalue().encode("utf-8")


def _atoi(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class Store:

    def __init__(self, ctx):
        self.fs = ctx.fs
        self.log = getattr(ctx, "log", None)
        self.fs.mkdir(LISTS_DIR)
        self._counts = {}

    def _path(self, name):
        return "%s/%s.csv" % (LISTS_DIR, name)

    def _entries(self):
        return [
            e
            for e in self.fs.list(LISTS_DIR)
            if not e["dir"]
            and not e["name"].startswith(".")
            and e["name"].lower().endswith(".csv")
        ]

    def _entry(self, name):
        target = name + ".csv"
        for entry in self._entries():
            if entry["name"] == target:
                return entry
        return None

    def _count(self, name, entry):
        cached = self._counts.get(name)
        if cached and cached[0] == entry["mtime"]:
            return cached[1]
        try:
            words, _ = parse_csv(self.fs.read_bytes(self._path(name)))
            count = len(words)
        except (BadRequest, OSError) as exc:
            if self.log:
                self.log.warning("读取词库 %s 失败：%s", name, exc)
            count = 0
        self._counts[name] = (entry["mtime"], count)
        return count

    def lists(self):
        out = []
        for entry in self._entries():
            name = entry["name"][:-4]
            if not valid_name(name):
                continue
            out.append(
                {
                    "name": name,
                    "key": encode_key(name),
                    "count": self._count(name, entry),
                    "mtime": entry["mtime"],
                }
            )
        out.sort(key=lambda item: (-item["mtime"], item["name"]))
        return {"lists": out, "total": sum(item["count"] for item in out)}

    def get(self, name):
        if not valid_name(name):
            raise BadRequest("词库名不合法")
        entry = self._entry(name)
        if entry is None:
            raise NotFound("词库不存在")
        count = self._count(name, entry)
        return {
            "name": name,
            "key": encode_key(name),
            "count": count,
            "mtime": entry["mtime"],
        }

    def words(self, name):
        if not valid_name(name):
            raise BadRequest("词库名不合法")
        if not self.fs.is_file(self._path(name)):
            raise NotFound("词库不存在")
        try:
            words, _ = parse_csv(self.fs.read_bytes(self._path(name)))
        except BadRequest as exc:
            raise BadRequest("词库文件格式不正确：%s" % exc)
        return words

    def merge(self, name, words):
        if self.fs.is_file(self._path(name)):
            existing = self.words(name)
        else:
            existing = []

        seen = {(w["front"], w["back"]) for w in existing}
        merged = list(existing)
        added = duplicate = 0
        for word in words:
            key = (word["front"], word["back"])
            if key in seen:
                duplicate += 1
                continue
            seen.add(key)
            merged.append(word)
            added += 1

        if added:
            tmp = "%s/.tmp-%s.csv" % (LISTS_DIR, uuid.uuid4().hex)
            self.fs.write_bytes(tmp, build_csv(merged))
            try:
                self.fs.rename(tmp, self._path(name))
            except Exception:
                self.fs.remove(tmp)
                raise
            self._counts.pop(name, None)
        return added, duplicate, len(merged)

    def delete(self, name):
        if not valid_name(name):
            raise BadRequest("词库名不合法")
        if not self.fs.remove(self._path(name)):
            raise NotFound("词库不存在")
        self._counts.pop(name, None)


def _error(status, message):
    return status, {"ok": False, "error": message}


class Api:

    def __init__(self, ctx):
        self.ctx = ctx
        self.store = Store(ctx)

    def lists(self):
        return self.store.lists()

    def detail(self, key):
        try:
            name = decode_key(key)
            return self.store.get(name)
        except NotFound as exc:
            return _error(404, str(exc))
        except BadRequest as exc:
            return _error(400, str(exc))

    def delete(self, key):
        try:
            name = decode_key(key)
            self.store.delete(name)
        except NotFound as exc:
            return _error(404, str(exc))
        except BadRequest as exc:
            return _error(400, str(exc))
        return {"ok": True, "name": name, "key": key}

    def import_csv(self, request):
        query = request.query
        raw = request.raw or b""
        if len(raw) > MAX_UPLOAD:
            return _error(413, "CSV 超过 2 MB，请拆分后再导入")
        if not raw:
            return _error(400, "请选择一个 CSV 文件")

        try:
            name = decode_key((query.get("name") or "").strip()) if query.get("name") else ""
            filename = (
                decode_key((query.get("filename") or "").strip(), check_name=False)
                if query.get("filename")
                else ""
            )
        except BadRequest as exc:
            return _error(400, str(exc))

        if not name and filename:
            base = filename.replace("\\", "/").rsplit("/", 1)[-1]
            name = os.path.splitext(base)[0].strip()
        if not name:
            return _error(400, "请填写词库名")
        if not valid_name(name):
            return _error(400, "词库名不能为空，也不能包含 / \\ : * ? \" < > |")

        try:
            words, report = parse_csv(raw)
        except BadRequest as exc:
            return _error(400, str(exc))

        existed = self.store.fs.is_file(self.store._path(name))
        try:
            added, duplicate, total = self.store.merge(name, words)
        except (BadRequest, OSError) as exc:
            return _error(400, str(exc))

        if added == 0 and existed:
            message = "没有新词，%d 个都已在词库中" % duplicate
        elif existed:
            message = "追加 %d 个词" % added
            if duplicate:
                message += "，跳过重复 %d 个" % duplicate
        else:
            message = "导入 %d 个词" % added
        if report["empty"]:
            message += "，忽略空行 %d 行" % report["empty"]

        return {
            "ok": True,
            "name": name,
            "key": encode_key(name),
            "added": added,
            "duplicate": duplicate,
            "empty": report["empty"],
            "total": total,
            "message": message,
        }

    def words(self, request):
        query = request.query
        try:
            name = decode_key((query.get("key") or "").strip())
            self.store.get(name)
            all_words = self.store.words(name)
        except NotFound as exc:
            return _error(404, str(exc))
        except BadRequest as exc:
            return _error(400, str(exc))

        count = len(all_words)
        start = _atoi(query.get("from"), 1)
        end = _atoi(query.get("to"), count)
        if start < 1:
            start = 1
        if count and start > count:
            start = count
        if end > count:
            end = count
        if end < start:
            end = start

        out = []
        if count and start >= 1 and end >= start:
            for index in range(start - 1, min(end, count)):
                word = all_words[index]
                out.append(
                    {
                        "position": index + 1,
                        "front": word["front"],
                        "back": word["back"],
                    }
                )

        return {
            "list": {"name": name, "key": encode_key(name), "count": count},
            "from": start,
            "to": end,
            "words": out,
        }

    def card(self):
        data = self.store.lists()
        if not data["lists"]:
            return {"value": 0, "hint": "还没有词库"}
        return {
            "value": data["total"],
            "hint": "%d 个词库" % len(data["lists"]),
        }


def setup(ctx):
    api = Api(ctx)
    ctx.route.get("/lists", api.lists)
    ctx.route.get("/lists/{key}", api.detail)
    ctx.route.delete("/lists/{key}", api.delete)
    ctx.route.post("/import", api.import_csv)
    ctx.route.get("/words", api.words)
    ctx.route.get("/card", api.card)
