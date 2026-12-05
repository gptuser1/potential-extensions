"""GitHub 工具集：基于 GitHub API 的工具合集（Release 下载 + Actions 工作流）。

配置存扩展私有 kv：
  gh.token      PAT，敏感，接口只回 token_set 不回值
  gh.repo       owner/name
  gh.workflow   工作流文件名（如 build.yml）
  gh.ref        分支/tag，默认 main
  gh.presets    多套触发预设

所有 GitHub 调用都只发一个请求；单次 handler 控制在 5 秒看门狗以内。
"""

import base64
import json
import re
import time
import uuid
from urllib.parse import quote

API = "https://api.github.com"
UA = "potential-github-hub"
DEFAULT_MIRROR = "https://gh-proxy.com/"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
WF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
MAX_INPUTS = 16
MAX_PRESETS = 20
GH_TIMEOUT = 4
MAX_FILE_CHARS = 256 * 1024   # 文本渲染上限（字符）
MAX_FILE_BYTES = 2 * 1024 * 1024  # 读入文件的硬上限，超过只给下载链接
HEX_PREVIEW_BYTES = 512


def _safe_path(path):
    """文件路径安全校验：允许中文/Unicode 段，拒绝空段、点段、反斜杠、控制字符。"""
    if not path or "\\" in path or "\x00" in path:
        return False
    parts = path.split("/")
    return all(seg and seg not in (".", "..") for seg in parts)


def _headers(token, extra=None):
    h = {
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": "Bearer %s" % token,
    }
    if extra:
        h.update(extra)
    return h


def _gh(ctx, method, url, token, payload=None, timeout=GH_TIMEOUT):
    try:
        if payload is None:
            r = ctx.http.request(method, url, headers=_headers(token), timeout=timeout)
        else:
            r = ctx.http.request(
                method,
                url,
                headers=_headers(token, {"Content-Type": "application/json"}),
                data=json.dumps(payload).encode("utf-8"),
                timeout=timeout,
            )
    except TimeoutError:
        return None, "GitHub API 请求超时"
    except (ConnectionError, OSError) as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)

    if r.status == 204:
        return None, None
    body = None
    try:
        body = r.json()
    except (ValueError, OSError):
        pass
    if r.status >= 400:
        msg = ""
        if isinstance(body, dict):
            msg = body.get("message") or ""
        if not msg:
            msg = "GitHub API %d" % r.status
        if r.status == 403 and "rate limit" in msg.lower():
            msg += "（GitHub API 限流，稍后再试）"
        return body, msg
    return body, None


def _gh_text(ctx, url, token, timeout=GH_TIMEOUT):
    """日志接口会 302 到预签名地址；优先让 requests 跟随，失败再手动跟一次。"""
    try:
        r = ctx.http.request("GET", url, headers=_headers(token), timeout=timeout)
    except TimeoutError:
        return None, "日志请求超时"
    except (ConnectionError, OSError) as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)

    if r.status in (301, 302, 303, 307, 308):
        loc = r.headers.get("Location") or r.headers.get("location")
        if not loc:
            return None, "GitHub 没有返回日志下载地址"
        try:
            r = ctx.http.get(loc, timeout=timeout)
        except TimeoutError:
            return None, "日志下载超时"
        except (ConnectionError, OSError) as exc:
            return None, "%s: %s" % (type(exc).__name__, exc)

    if not r.ok:
        msg = "GitHub API %d" % r.status
        try:
            body = r.json()
            if isinstance(body, dict) and body.get("message"):
                msg = body["message"]
        except (ValueError, OSError):
            pass
        return None, msg
    return r.text, None


def _load(ctx):
    return {
        "token": ctx.kv.get("gh.token", ""),
        "repo": ctx.kv.get("gh.repo", ""),
        "workflow": ctx.kv.get("gh.workflow", ""),
        "ref": ctx.kv.get("gh.ref", "main"),
    }


