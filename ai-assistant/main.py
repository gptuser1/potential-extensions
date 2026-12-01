"""AI 助手扩展。

职责边界（重要）：
- AI 侧只暴露两个工具：read_doc（按需读内置文档）、write_file（把生成的脚本
  落盘到 vfs 共享卷 /home/scripts/）。**没有 run_script 工具**——执行权不在 AI。
- 脚本生成后展示在扩展页，由用户自己决定是否执行；点「执行」才走 /api/run，
  由后端调 repl.run service 跑 vfs 里的脚本。执行不经过 LLM。

依赖内核能力：ctx.settings/net(http)/storage(vfs)/service(use repl.run)/route/kv。
"""

import os
import re
import json
import uuid
import threading

import requests

DOC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doc")
SCRIPT_DIR = "/home/scripts"          # vfs 共享卷约定目录，repl 与助手同一棵树
MAX_TURNS = 6                          # agent loop 最大轮数，防 read_doc 死循环
_jobs = {}                             # job_id -> {state, ...}，进程内；新对话不清理也无害


def _log(ctx, msg):
    try:
        ctx.log.info(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- 配置
def _conf(ctx):
    g = ctx.settings.get
    return {
        "base_url": (g("base_url") or "https://api.openai.com/v1").rstrip("/"),
        "api_key": g("api_key") or "",
        "model": g("model") or "gpt-4o-mini",
    }


# ---------------------------------------------------------------- 工具实现
def _tool_read_doc(args):
    path = args.get("path", "")
    # 只允许读 doc/ 下的 .md，挡住 .. 与绝对路径
    if not path.endswith(".md") or ".." in path or path.startswith("/"):
        return {"ok": False, "error": "path must be a .md under doc/, no '..' or leading '/'"}

    full = os.path.join(DOC_DIR, path)
    if not os.path.isfile(full):
        return {"ok": False, "error": "no such doc: %s" % path}
    with open(full, "r", encoding="utf-8") as f:
        text = f.read()
    # 简易分页，防单文件撑爆上下文
    offset = int(args.get("offset", 0))
    limit = int(args.get("limit", 400))
    lines = text.splitlines()
    chunk = "\n".join(lines[offset:offset + limit])
    return {"ok": True, "path": path, "total_lines": len(lines),
            "offset": offset, "content": chunk}


def _tool_write_file(ctx, args):
    name = args.get("name", "")
    content = args.get("content", "")
    if not name or not name.endswith(".py"):
        return {"ok": False, "error": "name must end with .py"}
    if ".." in name or "/" in name:
        return {"ok": False, "error": "name must be a bare filename, no path separators"}
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    vpath = "%s/%s" % (SCRIPT_DIR, safe)
    try:
        ctx.vfs.write_text(vpath, content)
    except Exception as e:
        return {"ok": False, "error": "write failed: %s" % e}
    return {"ok": True, "path": vpath, "bytes": len(content.encode("utf-8"))}


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_doc",
            "description": "读取 ai-assistant 内置文档。path 用 repl-env.md 查执行环境与用法；用 services.md 查全仓跨扩展服务契约（签名/参数/返回）。写脚本前不确定环境、或要调别的扩展时调用；普通寒暄不要调。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "doc/ 下的相对路径，如 repl-env.md；先看 INDEX.md"},
                    "offset": {"type": "integer", "description": "起始行，默认 0"},
                    "limit": {"type": "integer", "description": "读取行数，默认 400"}
                },
                "required": ["path"]
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把生成的 Python 脚本落盘到 vfs 共享卷 /home/scripts/。写完告诉用户去扩展页点执行即可，不要自己执行。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "脚本文件名，如 plot_y_x2.py"},
                    "content": {"type": "string", "description": "完整 Python 源码"}
                },
                "required": ["name", "content"]
            },
        },
    },
]


def _system_prompt():
    try:
        with open(os.path.join(DOC_DIR, "INDEX.md"), "r", encoding="utf-8") as f:
            index = f.read()
    except Exception:
        index = "(INDEX 缺失)"
    return (
        "你是 Potential 上的 AI 助手。你通过生成 Python 脚本帮用户完成任务。\n"
        "规则：\n"
        "1. 需要环境/用法信息时先调 read_doc 查文档，别凭记忆写。\n"
        "2. 用 write_file 把脚本写到 /home/scripts/，命名贴合需求。\n"
        "3. 你【不能】执行脚本。写完脚本后用自然语言告诉用户：脚本已生成，"
        "请在扩展页查看并点击「执行」。\n"
        "4. 脚本要自包含：matplotlib 用 Agg 后端，产物 savefig 到 /home/scripts/。\n\n"
        "# 文档索引\n" + index
    )


