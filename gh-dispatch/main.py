"""GH 触发：保存 GitHub Token，触发仓库工作流并查看最近运行。

配置存扩展私有 kv：
  gh.token      PAT，敏感，接口只回 token_set 不回值
  gh.repo       owner/name
  gh.workflow   工作流文件名（如 build.yml）或 workflow id
  gh.ref        分支/tag，默认 main

凭据规则与用户约定一致：
  非敏感字段（repo/workflow/ref）直接显示值；
  token 只显示「已设置」，保存时留空则维持旧值。
"""

import json
import re
import time

API = "https://api.github.com"
UA = "potential-gh-dispatch"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
MAX_INPUTS = 16


class ConfigError(Exception):
    pass


def _headers(token, extra=None):
    h = {
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer %s" % token,
    }
    if extra:
        h.update(extra)
    return h


def _gh(ctx, method, url, token, payload=None):
    try:
        if payload is None:
            r = ctx.http.request(method, url, headers=_headers(token))
        else:
            r = ctx.http.request(
                method,
                url,
                headers=_headers(token, {"Content-Type": "application/json"}),
                data=json.dumps(payload).encode("utf-8"),
            )
    except TimeoutError:
        return None, "请求超时"
    except (ConnectionError, OSError) as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)

    if r.status == 204:
        return None, None
    body = {}
    try:
        body = r.json()
    except (ValueError, OSError):
        pass
    if r.status >= 400:
        msg = body.get("message") or ("GitHub API %d" % r.status)
        return body, msg
    return body, None


def _load(ctx):
    return {
        "token": ctx.kv.get("gh.token", ""),
        "repo": ctx.kv.get("gh.repo", ""),
        "workflow": ctx.kv.get("gh.workflow", ""),
        "ref": ctx.kv.get("gh.ref", "main"),
    }


def _error(status, message):
    return status, {"ok": False, "error": message}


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
        }

    def config(repo, workflow, ref="main", token=""):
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
        if not WF_RE.match(workflow):
            return _error(400, "工作流要写成文件名（如 build.yml）或 workflow id")
        if not REF_RE.match(ref):
            return _error(400, "ref 含非法字符")

        ctx.kv.set("gh.repo", repo)
        ctx.kv.set("gh.workflow", workflow)
        ctx.kv.set("gh.ref", ref)
        if token:
            ctx.kv.set("gh.token", token)
        return {"ok": True, "message": "配置已保存"}

    def workflows():
        cfg = _load(ctx)
        if not cfg["token"]:
            return _error(400, "Token 还没设置")
        if not cfg["repo"]:
            return _error(400, "仓库还没设置")
        body, err = _gh(
            ctx,
            "GET",
            "%s/repos/%s/actions/workflows?per_page=100" % (API, cfg["repo"]),
            cfg["token"],
        )
        if err and not body:
            return _error(502, err)
        if err:
            return _error(401 if "Bad credentials" in err else 400, err)
        out = []
        for item in body.get("workflows") or []:
            out.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "path": item.get("path"),
                    "state": item.get("state"),
                }
            )
        return {"ok": True, "workflows": out}

    def dispatch(workflow="", ref="", inputs=None):
        cfg = _load(ctx)
        if not cfg["token"]:
            return _error(400, "Token 还没设置")
        workflow = (workflow or "").strip() or cfg["workflow"]
        ref = (ref or "").strip() or cfg["ref"]
        if not cfg["repo"]:
            return _error(400, "仓库还没设置")
        if not WF_RE.match(workflow) or not REF_RE.match(ref):
            return _error(400, "workflow 或 ref 不合法")

        payload = {"ref": ref}
        if inputs:
            if isinstance(inputs, str):
                try:
                    inputs = json.loads(inputs)
                except ValueError:
                    return _error(400, "inputs 不是合法 JSON")
            if not isinstance(inputs, dict):
                return _error(400, "inputs 必须是 JSON 对象")
            if len(inputs) > MAX_INPUTS:
                return _error(400, "inputs 最多 %d 个" % MAX_INPUTS)
            payload["inputs"] = inputs

        _, err = _gh(
            ctx,
            "POST",
            "%s/repos/%s/actions/workflows/%s/dispatches"
            % (API, cfg["repo"], workflow),
            cfg["token"],
            payload,
        )
        if err:
            return _error(401 if "Bad credentials" in err else 400, err)

        record = {
            "workflow": workflow,
            "ref": ref,
            "at": time.strftime("%m-%d %H:%M:%S"),
        }
        ctx.kv.set("gh.last", record)
        return {"ok": True, "message": "已触发 %s @ %s" % (workflow, ref), **record}

    def runs(count=5):
        cfg = _load(ctx)
        if not cfg["token"]:
            return _error(400, "Token 还没设置")
        if not cfg["repo"]:
            return _error(400, "仓库还没设置")
        workflow = cfg["workflow"]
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
            % (API, cfg["repo"], workflow, count),
            cfg["token"],
        )
        if err and not body:
            return _error(502, err)
        if err:
            return _error(400, err)
        out = []
        for item in (body.get("workflow_runs") or [])[:count]:
            out.append(
                {
                    "status": item.get("status"),
                    "conclusion": item.get("conclusion"),
                    "branch": item.get("head_branch"),
                    "at": (item.get("created_at") or "")[:19].replace("T", " "),
                    "url": item.get("html_url"),
                }
            )
        return {"ok": True, "runs": out}

    def card():
        last = ctx.kv.get("gh.last")
        if last:
            return {"value": last["workflow"], "hint": "上次触发 %s" % last["at"]}
        return {"value": "—", "hint": "还没触发过"}

    ctx.route.get("/state", state)
    ctx.route.post("/config", config)
    ctx.route.get("/workflows", workflows)
    ctx.route.post("/dispatch", dispatch)
    ctx.route.get("/runs", runs)
    ctx.route.get("/card", card)