def _presets(ctx):
    raw = ctx.kv.get("gh.presets", [])
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if not item.get("id") or not item.get("repo") or not item.get("workflow"):
            continue
        out.append(
            {
                "id": str(item["id"]),
                "name": str(item.get("name") or item["workflow"]),
                "repo": str(item["repo"]),
                "workflow": str(item["workflow"]),
                "ref": str(item.get("ref") or "main"),
                "inputs": item.get("inputs") if isinstance(item.get("inputs"), dict) else {},
            }
        )
    return out[-MAX_PRESETS:]


def _save_presets(ctx, items):
    ctx.kv.set("gh.presets", items[-MAX_PRESETS:])


def _error(status, message):
    return status, {"ok": False, "error": message}


def _token_or_error(ctx):
    token = _load(ctx)["token"]
    if not token:
        return None, _error(400, "Token 还没设置，请先在 Token 设置里保存 PAT")
    return token, None


def _repo_or_error(repo, cfg):
    value = (repo or cfg["repo"] or "").strip()
    if not value:
        return None, _error(400, "仓库还没设置")
    if not REPO_RE.match(value):
        return None, _error(400, "仓库要写成 owner/name")
    return value, None


def _clean_inputs(value):
    if value is None:
        return {}, None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return {}, None
        try:
            value = json.loads(value)
        except ValueError:
            return None, "inputs 不是合法 JSON"
    if not isinstance(value, dict):
        return None, "inputs 必须是 JSON 对象"
    if len(value) > MAX_INPUTS:
        return None, "inputs 最多 %d 个" % MAX_INPUTS
    out = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            return None, "inputs 的键必须是非空字符串"
        if isinstance(item, (dict, list)):
            return None, "inputs.%s 必须是字符串、数字或布尔值" % key
        out[key] = item
    return out, None


# ─── workflow_dispatch inputs 解析 ───