# ---------------------------------------------------------------- agent loop
def _run_agent(ctx, job, user_text, history):
    """在后台线程跑。job 是 _jobs[job_id]，实时写回状态供前端轮询。"""
    try:
        cfg = _conf(ctx)
        if not cfg["api_key"]:
            job.update(state="error", error="未配置 API Key，请到设置页填写")
            return
        messages = [{"role": "system", "content": _system_prompt()}]
        messages += history
        messages.append({"role": "user", "content": user_text})

        for _turn in range(MAX_TURNS):
            resp = requests.post(
                cfg["base_url"] + "/chat/completions",
                headers={"Authorization": "Bearer " + cfg["api_key"]},
                json={"model": cfg["model"], "messages": messages,
                      "tools": TOOLS, "tool_choice": "auto", "temperature": 0.2},
                timeout=30,
            )
            if resp.status_code != 200:
                job.update(state="error", error="LLM %d: %s" % (resp.status_code, resp.text[:200]))
                return
            msg = resp.json()["choices"][0]["message"]
            messages.append(msg)
            calls = msg.get("tool_calls") or []
            if not calls:
                job.update(state="done", reply=msg.get("content") or "",
                           history=messages[1:])  # 去掉 system，存起来做多轮
                return
            for c in calls:
                fn = c.get("function", {})
                name = fn.get("name")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                if name == "read_doc":
                    result = _tool_read_doc(args)
                elif name == "write_file":
                    result = _tool_write_file(ctx, args)
                else:
                    result = {"ok": False, "error": "unknown tool: %s" % name}
                messages.append({
                    "role": "tool",
                    "tool_call_id": c.get("id"),
                    "content": json.dumps(result, ensure_ascii=False),
                })
        job.update(state="error", error="超过最大轮数，已终止")
    except Exception as e:
        _log(ctx, "agent error: %s" % e)
        job.update(state="error", error=str(e))


# ---------------------------------------------------------------- 路由
def setup(ctx):
    state = {"history": []}

    @ctx.route.post("/api/chat")
    def chat(body):
        text = (body or {}).get("text", "").strip()
        if not text:
            return {"ok": False, "error": "empty text"}
        job_id = uuid.uuid4().hex
        job = {"state": "running"}
        _jobs[job_id] = job
        hist = list(state["history"])
        threading.Thread(target=_run_agent, args=(ctx, job, text, hist), daemon=True).start()
        return {"ok": True, "job_id": job_id}

    @ctx.route.get("/api/chat/<job_id>")
    def chat_poll(job_id):
        job = _jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "no such job"}
        if job.get("state") == "done":
            state["history"] = job.get("history", [])
            return {"ok": True, "state": "done", "reply": job.get("reply", "")}
        if job.get("state") == "error":
            return {"ok": True, "state": "error", "error": job.get("error", "")}
        return {"ok": True, "state": "running"}

    @ctx.route.get("/api/scripts")
    def scripts():
        try:
            names = [n for n in ctx.vfs.listdir(SCRIPT_DIR) if n.endswith(".py")]
        except Exception:
            names = []
        return {"ok": True, "scripts": names, "dir": SCRIPT_DIR}

    # 执行权在用户：前端点「执行」才调，AI 不参与
    @ctx.route.post("/api/run")
    def run(body):
        name = (body or {}).get("name", "")
        if not name or ".." in name or "/" in name:
            return {"ok": False, "error": "bad name"}
        vpath = "%s/%s" % (SCRIPT_DIR, name)
        try:
            svc = ctx.use("repl.run")
        except Exception as e:
            return {"ok": False, "error": "repl.run 不可用（repl 已安装？）: %s" % e}
        try:
            res = svc.run_file(vpath)   # 同步，受 5s 看门狗；重活让脚本自己走 ctx.task
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "result": res}

    _log(ctx, "ai-assistant setup done")
