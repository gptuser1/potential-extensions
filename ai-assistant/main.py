"""AI 助手扩展。

职责边界（重要）：
- AI 侧只暴露两个工具：read_doc（按需读内置文档）、write_file（把生成的脚本
  落盘到 vfs 共享卷 /home/scripts/）。**没有 run_script 工具**——执行权不在 AI。
- 脚本生成后展示在扩展页，由用户自己决定是否执行；点「执行」才走 run 路由，
  由后端调 repl.run service 跑 vfs 里的脚本。执行不经过 LLM。

依赖内核能力：ctx.net(http)/ctx.storage(vfs)/ctx.service(use repl.run)/ctx.route/ctx.kv。
配置（base_url/api_key/model/mode/...）不存在伪造的 manifest settings 里，
而是由用户在扩展网页的设置面板填写，经 config 路由落进 ctx.kv（本扩展私有），
_conf 统一从 ctx.kv 读。扩展路由统一不带 /api 前缀——内核分发时已剥离。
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
CONFIG_KEY = "config"                  # ctx.kv 里存配置的键
LLM_CONNECT_TIMEOUT = 10               # 连接超时（秒）
LLM_READ_TIMEOUT = 120                 # 读取超时（秒）；Qwen3 带 tools+schema 常超 30s
LLM_MAX_RETRIES = 1                    # 仅对读超时重试（网络抖动），其他错误不重试
_jobs = {}                             # job_id -> {state, ...}，进程内；新对话不清理也无害

DEFAULTS = {
    "base_url": "https://api.siliconflow.cn/v1",
    "api_key": "",
    "model": "Qwen/Qwen3-8B",
    "mode": "work",
    "enable_thinking": "false",
    "strict_tools": "true",
}


def _log(ctx, msg):
    try:
        ctx.log.info(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- 配置
def _load_raw(ctx):
    """从 ctx.kv 读用户配置（dict）；缺失/异常一律回空 dict，由 _conf 补默认值。"""
    try:
        cfg = ctx.kv.get(CONFIG_KEY, {}) or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _conf(ctx):
    raw = _load_raw(ctx)
    def g(k):
        return raw.get(k, DEFAULTS.get(k, ""))
    mode = (str(g("mode") or "work").lower().strip() or "work")
    return {
        "base_url": (g("base_url") or DEFAULTS["base_url"]).rstrip("/"),
        "api_key": g("api_key") or "",
        "model": g("model") or DEFAULTS["model"],
        # 思考开关：硅基流动对 Qwen3 等混合推理模型用 enable_thinking 控制。
        # 默认关，要开需显式传 true；无论开关都带上该字段（Qwen3 默认开思考，不传 false 关不掉）。
        "enable_thinking": (str(g("enable_thinking") or "false").lower()
                            in ("1", "true", "yes", "on")),
        # 运行模式：chat=自由对话（自然语言+正则抓代码块）；work=动作协议
        # （最终响应强制 json_schema，出 {message, scripts[]}，前端不靠正则）。
        "mode": mode,
        # 工具结构化输出：strict=true 时服务端按 schema 强约束 tool 参数。
        # 个别模型/网关不支持 strict 会返回 400，此时关掉即走宽松模式。
        # work 模式下强制 strict（动作协议离不开结构化参数），chat 模式跟随设置。
        "strict_tools": (mode != "chat" or
                         str(g("strict_tools") or "true").lower()
                         not in ("0", "false", "no", "off")),
        # 是否对最终响应注入 response_format(json_schema)。仅 work 模式开启。
        "use_schema": mode != "chat",
    }


def _public_config(ctx):
    """给前端的设置回显：api_key 只回是否已配置，不回明文。"""
    raw = _load_raw(ctx)
    return {
        "base_url": raw.get("base_url", DEFAULTS["base_url"]),
        "model": raw.get("model", DEFAULTS["model"]),
        "mode": raw.get("mode", DEFAULTS["mode"]),
        "enable_thinking": str(raw.get("enable_thinking", DEFAULTS["enable_thinking"])),
        "strict_tools": str(raw.get("strict_tools", DEFAULTS["strict_tools"])),
        "has_api_key": bool(raw.get("api_key")),
    }


def _save_config(ctx, data):
    """合并保存用户配置到 ctx.kv；api_key 仅当显式传非空值才覆盖，避免回显抹掉已存 key。"""
    raw = _load_raw(ctx)
    for k in ("base_url", "model", "mode", "enable_thinking", "strict_tools"):
        if data.get(k) is not None:
            raw[k] = str(data[k])
    if data.get("api_key"):
        raw["api_key"] = str(data["api_key"])
    ctx.kv.set(CONFIG_KEY, raw)
    return _public_config(ctx)


# 工作模式最终响应的结构化契约：模型不再吐自由文本+```py 代码块，
# 而是直接产出 {message, scripts[]}，前端按字段渲染脚本卡片，去掉正则环节。
RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "message": {"type": "string", "description": "给用户的一句简短说明"},
        "scripts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "description": "脚本文件名，如 plot_y_x2.py"},
                    "content": {"type": "string", "description": "完整 Python 源码"},
                },
                "required": ["name", "content"],
            },
        },
    },
    "required": ["message", "scripts"],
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


def _build_tools(strict):
    """构造 tools 定义。strict=True 时按结构化输出子集改写 schema：
    每个 object 需 additionalProperties=false，且所有字段都进 required
    （可选字段用 ``["type", "null"]`` 表达），并在 function 上带 strict 标志。"""
    if strict:
        read_params = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "doc/ 下的相对路径，如 repl-env.md；先看 INDEX.md"},
                "offset": {"type": ["integer", "null"], "description": "起始行，默认 0"},
                "limit": {"type": ["integer", "null"], "description": "读取行数，默认 400"},
            },
            "required": ["path", "offset", "limit"],
        }
        write_params = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string", "description": "脚本文件名，如 plot_y_x2.py"},
                "content": {"type": "string", "description": "完整 Python 源码"},
            },
            "required": ["name", "content"],
        }
    else:
        read_params = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "doc/ 下的相对路径，如 repl-env.md；先看 INDEX.md"},
                "offset": {"type": "integer", "description": "起始行，默认 0"},
                "limit": {"type": "integer", "description": "读取行数，默认 400"},
            },
            "required": ["path"],
        }
        write_params = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "脚本文件名，如 plot_y_x2.py"},
                "content": {"type": "string", "description": "完整 Python 源码"},
            },
            "required": ["name", "content"],
        }
    return [
        {
            "type": "function",
            "function": {
                "name": "read_doc",
                "description": "读取 ai-assistant 内置文档。path 用 repl-env.md 查执行环境与用法；用 services.md 查全仓跨扩展服务契约（签名/参数/返回）。写脚本前不确定环境、或要调别的扩展时调用；普通寒暄不要调。",
                "parameters": read_params,
                **({"strict": True} if strict else {}),
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "把生成的 Python 脚本落盘到 vfs 共享卷 /home/scripts/。写完告诉用户去扩展页点执行即可，不要自己执行。",
                "parameters": write_params,
                **({"strict": True} if strict else {}),
            },
        },
    ]


def _system_prompt(use_schema):
    try:
        with open(os.path.join(DOC_DIR, "INDEX.md"), "r", encoding="utf-8") as f:
            index = f.read()
    except Exception:
        index = "(INDEX 缺失)"
    common = (
        "1. 需要环境/用法信息时先调 read_doc 查文档，别凭记忆写。\n"
        "2. 用 write_file 把脚本写到 /home/scripts/，命名贴合需求。\n"
        "3. 你【不能】执行脚本。写完脚本后告诉用户：脚本已生成，"
        "请在扩展页查看并点击「执行」。\n"
        "4. 脚本要自包含：matplotlib 用 Agg 后端，产物 savefig 到 /home/scripts/。\n"
    )
    if use_schema:
        # 工作模式：出口是结构化 JSON，不写自由文本、不裹 ```py 代码块。
        head = (
            "你是 Potential 上的 AI 助手（工作模式）。你通过生成 Python 脚本帮用户完成任务。\n"
            "最终响应必须是符合 response_format 的 JSON 对象：message 写一句简短说明，"
            "scripts 数组放生成的脚本（每项含 name、content）；无需脚本时 scripts 为空数组。\n"
            "不要把脚本塞进 message，也不要用 ```py 代码块包裹。\n"
        )
    else:
        # 聊天模式：自由对话，脚本用 ```py 代码块给出，前端用正则兜底。
        head = (
            "你是 Potential 上的 AI 助手（聊天模式）。可以正常对话、解释，也可以在需要时生成脚本。\n"
            "需要生成脚本时，用 ```py ... ``` 代码块给出完整源码；脚本会由 write_file 落盘。\n"
        )
    return head + "规则：\n" + common + "\n# 文档索引\n" + index


# ---------------------------------------------------------------- LLM 调用
def _post_chat(ctx, cfg, body):
    """调用 chat/completions；读超时给足时间并对网络抖动重试一次。

    失败抛带可读中文的异常（保留原始错误文本，便于定位），不吞细节。
    """
    url = cfg["base_url"] + "/chat/completions"
    headers = {"Authorization": "Bearer " + cfg["api_key"]}
    timeout = (LLM_CONNECT_TIMEOUT, LLM_READ_TIMEOUT)
    for attempt in range(LLM_MAX_RETRIES + 1):
        try:
            return requests.post(url, headers=headers, json=body, timeout=timeout)
        except requests.exceptions.Timeout as e:
            if attempt < LLM_MAX_RETRIES:
                _log(ctx, "LLM 读超时，重试 %d/%d：%s"
                     % (attempt + 1, LLM_MAX_RETRIES, e))
                continue
            raise RuntimeError(
                "模型响应超时（连接 %ds / 读取 %ds，已重试 %d 次）。"
                "可稍后重试、换用更快的模型或在设置里关闭「开启思考」。原始错误：%s"
                % (LLM_CONNECT_TIMEOUT, LLM_READ_TIMEOUT, LLM_MAX_RETRIES, e)
            )
        except requests.exceptions.RequestException as e:
            raise RuntimeError("网络请求失败：%s" % e)


# ---------------------------------------------------------------- agent loop
def _run_agent(ctx, job, user_text, history):
    """在后台线程跑。job 是 _jobs[job_id]，实时写回状态供前端轮询。"""
    try:
        cfg = _conf(ctx)
        # 前端下拉指定的模式优先，覆盖设置项默认
        mode_override = job.get("mode_override")
        if mode_override in ("chat", "work"):
            cfg["mode"] = mode_override
            cfg["use_schema"] = (mode_override == "work")
            if mode_override == "work":
                cfg["strict_tools"] = True
        if not cfg["api_key"]:
            job.update(state="error", error="未配置 API Key，请到设置页填写")
            return
        messages = [{"role": "system", "content": _system_prompt(cfg["use_schema"])}]
        messages += history
        messages.append({"role": "user", "content": user_text})

        # 工作模式：最终响应强制结构化契约。每一轮都带上不影响——
        # 中间轮模型在调 tool，不会产出 content；只在收尾轮按 schema 出 JSON。
        payload_extra = {}
        if cfg["use_schema"]:
            payload_extra["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "assistant_response",
                                "strict": True,
                                "schema": RESPONSE_SCHEMA},
            }

        for _turn in range(MAX_TURNS):
            body = {"model": cfg["model"], "messages": messages,
                    "tools": _build_tools(cfg["strict_tools"]),
                    "tool_choice": "auto", "temperature": 0.2,
                    "stream": False,                            # 关闭流式输出
                    "enable_thinking": cfg["enable_thinking"]}  # 思考开/关
            body.update(payload_extra)
            resp = _post_chat(ctx, cfg, body)
            if resp.status_code != 200:
                job.update(state="error", error="LLM %d: %s" % (resp.status_code, resp.text[:200]))
                return
            msg = resp.json()["choices"][0]["message"]
            messages.append(msg)
            calls = msg.get("tool_calls") or []
            if not calls:
                job.update(state="done", reply=msg.get("content") or "",
                           mode=("work" if cfg["use_schema"] else "chat"),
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

    # 路由用仓库约定：ctx.route.post/get(path, handler) 普通注册，非装饰器。
    # handler 入参按名映射——POST body 的 JSON 字段 / 路径参数（{name} 花括号）。

    def chat(text="", mode=None):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty text"}
        # 前端可由下拉临时指定模式（chat/work），缺省用设置项默认值
        mode_override = mode or None
        job_id = uuid.uuid4().hex
        job = {"state": "running", "mode_override": mode_override}
        _jobs[job_id] = job
        hist = list(state["history"])
        threading.Thread(target=_run_agent, args=(ctx, job, text, hist), daemon=True).start()
        return {"ok": True, "job_id": job_id}

    def chat_poll(job_id):
        job = _jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "no such job"}
        if job.get("state") == "done":
            state["history"] = job.get("history", [])
            return {"ok": True, "state": "done", "reply": job.get("reply", ""),
                    "mode": job.get("mode", "chat")}
        if job.get("state") == "error":
            return {"ok": True, "state": "error", "error": job.get("error", "")}
        return {"ok": True, "state": "running"}

    def scripts():
        try:
            names = [n for n in ctx.vfs.listdir(SCRIPT_DIR) if n.endswith(".py")]
        except Exception:
            names = []
        return {"ok": True, "scripts": names, "dir": SCRIPT_DIR}

    # 执行权在用户：前端点「执行」才调，AI 不参与
    def run(name=""):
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

    # 配置读写：参数在扩展网页的设置面板填，落进 ctx.kv（不依赖伪造的 manifest settings）
    def config_get():
        return {"ok": True, "config": _public_config(ctx)}

    def config_set(req):
        # 参数必须叫 req/request：主仓 routes.call 会把「名为 body 的 handler 参数」
        # 理解成「从 JSON 里取 body 字段」。前端提交的是平铺字段，没有 body 键，
        # 若写成 def config_set(body=None) 参数会是 None，配置静默不保存却返回 ok。
        data = req.body if isinstance(req.body, dict) else {}
        cfg = _save_config(ctx, data)
        return {"ok": True, "config": cfg}

    # 路由不带 /api 前缀：内核分发 /ext/<id>/api/xxx 时已剥掉 api，
    # 拿 /xxx 来匹配。写成 /api/xxx 会永远匹配不上（404 没有注册）。
    ctx.route.post("/chat", chat)
    ctx.route.get("/chat/{job_id}", chat_poll)
    ctx.route.get("/scripts", scripts)
    ctx.route.post("/run", run)
    ctx.route.get("/config", config_get)
    ctx.route.post("/config", config_set)

    _log(ctx, "ai-assistant setup done")