def parse_workflow_inputs(text):
    """从 workflow YAML 里解析 workflow_dispatch.inputs。

    不引入 YAML 依赖，只处理 GitHub Actions 常用的缩进写法和 choice 列表。
    """
    lines = text.splitlines()

    def indent_of(line):
        return len(line) - len(line.lstrip(" "))

    wd_index = -1
    wd_indent = 0
    for i, line in enumerate(lines):
        if re.match(r"^\s*workflow_dispatch\s*:\s*(?:#.*)?$", line):
            wd_index = i
            wd_indent = indent_of(line)
            break
    if wd_index < 0:
        return []

    inputs_index = -1
    inputs_indent = 0
    for i in range(wd_index + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        indent = indent_of(line)
        if indent <= wd_indent:
            break
        if re.match(r"^\s*inputs\s*:\s*(?:#.*)?$", line):
            inputs_index = i
            inputs_indent = indent
            break
    if inputs_index < 0:
        return []

    start = -1
    base_indent = 0
    for i in range(inputs_index + 1, len(lines)):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        start = i
        base_indent = indent_of(line)
        break
    if start < 0 or base_indent <= inputs_indent:
        return []

    items = []
    current = None
    in_options = False

    def flush():
        if current is not None:
            items.append(current)

    for i in range(start, len(lines)):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = indent_of(line)
        if indent < base_indent:
            break
        if indent == base_indent:
            match = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
            if not match:
                continue
            flush()
            current = {
                "name": match.group(1),
                "description": "",
                "required": False,
                "default": "",
                "type": "string",
            }
            in_options = False
            continue
        if current is None:
            continue

        prop = re.match(
            r"^\s*(description|required|default|type|options)\s*:\s*(.*)$", line
        )
        if prop:
            key = prop.group(1)
            value = prop.group(2).strip()
            value = re.sub(r"\s+#.*$", "", value).strip()
            value = value.strip("'\"")
            if key == "required":
                current["required"] = value.lower() == "true"
            elif key == "type":
                current["type"] = value or "string"
                in_options = current["type"] == "choice"
            elif key == "default":
                current["default"] = value
            elif key == "description":
                current["description"] = value
            elif key == "options":
                in_options = True
                opts = []
                if value.startswith("[") and value.endswith("]"):
                    for part in value[1:-1].split(","):
                        part = part.strip().strip("'\"")
                        if part:
                            opts.append(part)
                if opts:
                    current["options"] = opts
            continue

        if in_options:
            opt = re.match(r"^\s*-\s*(.*)$", line)
            if opt:
                value = opt.group(1).strip().strip("'\"")
                if value:
                    current.setdefault("options", []).append(value)

    flush()
    return items


def setup(ctx):
    def state():
        cfg = _load(ctx)
        return {
            "ok": True,
            "token_set": bool(cfg["token"]),
            "repo": cfg["repo"],
            "workflow": cfg["workflow"],
            "ref": cfg["ref"],
            "last": ctx.kv.get("gh.last"),
            "presets": _presets(ctx),
            "mirror": ctx.kv.get("gh.mirror", DEFAULT_MIRROR) or DEFAULT_MIRROR,
            "include_prerelease": bool(ctx.kv.get("gh.include_prerelease", False)),
        }

    def set_mirror(mirror=""):
        """Release 下载镜像前缀；为空则恢复内置默认。"""
        value = (mirror or "").strip()
        if value and not re.match(r"^https?://[^\s]+\/$", value):
            return _error(400, "镜像前缀要以 http(s):// 开头并以 / 结尾")
        if value:
            ctx.kv.set("gh.mirror", value)
        else:
            ctx.kv.set("gh.mirror", DEFAULT_MIRROR)
        return {"ok": True, "mirror": ctx.kv.get("gh.mirror", DEFAULT_MIRROR)}

    def set_prerelease(include_prerelease=False):
        """关闭=只看最新正式版（latest）；开启=列出全部含预发布。"""
        if isinstance(include_prerelease, str):
            include_prerelease = include_prerelease.lower() in ("1", "true", "yes", "on")
        value = bool(include_prerelease)
        ctx.kv.set("gh.include_prerelease", value)
        return {"ok": True, "include_prerelease": value}

    def config(repo="", workflow="", ref="main", token=""):
        """token 为空且已设置时维持旧值；非敏感字段直接覆盖。"""
        cfg = _load(ctx)

        repo = (repo or "").strip()
        workflow = (workflow or "").strip()
        ref = (ref or "").strip() or "main"
        token = (token or "").strip()

        if not cfg["token"] and not token:
            return _error(400, "Token 还没设置，首次必须填写")
        if not REPO_RE.match(repo):
            return _error(400, "仓库要写成 owner/name")
        if workflow and not WF_RE.match(workflow):
            return _error(400, "工作流要写成文件名（如 build.yml）或 workflow id")
        if not REF_RE.match(ref):
            return _error(400, "ref 含非法字符")

        ctx.kv.set("gh.repo", repo)
        ctx.kv.set("gh.workflow", workflow)
        ctx.kv.set("gh.ref", ref)
        if token:
            ctx.kv.set("gh.token", token)
        return {"ok": True, "message": "配置已保存"}

    def workflows(repo=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/actions/workflows?per_page=100" % (API, repo),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        out = []
        for item in (body or {}).get("workflows") or []:
            path = item.get("path") or ""
            out.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "path": path,
                    "state": item.get("state"),
                    "filename": path.rsplit("/", 1)[-1] if path else "",
                }
            )
        return {"ok": True, "repo": repo, "workflows": out}

    def branches(repo=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/branches?per_page=100" % (API, repo),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        out = []
        for item in (body if isinstance(body, list) else []):
            out.append({"name": item.get("name"), "protected": bool(item.get("protected"))})
        return {"ok": True, "repo": repo, "branches": out}

    def repo_meta(repo=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        body, err = _gh(ctx, "GET", "%s/repos/%s" % (API, repo), token)
        if err:
            return _error(502 if body is None else 400, err)
        return {
            "ok": True,
            "repo": repo,
            "full_name": (body or {}).get("full_name") or repo,
            "default_branch": (body or {}).get("default_branch") or "main",
            "private": bool((body or {}).get("private")),
        }

    def repos(owner=""):
        """列出 owner 名下的仓库，供前端选择后填回 repo 输入框。"""
        token, err = _token_or_error(ctx)
        if err:
            return err
        owner = (owner or "").strip().lstrip("@")
        if not owner or not OWNER_RE.match(owner):
            return _error(400, "owner 不合法（只允许字母、数字、点、横线、下划线）")
        body, err = _gh(
            ctx,
            "GET",
            "%s/users/%s/repos?per_page=100&sort=updated&type=owner"
            % (API, quote(owner, safe="")),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        out = []
        for item in (body if isinstance(body, list) else []):
            full = item.get("full_name") or ""
            if not full:
                continue
            out.append(
                {
                    "full_name": full,
                    "name": item.get("name") or "",
                    "private": bool(item.get("private")),
                    "description": item.get("description") or "",
                    "updated": (item.get("updated_at") or "")[:10],
                }
            )
        out.sort(key=lambda x: x["full_name"].lower())
        return {"ok": True, "owner": owner, "repos": out}

    def releases(repo="", per_page=10, include_prerelease=False):
        """列出仓库的 Release 及资产；下载 URL 原样返回，镜像前缀由前端拼。

        不勾选（默认）走 releases/latest，只取最新的一个正式版（GitHub 官方排除
        预发布和草稿），用于快速拿到别的项目的最新版；勾选则走 releases 列表，
        输出含预发布的全部 Release，用于自己的项目。
        """
        # query 参数是无类型字符串：'0' 在 Python 里为真，必须显式解析
        if isinstance(include_prerelease, str):
            include_prerelease = include_prerelease.lower() in ("1", "true", "yes", "on")
        else:
            include_prerelease = bool(include_prerelease)
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        try:
            n = int(per_page)
        except (TypeError, ValueError):
            n = 10
        n = max(1, min(n, 30))

        if include_prerelease:
            path = "%s/repos/%s/releases?per_page=%d" % (API, repo, n)
        else:
            # latest 只返回一个最新正式版；无正式版时 API 返回 404，按空列表处理
            path = "%s/repos/%s/releases/latest" % (API, repo)
        body, err = _gh(ctx, "GET", path, token)
        if err:
            # latest 无正式版时 GitHub 回 404 Not Found，按空列表 + 提示处理
            if (not include_prerelease and isinstance(body, dict)
                    and body.get("message") == "Not Found"):
                return {"ok": True, "repo": repo, "releases": [], "no_latest": True}
            return _error(502 if body is None else 400, err)

        raw = body if isinstance(body, list) else ([body] if isinstance(body, dict) else [])
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("draft"):
                continue
            assets = []
            for a in (item.get("assets") or []):
                if not isinstance(a, dict):
                    continue
                url = a.get("browser_download_url") or ""
                if not url:
                    continue
                assets.append(
                    {
                        "name": a.get("name") or url.rsplit("/", 1)[-1],
                        "size": int(a.get("size") or 0),
                        "downloads": int(a.get("download_count") or 0),
                        "url": url,
                    }
                )
            out.append(
                {
                    "id": item.get("id"),
                    "tag": item.get("tag_name") or "",
                    "name": item.get("name") or "",
                    "published": (item.get("published_at") or "")[:10],
                    "prerelease": bool(item.get("prerelease")),
                    "draft": bool(item.get("draft")),
                    "body": item.get("body") or "",
                    "url": item.get("html_url") or "",
                    "assets": assets,
                }
            )
        return {"ok": True, "repo": repo, "releases": out}

    def tree(repo="", ref=""):
        """一次请求拿整棵 git 树（含 blob sha），供文件树 + 文件内容共用。"""
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        ref = (ref or _load(ctx)["ref"] or "main").strip()
        if not REF_RE.match(ref):
            return _error(400, "ref 不合法")

        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/git/trees/%s?recursive=1"
            % (API, repo, quote(ref, safe="")),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)

        entries = []
        for item in ((body or {}).get("tree") or []):
            if not isinstance(item, dict):
                continue
            path = item.get("path") or ""
            kind = item.get("type") or ""
            if not path or kind not in ("blob", "tree"):
                continue
            if not _safe_path(path):
                continue
            entries.append(
                {
                    "path": path,
                    "type": kind,
                    "sha": item.get("sha") or "",
                    "size": int(item.get("size") or 0) if kind == "blob" else 0,
                }
            )
        return {
            "ok": True,
            "repo": repo,
            "ref": ref,
            "truncated": bool((body or {}).get("truncated")),
            "entries": entries,
        }

    def _hex_preview(raw):
        """二进制文件给前 512 字节 hex dump，16 字节一行带偏移。"""
        chunk = raw[:HEX_PREVIEW_BYTES]
        lines = []
        for i in range(0, len(chunk), 16):
            part = chunk[i:i + 16]
            hx = " ".join("%02x" % b for b in part)
            lines.append("%08x  %-47s" % (i, hx))
        return "\n".join(lines)

    def file(repo="", ref="", path="", sha=""):
        """读单个文件内容：blob sha 走 git blob API，避开 contents 的 1MB 限制。

        非文本/超限文件不返回乱码正文，改给 hex 预览 + 下载 URL，由前端拼镜像。
        """
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        path = (path or "").strip().lstrip("/")
        if not _safe_path(path):
            return _error(400, "文件路径不合法")

        ref = (ref or _load(ctx)["ref"] or "main").strip()
        if not REF_RE.match(ref):
            return _error(400, "ref 不合法")

        sha = (sha or "").strip()
        # tree 接口带回了 blob sha，优先用 git blob API（无 1MB 限制）；
        # sha 缺失时退回 contents API（会跟随 ref）。
        if SHA_RE.match(sha):
            body, err = _gh(
                ctx,
                "GET",
                "%s/repos/%s/git/blobs/%s" % (API, repo, quote(sha, safe="")),
                token,
            )
        else:
            body, err = _gh(
                ctx,
                "GET",
                "%s/repos/%s/contents/%s?ref=%s"
                % (API, repo, quote(path, safe="/"), quote(ref, safe="")),
                token,
            )
        if err:
            return _error(502 if body is None else 400, err)

        size = int((body or {}).get("size") or 0)
        raw_url = "https://raw.githubusercontent.com/%s/%s/%s" % (
            repo, quote(ref, safe=""), quote(path, safe="/")
        )
        html_url = "https://github.com/%s/blob/%s/%s" % (
            repo, quote(ref, safe=""), quote(path, safe="/")
        )
        base = {
            "repo": repo,
            "path": path,
            "ref": ref,
            "sha": (body or {}).get("sha") or sha,
            "size": size,
            "raw_url": raw_url,
            "html_url": html_url,
        }

        # 超限：不解码不返回正文，只给下载信息。
        if size > MAX_FILE_BYTES:
            return {
                "ok": True,
                **base,
                "kind": "too_large",
                "text": "",
                "hex": "",
                "lines": 0,
                "truncated": False,
                "limit": MAX_FILE_BYTES,
            }

        content = (body or {}).get("content") or ""
        encoding = (body or {}).get("encoding") or ""
        if not content or encoding != "base64":
            return _error(400, "文件内容为空或不是 base64，无法读取")
        try:
            raw = base64.b64decode("".join(content.split()))
        except (ValueError, OSError):
            return _error(400, "文件内容 base64 解码失败")

        # 二进制判定：含 NUL 或 UTF-8 解码失败。
        if b"\x00" in raw:
            return {
                "ok": True, **base, "kind": "binary",
                "text": "", "hex": _hex_preview(raw), "lines": 0, "truncated": False,
            }
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "ok": True, **base, "kind": "binary",
                "text": "", "hex": _hex_preview(raw), "lines": 0, "truncated": False,
            }

        truncated = len(text) > MAX_FILE_CHARS
        if truncated:
            text = text[:MAX_FILE_CHARS]
        return {
            "ok": True, **base, "kind": "text",
            "text": text, "hex": "", "lines": text.count("\n") + 1,
            "truncated": truncated, "limit": MAX_FILE_CHARS,
        }

    def commit(repo="", branch=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        cfg = _load(ctx)
        repo, err = _repo_or_error(repo, cfg)
        if err:
            return err
        branch = (branch or cfg["ref"] or "main").strip()
        if not REF_RE.match(branch):
            return _error(400, "分支名不合法")
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/commits?sha=%s&per_page=1"
            % (API, repo, quote(branch, safe="")),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        if not isinstance(body, list) or not body:
            return {"ok": True, "commit": None}
        item = body[0]
        commit_info = item.get("commit") or {}
        return {
            "ok": True,
            "commit": {
                "sha": item.get("sha") or "",
                "message": (commit_info.get("message") or "").split("\n")[0],
                "author": (commit_info.get("author") or {}).get("name") or "",
                "date": (commit_info.get("author") or {}).get("date") or "",
                "url": item.get("html_url") or "",
            },
        }

    def workflow_inputs(repo="", path=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        path = (path or "").strip()
        if not path or not PATH_RE.match(path) or ".." in path.split("/"):
            return _error(400, "工作流路径不合法")
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/contents/%s" % (API, repo, quote(path, safe="/")),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        content = (body or {}).get("content") or ""
        if not content:
            return _error(400, "工作流文件为空或过大，无法读取")
        try:
            text = base64.b64decode(content.replace("\n", "")).decode("utf-8")
        except (ValueError, OSError):
            return _error(400, "工作流文件不是 UTF-8 文本")
        return {"ok": True, "inputs": parse_workflow_inputs(text)}

    def dispatch(repo="", workflow="", ref="", inputs=None):
        token, err = _token_or_error(ctx)
        if err:
            return err
        cfg = _load(ctx)
        repo, err = _repo_or_error(repo, cfg)
        if err:
            return err
        workflow = (workflow or cfg["workflow"] or "").strip()
        ref = (ref or cfg["ref"] or "main").strip()
        if not workflow:
            return _error(400, "先选择工作流")
        if not WF_RE.match(workflow):
            return _error(400, "workflow 不合法")
        if not REF_RE.match(ref):
            return _error(400, "ref 不合法")

        cleaned, err = _clean_inputs(inputs)
        if err:
            return _error(400, err)

        payload = {"ref": ref}
        if cleaned:
            payload["inputs"] = cleaned

        _, err = _gh(
            ctx,
            "POST",
            "%s/repos/%s/actions/workflows/%s/dispatches"
            % (API, repo, quote(workflow, safe="")),
            token,
            payload,
        )
        if err:
            return _error(400, err)

        record = {
            "repo": repo,
            "workflow": workflow,
            "ref": ref,
            "at": time.strftime("%m-%d %H:%M:%S"),
        }
        ctx.kv.set("gh.last", record)
        return {
            "ok": True,
            "message": "已触发 %s @ %s" % (workflow, ref),
            **record,
        }

    def runs(repo="", workflow="", count=5):
        token, err = _token_or_error(ctx)
        if err:
            return err
        cfg = _load(ctx)
        repo, err = _repo_or_error(repo, cfg)
        if err:
            return err
        workflow = (workflow or cfg["workflow"] or "").strip()
        if not workflow:
            return _error(400, "先选择工作流")
        if not WF_RE.match(workflow):
            return _error(400, "工作流不合法")
        try:
            count = max(1, min(10, int(count)))
        except (TypeError, ValueError):
            count = 5

        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/actions/workflows/%s/runs?per_page=%d"
            % (API, repo, quote(workflow, safe=""), count),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        out = []
        for item in (body or {}).get("workflow_runs") or []:
            out.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "status": item.get("status"),
                    "conclusion": item.get("conclusion"),
                    "branch": item.get("head_branch"),
                    "at": (item.get("created_at") or "")[:19].replace("T", " "),
                    "url": item.get("html_url"),
                    "attempt": item.get("run_attempt"),
                    "event": item.get("event"),
                }
            )
        return {"ok": True, "repo": repo, "workflow": workflow, "runs": out}

    def run_jobs(repo="", run_id=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        run_id = str(run_id or "").strip()
        if not run_id.isdigit():
            return _error(400, "run_id 不合法")
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/actions/runs/%s/jobs?per_page=100"
            % (API, repo, run_id),
            token,
        )
        if err:
            return _error(502 if body is None else 400, err)
        jobs = []
        for item in (body or {}).get("jobs") or []:
            jobs.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "status": item.get("status"),
                    "conclusion": item.get("conclusion"),
                    "started_at": item.get("started_at"),
                    "completed_at": item.get("completed_at"),
                    "steps": [
                        {
                            "name": step.get("name"),
                            "status": step.get("status"),
                            "conclusion": step.get("conclusion"),
                            "number": step.get("number"),
                        }
                        for step in (item.get("steps") or [])
                    ],
                }
            )
        return {"ok": True, "jobs": jobs}

    def run_logs(repo="", job_id=""):
        token, err = _token_or_error(ctx)
        if err:
            return err
        repo, err = _repo_or_error(repo, _load(ctx))
        if err:
            return err
        job_id = str(job_id or "").strip()
        if not job_id.isdigit():
            return _error(400, "job_id 不合法")
        text, err = _gh_text(
            ctx,
            "%s/repos/%s/actions/jobs/%s/logs" % (API, repo, job_id),
            token,
        )
        if err:
            return _error(502, err)
        return {"ok": True, "log": text or ""}

    def presets():
        return {"ok": True, "presets": _presets(ctx)}

    def save_preset(repo="", workflow="", ref="", inputs=None, name=""):
        cfg = _load(ctx)
        repo, err = _repo_or_error(repo, cfg)
        if err:
            return err
        workflow = (workflow or "").strip()
        ref = (ref or cfg["ref"] or "main").strip()
        if not workflow or not WF_RE.match(workflow):
            return _error(400, "先选择工作流")
        if not REF_RE.match(ref):
            return _error(400, "ref 不合法")
        cleaned, err = _clean_inputs(inputs)
        if err:
            return _error(400, err)
        name = (name or "").strip() or ("%s · %s" % (repo, workflow))

        items = _presets(ctx)
        current = None
        for item in items:
            if (
                item["repo"] == repo
                and item["workflow"] == workflow
                and item["ref"] == ref
            ):
                current = item
                break
        if current is None:
            current = {"id": uuid.uuid4().hex[:10]}
            items.append(current)
        current.update(
            {
                "name": name,
                "repo": repo,
                "workflow": workflow,
                "ref": ref,
                "inputs": cleaned,
            }
        )
        _save_presets(ctx, items)
        return {"ok": True, "message": "预设已保存", "presets": _presets(ctx)}

    def delete_preset(id=""):
        id = str(id or "").strip()
        if not id:
            return _error(400, "缺少预设 id")
        items = _presets(ctx)
        kept = [item for item in items if item["id"] != id]
        if len(kept) == len(items):
            return _error(404, "预设不存在")
        _save_presets(ctx, kept)
        return {"ok": True, "message": "预设已删除", "presets": kept}

    def card():
        last = ctx.kv.get("gh.last")
        if last:
            return {
                "value": last.get("workflow") or "—",
                "hint": "上次触发 %s" % (last.get("at") or ""),
            }
        return {"value": "—", "hint": "还没触发过"}

    ctx.route.get("/state", state)
    ctx.route.post("/config", config)
    ctx.route.post("/mirror", set_mirror)
    ctx.route.post("/prerelease", set_prerelease)
    ctx.route.get("/workflows", workflows)
    ctx.route.get("/branches", branches)
    ctx.route.get("/repo-meta", repo_meta)
    ctx.route.get("/repos", repos)
    ctx.route.get("/releases", releases)
    ctx.route.get("/tree", tree)
    ctx.route.get("/file", file)
    ctx.route.get("/commit", commit)
    ctx.route.get("/workflow-inputs", workflow_inputs)
    ctx.route.post("/dispatch", dispatch)
    ctx.route.get("/runs", runs)
    ctx.route.get("/run-jobs", run_jobs)
    ctx.route.get("/run-logs", run_logs)
    ctx.route.get("/presets", presets)
    ctx.route.post("/presets", save_preset)
    ctx.route.delete("/presets/{id}", delete_preset)
    ctx.route.get("/card", card)
