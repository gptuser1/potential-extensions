"""AI 助手扩展。

职责边界（重要）：
- AI 侧可提供两个工具：read_doc（按需读用户勾选暴露的 vfs 文档）、write_file
  （保存脚本；通常直接用最终 JSON 的 scripts 交付）。工具模式关闭时都不发。
  **没有 run_script 工具**——执行权不在 AI。
- 模型收到的 system 由三部分组成：用户可编辑的 system_prompt（默认只有输出
  契约）、运行时反射的可用服务清单（ctx.list_services + inspect）、用户勾选
  的 vfs 文档清单/全文。不写死目录/库/时限/savefig，不打包静态文档。
- 脚本生成后展示在扩展页，由用户自己决定是否执行；点「执行」才走 run 路由，
  由后端调 repl.run service 跑 vfs 里的脚本。执行不经过 LLM。

LLM 供应商经 providers.py 适配：openai=OpenAI 兼容 chat/completions（硅基流动），
cloudflare=Workers AI 原生 /ai/run/{model}（model 在 URL、响应包 result、
strict 工具参数双重编码等差异都在 provider 里吸收）。_run_agent 只面向 provider
接口，加第三家只改 providers.py，不碰 agent loop。Cloudflare 也提供 /ai/v1
OpenAI 兼容端点，想用就把 provider 选 openai、base_url 填 .../ai/v1。

依赖内核能力：ctx.http(net)/ctx.storage(vfs)/ctx.service(use repl.run)/ctx.route/ctx.kv
（HTTP 实际走 requests，内核把网络能力暴露在 ctx.http）。
配置由用户在扩展网页的设置面板填写，经 config 路由落进 ctx.kv（本扩展私有），
_conf 统一从 ctx.kv 读。凭据按「账户」管理：accounts 列表每条含 id/name/provider
及凭据（cloudflare 存 account_id+api_key，openai 存 base_url+api_key），
active_account 指向当前主用账户，其 provider 决定用哪个 provider 适配。
api_key 只由用户输入、只落私有 kv，回显一律脱敏，不写进代码或清单。
model/max_tokens/enable_thinking/strict_tools/stream/script_dir 等为全局配置。
扩展路由统一不带 /api 前缀——内核分发时已剥离。

流式输出（stream=true，默认开）：LLM 逐 chunk 返回，思考增量在
delta.reasoning_content、正文在 delta.content、工具调用按 index 分片。
后端把累积文本写进 job，前端轮询逐字渲染；思考过程单独成区展示。
关掉 stream 走原来的非流式路径，行为不变。
"""

import os
import re
import inspect
import json
import time
import uuid
import threading
from datetime import datetime, timezone, timedelta

import requests

from . import providers as providersmod

DEFAULT_SCRIPT_DIR = ""                # 默认脚本目录（空=运行时取根下第一个可写卷的 /scripts）
MAX_TURNS = 6                          # agent loop 最大轮数，防 read_doc 死循环
CONFIG_KEY = "config"                  # ctx.kv 里存配置的键
SESSIONS_KEY = "sessions"              # ctx.kv 里存多会话的键：{sid: session}
SCHEMAS_KEY = "model_schemas"          # ctx.kv 里存各模型 schema 的键：{mid: {input, fetched_at,...}}
SCHEMA_TTL = 30 * 24 * 3600            # schema 缓存有效期（秒），过期后启动补拉
SCHEMA_URL = "https://developers.cloudflare.com/workers-ai/models/%s/sync-input.json"
LLM_CONNECT_TIMEOUT = 10               # 连接超时（秒）
LLM_READ_TIMEOUT = 120                 # 读取超时（秒）；Qwen3 带 tools+schema 常超 30s
LLM_MAX_RETRIES = 1                    # 仅对读超时重试（网络抖动），其他错误不重试
_jobs = {}                             # job_id -> {state, ...}，进程内；新对话不清理也无害

# 默认系统提示词：只有输出契约，不含任何环境/库/时限/目录/savefig 约定。
# 这些是执行层与用户自己的事，模型不该知道——全部由用户在设置里自行增补。
DEFAULT_SYSTEM_PROMPT = "返回 JSON：{message, scripts:[{name, content}]}。只给脚本文件名和源码。"

# 文档约定目录：用户在 vfs 里放 .md，通过设置勾选哪些暴露给模型。
# 与应用扩展数据隔离，不写死进提示词——模型只见到清单里的文件名。
DOCS_REL = "/ai-assistant/docs"        # 文档建议目录（相对某个卷根；卷名运行时动态取）

DEFAULTS = {
    "provider": "cloudflare",              # 默认 Cloudflare 原生；openai=OpenAI 兼容
    "base_url": "https://api.siliconflow.cn/v1",
    "cf_account_id": "",                   # Cloudflare Account ID，用户在设置面板填，不进代码
    "api_key": "",
    "model": "@cf/zai-org/glm-4.7-flash",
    "max_tokens": "4096",                  # 原生 /ai/run 默认 256 会截断脚本，统一给足
    "thinking_level": "off",       # 统一思考档位：off / default / low / medium / high
    "strict_tools": "true",
    "stream": "true",
    "history_turns": "6",                  # 历史窗口：旧轮按 N 轮成块折叠成摘要，块内追加
    # 文档内嵌模式：开=勾选文档的全文拼进 system；关=只给清单，模型用 read_doc 按需读。
    "embed_docs": "true",
    "system_prompt": DEFAULT_SYSTEM_PROMPT,  # 用户可整体编辑；默认只有输出契约
    "script_dir": DEFAULT_SCRIPT_DIR,
    "custom_models": [],     # 用户新增的模型 [{id,label,provider,tags,price_in,price_out}]
    "model_overrides": {},   # 内置模型被编辑后的覆盖值，按 id 存
    "model_deleted": [],     # 用户从列表里删掉的内置模型 id
    "model_gen": {},         # 模型级生成参数：{模型id: {字段: 值}}（schema 字段 + 特殊项）
}

# 历史窗口的轮数边界：太小会丢上下文，太大省不下 token
HISTORY_TURNS_MIN = 2
HISTORY_TURNS_MAX = 50


def _log(ctx, msg):
    try:
        ctx.log.info(msg)
    except Exception:
        pass


def _add_usage(job, u):
    """记录一轮 LLM 调用的用量：追加到每轮明细，并累加进 job["usage"] 总计。"""
    if not u:
        return
    rounds = job.setdefault("usage_rounds", [])
    rounds.append({
        "prompt_tokens": int(u.get("prompt_tokens", 0)),
        "completion_tokens": int(u.get("completion_tokens", 0)),
        "total_tokens": int(u.get("total_tokens", 0)),
        "cached_tokens": int(u.get("cached_tokens", 0)),
        "neurons": round(float(u.get("neurons") or 0), 4),
    })
    acc = job.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0,
                               "total_tokens": 0, "cached_tokens": 0, "neurons": 0.0}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens"):
        acc[k] = int(acc.get(k, 0)) + int(u.get(k, 0))
    acc["neurons"] = round(float(acc.get("neurons") or 0)
                           + float(u.get("neurons") or 0), 4)
    job["usage"] = acc


# ---------------------------------------------------------------- 用量统计
# Workers AI 免费额度：每日 10K neurons，UTC 0 点重置（北京时间 08:00）。
# 直接查 Cloudflare GraphQL Analytics，不本地记账。
DAILY_NEURONS_QUOTA = 10000
USAGE_DAYS = 7
CF_GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"


def _usage_aggregate(groups, now):
    """把 GraphQL 按 (UTC日期, 模型) 的分组聚合为今日 + 近 7 天视图。"""
    by_day = {}
    for g in (groups or []):
        dims = g.get("dimensions") or {}
        day = str(dims.get("date") or "")
        if not day:
            continue
        s = g.get("sum") or {}
        row = by_day.setdefault(day, {
            "neurons": 0.0, "calls": 0, "input_tokens": 0,
            "output_tokens": 0, "models": [],
        })
        neurons = float(s.get("totalNeurons") or 0)
        calls = int(g.get("count") or 0)
        row["neurons"] += neurons
        row["calls"] += calls
        row["input_tokens"] += int(s.get("totalInputTokens") or 0)
        row["output_tokens"] += int(s.get("totalOutputTokens") or 0)
        row["models"].append({
            "model": str(dims.get("modelId") or ""),
            "neurons": round(neurons, 4),
            "calls": calls,
        })

    today = now.strftime("%Y-%m-%d")
    cur = by_day.get(today) or {
        "neurons": 0.0, "calls": 0, "input_tokens": 0,
        "output_tokens": 0, "models": [],
    }
    used = round(cur["neurons"], 4)
    quota = DAILY_NEURONS_QUOTA
    pct = round(used / quota * 100, 1) if quota else 0.0
    reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    days = []
    for i in range(USAGE_DAYS):
        d = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        r = by_day.get(d) or {}
        days.append({
            "date": d,
            "neurons": round(float(r.get("neurons") or 0), 4),
            "calls": int(r.get("calls") or 0),
            "input_tokens": int(r.get("input_tokens") or 0),
            "output_tokens": int(r.get("output_tokens") or 0),
        })

    return {
        "ok": True,
        "quota": quota,
        "today": today,
        "used": used,
        "remain": round(max(0.0, quota - used), 4),
        "pct": pct,
        "calls": int(cur["calls"]),
        "input_tokens": int(cur["input_tokens"]),
        "output_tokens": int(cur["output_tokens"]),
        "by_model": sorted(cur["models"], key=lambda m: m["neurons"], reverse=True),
        "reset_utc": reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reset_local": reset.astimezone().strftime("%H:%M"),
        "days": days,
    }


_USAGE_QUERY = """query($acct: String!, $start: String!, $end: String!) {
  viewer {
    accounts(filter: {accountTag: $acct}) {
      aiInferenceAdaptiveGroups(
        limit: 1000
        filter: {datetime_geq: $start, datetime_leq: $end}
        orderBy: [date_ASC]
      ) {
        count
        sum { totalNeurons totalInputTokens totalOutputTokens }
        dimensions { date modelId }
      }
    }
  }
}"""


def _usage_stats(ctx):
    """查 Cloudflare GraphQL 拿 Workers AI 真实用量（UTC 日聚合）。"""
    cfg = _conf(ctx)
    if cfg["provider"] != "cloudflare":
        return {"ok": False, "error": "当前主用账户不是 Cloudflare Workers AI"}
    account = str(cfg.get("cf_account_id") or "").strip()
    token = str(cfg.get("api_key") or "").strip()
    if not account or not token:
        return {"ok": False, "error": "未配置 Cloudflare Account ID 或 API Token"}
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=USAGE_DAYS - 1)).strftime("%Y-%m-%dT00:00:00Z")
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        resp = requests.post(
            CF_GRAPHQL_URL,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json={"query": _USAGE_QUERY,
                  "variables": {"acct": account, "start": start, "end": end}},
            timeout=(LLM_CONNECT_TIMEOUT, 30),
        )
        data = resp.json()
    except Exception as e:
        return {"ok": False, "error": "查询用量失败：%s" % e}
    if data.get("errors"):
        err = data["errors"][0]
        msg = err.get("message", "unknown error") if isinstance(err, dict) else str(err)
        if "not authorized" in str(msg).lower():
            msg = "Token 缺少 Account Analytics: Read 权限"
        return {"ok": False, "error": "查询用量失败：%s" % msg}
    try:
        groups = data["data"]["viewer"]["accounts"][0]["aiInferenceAdaptiveGroups"] or []
    except Exception:
        return {"ok": False, "error": "用量响应格式异常"}
    return _usage_aggregate(groups, now)


def _brief(value, limit=300):
    """把任意值压成一行短文本，给前端过程轨迹展示用；不进 history。"""
    try:
        if isinstance(value, str):
            s = value
        else:
            s = json.dumps(value, ensure_ascii=False)
    except Exception:
        s = repr(value)
    s = " ".join(s.split())
    return s[:limit] + ("…" if len(s) > limit else "")


def _compact_history(messages):
    """把 messages 转成存盘的 history：tool 结果里的文档原文压成一行摘要。

    当前 agent loop 内的 messages 保持完整（模型本任务要读原文才能写脚本）；
    本函数只在 job 结束、写入会话 history 时调用。read_doc 返回整篇文档是
    历史膨胀主因——模型读完只为写脚本，脚本落地后原文没有保留价值，留个
    "读了哪份/多少行"的摘要即可。下次请求回放 history 时就不重发原文了。

    只动 tool 消息的 content 文本，不改 role / tool_call_id / 消息顺序，
    assistant.tool_calls 与 tool response 的配对关系完全不变。
    """
    out = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "tool":
            out.append(m)
            continue
        raw = m.get("content")
        try:
            res = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            res = None
        # 只压带 content 字段的结果（即 read_doc 的文档正文）；
        # write_file 的 {ok,path,bytes} 本来就小，原样留。
        if isinstance(res, dict) and isinstance(res.get("content"), str):
            lines = res["content"].splitlines()
            brief = {
                "ok": res.get("ok", True),
                "path": res.get("path", ""),
                "total_lines": res.get("total_lines", len(lines)),
                "offset": res.get("offset", 0),
                "read_lines": len(lines),
                "note": "文档正文已省略（读完用于生成脚本，原文不保留）",
            }
            compact = dict(m)
            compact["content"] = json.dumps(brief, ensure_ascii=False)
            out.append(compact)
        else:
            out.append(m)
    return out


def _history_turns(history):
    """把 history 按 user 消息切成轮：每轮 = 一个 user + 其后所有 assistant/tool，
    直到下一个 user。返回轮列表（每轮是消息 dict 的列表）。"""
    turns = []
    current = []
    for m in history:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "user" and current:
            turns.append(current)
            current = [m]
        else:
            current.append(m)
    if current:
        turns.append(current)
    return turns


def _turn_brief(turn):
    """把一轮压成一行摘要文本（纯字符串拼接，不调用大模型，零 token 成本）。"""
    q = ""
    answer = ""
    scripts = []
    for m in turn:
        role = m.get("role")
        if role == "user" and not q:
            q = _brief(m.get("content") or "", 80)
        elif role == "assistant":
            content = m.get("content") or ""
            # 助手的规范响应是 {"message":..., "scripts":[...]}，尽量取 message 与脚本名
            try:
                obj = json.loads(content)
                if isinstance(obj, dict):
                    answer = _brief(obj.get("message") or "", 80)
                    for s in (obj.get("scripts") or []):
                        if isinstance(s, dict) and s.get("name"):
                            scripts.append(str(s["name"]))
            except Exception:
                answer = _brief(content, 80)
    parts = ["用户：%s" % (q or "(空)")]
    if answer:
        parts.append("助手：%s" % answer)
    if scripts:
        parts.append("脚本：%s" % ", ".join(scripts[:6]))
    return "；".join(parts)


def _window_history(history, keep):
    """历史窗口：旧轮按 keep 的整数倍成块折叠，不再每轮重算滑动摘要。

    每轮重算摘要会让 messages 开头的变化导致整段对话前缀失效（Workers AI
    前缀缓存按 token 精确匹配开头）。这里只在跨过块边界时折叠一次，块内
    其余轮次只把新对话追加在尾部，前缀逐轮保持不变，缓存可命中。

    与第一层正交：第一层 _compact_history 在存盘时去掉文档原文；本函数在
    拼 messages 时按轮裁剪，两者都不额外调用大模型，纯规则处理。

    摘要用一条 user 消息承载并明确标注"非当前提问"，避免模型误当成新指令。
    """
    turns = _history_turns(history)
    if not turns:
        return history
    keep = max(1, int(keep))
    folded = ((len(turns) - keep) // keep) * keep
    if folded <= 0:
        return history
    old = turns[:folded]
    recent = turns[folded:]
    lines = [_turn_brief(t) for t in old]
    summary = ("[以下是此前 %d 轮对话的摘要，仅供了解上下文，不是当前提问]\n" % len(old)
               + "\n".join("%d. %s" % (i + 1, line) for i, line in enumerate(lines)))
    result = [{"role": "user", "content": summary}]
    for turn in recent:
        result.extend(turn)
    return result


# ---------------------------------------------------------------- 配置
def _load_raw(ctx):
    """从 ctx.kv 读用户配置（dict）；缺失/异常一律回空 dict，由 _conf 补默认值。"""
    try:
        cfg = ctx.kv.get(CONFIG_KEY, {}) or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _first_writable_volume(ctx):
    """根下第一个可写卷的绝对路径；卷名是动态的，不能写死。"""
    try:
        for it in ctx.vfs.list("/") or []:
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            root = "/" + name
            try:
                if ctx.vfs.is_writable(root):
                    return root
            except Exception:
                continue
    except Exception:
        pass
    return ""


def _default_script_dir(ctx):
    vol = _first_writable_volume(ctx)
    return (vol + "/scripts") if vol else ""


def _docs_dir(ctx):
    vol = _first_writable_volume(ctx)
    return (vol + DOCS_REL) if vol else ""


def _script_dir(ctx):
    """脚本目录：vfs 虚拟绝对路径；未配置时取根下第一个可写卷的 /scripts。"""
    raw = _load_raw(ctx)
    return _norm_script_dir(raw.get("script_dir")) or _default_script_dir(ctx)


def _norm_provider(value):
    """provider 归一：未知值回退默认值，避免旧配置/手填错值打挂 agent loop 或前端下拉。"""
    s = str(value or DEFAULTS["provider"]).lower().strip()
    return s if s in ("openai", "cloudflare") else DEFAULTS["provider"]


def _norm_account(raw_acc):
    """归一一条账户配置：id/name/provider + 按 provider 保留凭据字段。"""
    a = raw_acc if isinstance(raw_acc, dict) else {}
    provider = _norm_provider(a.get("provider"))
    return {
        "id": str(a.get("id") or "").strip(),
        "name": str(a.get("name") or "").strip() or "未命名账户",
        "provider": provider,
        "account_id": str(a.get("account_id") or "").strip(),
        "base_url": str(a.get("base_url") or "").strip().rstrip("/"),
        "api_key": str(a.get("api_key") or "").strip(),
    }


def _norm_model_id(value):
    """模型 id：允许 @ / . - _ 字母数字，限长，挡住空白与控制字符。"""
    v = str(value or "").strip()
    if not v or len(v) > 160 or any(ord(c) < 33 for c in v):
        return ""
    if any(c not in
           "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@./-_" for c in v):
        return ""
    return v


def _norm_model_list(value):
    out = []
    for item in (value if isinstance(value, list) else [])[:100]:
        v = str(item or "").strip()
        if v and v not in out:
            out.append(v[:160])
    return out


def _norm_tags(value):
    if isinstance(value, list):
        parts = [str(x) for x in value[:12]]
    else:
        parts = re.split(r"[,，\s]+", str(value or ""))
    out = []
    for x in parts:
        tag = " ".join(x.split())[:16]
        if tag and tag not in out:
            out.append(tag)
    return out[:8]


def _norm_price(value):
    if value in (None, ""):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return round(n, 6) if n >= 0 else None


def _norm_custom_models(value):
    out = []
    for item in (value if isinstance(value, list) else [])[:100]:
        row = item if isinstance(item, dict) else {}
        mid = _norm_model_id(row.get("id"))
        if not mid:
            continue
        provider = str(row.get("provider") or "cloudflare").strip().lower()
        if provider not in ("cloudflare", "openai"):
            provider = "cloudflare"
        out.append({
            "id": mid,
            "label": " ".join(str(row.get("label") or mid).split())[:48],
            "provider": provider,
            "tags": _norm_tags(row.get("tags")),
            "price_in": _norm_price(row.get("price_in")),
            "price_out": _norm_price(row.get("price_out")),
        })
    return out


def _norm_model_overrides(value):
    out = {}
    raw = value if isinstance(value, dict) else {}
    for key, item in list(raw.items())[:100]:
        mid = _norm_model_id(key)
        if not mid or not isinstance(item, dict):
            continue
        out[mid] = {
            "label": " ".join(str(item.get("label") or mid).split())[:48],
            "tags": _norm_tags(item.get("tags")),
            "price_in": _norm_price(item.get("price_in")),
            "price_out": _norm_price(item.get("price_out")),
        }
    return out


def _norm_model_gen(value):
    """模型级生成参数：{模型id: {字段: 标量/字符串数组}}；非法项直接丢弃。"""
    out = {}
    raw = value if isinstance(value, dict) else {}
    for key, item in list(raw.items())[:200]:
        mid = _norm_model_id(key)
        if not mid or not isinstance(item, dict):
            continue
        row = {}
        for k, v in list(item.items())[:100]:
            fk = str(k or "").strip()[:100]
            if not fk or any(ord(c) < 32 for c in fk):
                continue
            if isinstance(v, bool):
                row[fk] = v
            elif isinstance(v, (int, float)):
                row[fk] = v
            elif isinstance(v, str):
                row[fk] = v[:2000]
            elif isinstance(v, list):
                arr = [str(x)[:120] for x in v[:8] if str(x) != ""]
                if arr:
                    row[fk] = arr
        if row:
            out[mid] = row
    return out


def _schema_slug(model_id):
    """Cloudflare 模型 id → 文档路径 slug（id 最后一段）；非 @cf 模型返回空。"""
    mid = str(model_id or "").strip()
    if not mid.startswith("@cf/"):
        return ""
    return mid.rsplit("/", 1)[-1]


def _schema_cache(ctx):
    try:
        d = ctx.kv.get(SCHEMAS_KEY, {}) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _schema_cache_set(ctx, cache):
    try:
        ctx.kv.set(SCHEMAS_KEY, cache)
        return True
    except Exception as e:
        _log(ctx, "保存模型 schema 失败：%s" % e)
        return False


def _fetch_model_schema(model_id, timeout=20):
    """下载一个模型的 sync-input schema（静态文档，不消耗推理额度）。"""
    slug = _schema_slug(model_id)
    if not slug:
        return {"error": "仅 Cloudflare 模型支持 schema"}
    try:
        r = requests.get(SCHEMA_URL % slug, timeout=timeout)
        if r.status_code != 200:
            return {"error": "HTTP %d" % r.status_code}
        data = r.json()
        if not isinstance(data, dict):
            return {"error": "schema 格式异常"}
        return {"input": data, "error": None}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def _ensure_model_schema(ctx, model_id, force=False):
    """确保某个模型的 schema 已缓存且未过期；按需下载。"""
    mid = _norm_model_id(model_id)
    if not mid:
        return {}
    cache = _schema_cache(ctx)
    rec = cache.get(mid) if isinstance(cache.get(mid), dict) else {}
    now = time.time()
    fresh = bool(rec.get("input")
                 and (now - float(rec.get("fetched_at") or 0)) < SCHEMA_TTL)
    if fresh and not force:
        return rec
    slug = _schema_slug(mid)
    if not slug:
        return rec
    fetched = _fetch_model_schema(mid)
    old_input = rec.get("input")
    merged = {
        "slug": slug,
        "fetched_at": now,
        "input": fetched.get("input") or old_input,
        "error": fetched.get("error"),
    }
    cache[mid] = merged
    _schema_cache_set(ctx, cache)
    return merged


def _neuron_rate(price):
    """Workers AI 换算：USD/M ÷ 11 = neurons/token。"""
    return round(price / 11.0, 6) if price else None


def _public_models(raw):
    """最终展示给前端的模型列表：内置 + 用户编辑/新增 - 用户删除。"""
    deleted = set(_norm_model_list(raw.get("model_deleted")))
    overrides = _norm_model_overrides(raw.get("model_overrides"))
    customs = _norm_custom_models(raw.get("custom_models"))
    out = []
    seen = set()
    for p in providersmod.all_providers():
        for m in (p.get("models") or []):
            mid = m.get("id")
            if not mid or mid in deleted or mid in seen:
                continue
            seen.add(mid)
            row = {
                "id": mid,
                "label": str(m.get("label") or mid),
                "provider": p.get("key", ""),
                "tags": list(m.get("tags") or []),
                "price_in": m.get("price_in"),
                "price_out": m.get("price_out"),
                "builtin": True,
            }
            if mid in overrides:
                row.update(overrides[mid])
            row["neurons_in"] = _neuron_rate(row.get("price_in"))
            row["neurons_out"] = _neuron_rate(row.get("price_out"))
            out.append(row)
    for c in customs:
        if c["id"] in seen or c["id"] in deleted:
            continue
        row = dict(c)
        row["builtin"] = False
        row["neurons_in"] = _neuron_rate(row.get("price_in"))
        row["neurons_out"] = _neuron_rate(row.get("price_out"))
        out.append(row)
    return out


def _accounts_all(raw):
    """读账户列表 [{...}]，任何异常/坏数据都回空列表。"""
    accs = raw.get("accounts")
    if not isinstance(accs, list):
        return []
    return [x for x in (_norm_account(a) for a in accs) if x["id"]]


def _account_active(raw):
    """取主用账户；id 失效则回退第一条；都没有返回 None。"""
    accs = _accounts_all(raw)
    if not accs:
        return None
    active = str(raw.get("active_account") or "").strip()
    for a in accs:
        if a["id"] == active:
            return a
    return accs[0]


def _norm_pos_int(value, default):
    """正整数配置：非法/缺省回退 default。"""
    try:
        n = int(str(value).strip())
        return n if n > 0 else default
    except Exception:
        return default


def _norm_script_dir(value):
    """只接受 / 开头的绝对路径、无 .. 段、无控制字符、非根；否则返回空串。"""
    s = str(value or "").strip()
    if not s.startswith("/") or s == "/":
        return ""
    if ".." in s or "\\" in s or any(ord(c) < 32 for c in s):
        return ""
    return s.rstrip("/") or ""


def _norm_doc_files(value):
    """勾选暴露给模型的文档路径列表：vfs 绝对路径、.md、无 ..、去重、限长。"""
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:50]:
        s = str(item or "").strip()
        if not s.startswith("/") or not s.endswith(".md") or ".." in s or "\\" in s:
            continue
        if any(ord(c) < 32 for c in s) or len(s) > 400:
            continue
        if s not in out:
            out.append(s)
    return out


def _doc_basename(vpath):
    """文档暴露给模型时用的文件名（basename）。添加时校验唯一，避免撞名。"""
    return vpath.rstrip("/").rsplit("/", 1)[-1]


def _browse_path(value):
    """目录浏览路径归一：根 / 合法；其余要求 / 开头、无 ..、无控制字符。"""
    s = str(value or "").strip()
    if not s.startswith("/") or ".." in s or "\\" in s \
            or any(ord(c) < 32 for c in s):
        return "/"
    return s.rstrip("/") or "/"


def _parent_path(path):
    """返回上一级目录；根与根下第一级返回 /。"""
    trimmed = (path or "").rstrip("/")
    if not trimmed:
        return "/"
    parent = trimmed.rsplit("/", 1)[0] or "/"
    return parent


def _model_special(raw, model_id):
    """某模型生效的特殊开关：模型级 model_gen 优先，回退全局配置。"""
    mg = _norm_model_gen(raw.get("model_gen")).get(str(model_id or ""), {})

    def _flag(key, default_val):
        if isinstance(mg.get(key), bool):
            return mg[key]
        if mg.get(key) is not None:
            return str(mg[key]).lower() not in ("0", "false", "no", "off")
        return str(raw.get(key, default_val)).lower() not in ("0", "false", "no", "off")

    th = str(mg.get("thinking_level",
                   raw.get("thinking_level", DEFAULTS["thinking_level"])) or "off").strip().lower()
    if th not in ("off", "default", "low", "medium", "high"):
        th = "off"
    return {
        "thinking_level": th,
        "strict_tools": _flag("strict_tools", DEFAULTS["strict_tools"]),
        "embed_docs": _flag("embed_docs", DEFAULTS["embed_docs"]),
    }


def _model_caps(ctx, model):
    """模型能力：schema 探测为底，硬编码 MODEL_CAPS 作为实测覆盖。"""
    caps = {"tools": True, "response_format": True}
    schema = (_schema_cache(ctx).get(str(model or "")) or {}).get("input")
    derived = providersmod.caps_from_schema(schema)
    if derived:
        caps.update(derived)
    caps.update(providersmod.MODEL_CAPS.get(str(model or ""), {}))
    return caps


def _conf(ctx):
    raw = _load_raw(ctx)
    def g(k):
        return raw.get(k, DEFAULTS.get(k, ""))
    # 凭据与供应商优先取主用账户；无账户时回退旧顶层字段（兼容未建账户的情况）。
    acc = _account_active(raw) or {}
    provider = _norm_provider(acc.get("provider") or g("provider"))
    base_url = (acc.get("base_url") or g("base_url") or DEFAULTS["base_url"]).rstrip("/")
    account_id = acc.get("account_id") or str(g("cf_account_id") or "").strip()
    api_key = acc.get("api_key") or g("api_key") or ""
    model = g("model") or DEFAULTS["model"]
    model_gen = _norm_model_gen(raw.get("model_gen"))
    mg = model_gen.get(model, {})
    special = _model_special(raw, model)
    return {
        "provider": provider,
        "base_url": base_url,
        "cf_account_id": account_id,
        "api_key": api_key,
        "model": model,
        "max_tokens": _norm_pos_int(g("max_tokens"), 4096),
        # 思考开关：模型级 thinking_level 优先，回退全局。
        "thinking_level": special["thinking_level"],
        # 工具结构化输出：strict=true 时服务端按 schema 强约束 tool 参数。
        "strict_tools": special["strict_tools"],
        # 流式输出：开=逐 chunk 渲染思考/正文；关=等非流式完整响应。
        "stream": str(g("stream") or "true").lower() not in ("0", "false", "no", "off"),
        # 历史窗口轮数：旧轮按 N 轮成块折叠摘要，块内新轮追加在尾部以保持前缀稳定。
        # clamp 到 2~50，防止填 0/负数把上下文清空或填超大省不下 token。
        "history_turns": min(HISTORY_TURNS_MAX, max(
            HISTORY_TURNS_MIN, _norm_pos_int(g("history_turns"), int(DEFAULTS["history_turns"])))),
        # 文档内嵌模式：模型级优先，回退全局。
        "embed_docs": special["embed_docs"],
        # 系统提示词：用户整体可编辑，默认只有输出契约。
        "system_prompt": str(g("system_prompt") or DEFAULT_SYSTEM_PROMPT),
        # 勾选暴露给模型的 vfs 文档路径（文档管理页维护）。
        "doc_files": _norm_doc_files(raw.get("doc_files")),
        "custom_models": _norm_custom_models(raw.get("custom_models")),
        "model_overrides": _norm_model_overrides(raw.get("model_overrides")),
        "model_deleted": _norm_model_list(raw.get("model_deleted")),
        "model_gen_current": mg,
        # 脚本落盘的 vfs 目录；非法值在 _script_dir 里回退默认
        "script_dir": _script_dir(ctx),
    }


def _public_config(ctx):
    """给前端回显：api_key 只回是否已配置，不回明文。"""
    raw = _load_raw(ctx)
    acc = _account_active(raw) or {}
    # 账户列表脱敏：不回 api_key 明文，只回 has_api_key
    accounts = []
    for a in _accounts_all(raw):
        accounts.append({
            "id": a["id"], "name": a["name"], "provider": a["provider"],
            "account_id": a["account_id"], "base_url": a["base_url"],
            "has_api_key": bool(a["api_key"]),
        })
    active = _account_active(raw)
    return {
        "provider": _norm_provider(acc.get("provider") or raw.get("provider")),
        "providers": providersmod.all_providers(),
        "models": _public_models(raw),
        "accounts": accounts,
        "active_account": (active or {}).get("id", ""),
        # 当前生效账户的字段（前端回显用，凭据仍脱敏）
        "base_url": acc.get("base_url") or raw.get("base_url", DEFAULTS["base_url"]),
        "cf_account_id": acc.get("account_id") or raw.get("cf_account_id", DEFAULTS["cf_account_id"]),
        "model": raw.get("model", DEFAULTS["model"]),
        "max_tokens": str(raw.get("max_tokens", DEFAULTS["max_tokens"])),
        "thinking_level": str(raw.get("thinking_level", DEFAULTS["thinking_level"])),
        "strict_tools": str(raw.get("strict_tools", DEFAULTS["strict_tools"])),
        "stream": str(raw.get("stream", DEFAULTS["stream"])),
        "history_turns": str(raw.get("history_turns", DEFAULTS["history_turns"])),
        "embed_docs": str(raw.get("embed_docs", DEFAULTS["embed_docs"])),
        "system_prompt": str(raw.get("system_prompt", DEFAULT_SYSTEM_PROMPT)),
        "doc_files": _norm_doc_files(raw.get("doc_files")),
        "custom_models": _norm_custom_models(raw.get("custom_models")),
        "model_overrides": _norm_model_overrides(raw.get("model_overrides")),
        "model_deleted": _norm_model_list(raw.get("model_deleted")),
        "model_gen": _norm_model_gen(raw.get("model_gen")),
        "script_dir": _script_dir(ctx),
        "has_api_key": bool(acc.get("api_key") or raw.get("api_key")),
    }


def _save_config(ctx, data):
    """合并保存用户配置到 ctx.kv。

    api_key 属敏感字段：账户里留空表示「不改动」，按 id 沿用旧值，避免回显抹掉已存 key。
    """
    raw = _load_raw(ctx)
    for k in ("model", "max_tokens", "thinking_level",
              "strict_tools", "stream", "history_turns", "embed_docs"):
        if data.get(k) is not None:
            raw[k] = str(data[k])
    if data.get("system_prompt") is not None:
        raw["system_prompt"] = str(data["system_prompt"])
    if data.get("custom_models") is not None:
        raw["custom_models"] = _norm_custom_models(data["custom_models"])
    if data.get("model_overrides") is not None:
        raw["model_overrides"] = _norm_model_overrides(data["model_overrides"])
    if data.get("model_deleted") is not None:
        raw["model_deleted"] = _norm_model_list(data["model_deleted"])
    if data.get("model_gen") is not None:
        raw["model_gen"] = _norm_model_gen(data["model_gen"])
    if data.get("doc_files") is not None:
        raw["doc_files"] = _norm_doc_files(data["doc_files"])
    if data.get("script_dir") is not None:
        norm = _norm_script_dir(data["script_dir"])
        raw["script_dir"] = norm or DEFAULT_SCRIPT_DIR

    # 账户列表：整体替换，但 api_key 留空的条目沿用旧值（脱敏回显后前端不会回传明文）。
    if isinstance(data.get("accounts"), list):
        old_keys = {a["id"]: a["api_key"] for a in _accounts_all(raw) if a["api_key"]}
        new_accounts = []
        for item in data["accounts"]:
            a = _norm_account(item)
            if a["api_key"]:
                a["api_key"] = str(a["api_key"])
            elif a["id"] in old_keys:
                a["api_key"] = old_keys[a["id"]]
            if a["id"] and a["api_key"]:   # 无 id 或无凭据的账户不落盘
                new_accounts.append(a)
        raw["accounts"] = new_accounts
        # 主用 id 必须在列表里，否则落到第一条
        active = str(data.get("active_account") or "").strip()
        if not any(a["id"] == active for a in new_accounts):
            active = new_accounts[0]["id"] if new_accounts else ""
        raw["active_account"] = active

    # 旧顶层凭据：仅当显式传非空才覆盖，保留作无账户时的兜底
    for k in ("provider", "base_url", "cf_account_id"):
        if data.get(k) is not None:
            raw[k] = str(data[k])
    if data.get("api_key"):
        raw["api_key"] = str(data["api_key"])
    ctx.kv.set(CONFIG_KEY, raw)
    return _public_config(ctx)


# ---------------------------------------------------------------- 多会话
def _sessions_all(ctx):
    """读全部会话 {sid: {...}}；任何异常都回空 dict，不让坏数据拖垮扩展。"""
    try:
        d = ctx.kv.get(SESSIONS_KEY, {}) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _sessions_save(ctx, sessions):
    try:
        ctx.kv.set(SESSIONS_KEY, sessions)
        return True
    except Exception as e:
        _log(ctx, "保存会话失败：%s" % e)
        return False


def _session_title(text, fallback="新对话"):
    """用首条用户消息做标题，单行截断到 24 字。"""
    one = " ".join(str(text or "").split())
    return (one[:24] + ("…" if len(one) > 24 else "")) if one else fallback


def _session_make(sessions, title="新对话", history=None):
    sid = uuid.uuid4().hex
    now = time.time()
    sessions[sid] = {
        "id": sid, "title": title, "history": history or [],
        "created": now, "updated": now,
    }
    return sid, sessions[sid]


def _session_summary(s):
    history = s.get("history") or []
    turns = sum(1 for m in history if isinstance(m, dict) and m.get("role") == "user")
    return {"id": s.get("id"), "title": s.get("title", "新对话"),
            "updated": s.get("updated", 0), "turns": turns}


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
def _doc_index(ctx):
    """返回勾选暴露的文档 [{name, path, lines}]；只列真实存在的 .md。

    name 是 basename，暴露给模型；path 是 vfs 绝对路径，读取时用。严格按
    cfg.doc_files 白名单，模型碰不到未勾选的文件。读取失败的文件跳过。
    """
    cfg = _conf(ctx)
    out = []
    for vpath in cfg["doc_files"]:
        try:
            if not ctx.vfs.is_file(vpath):
                continue
            text = ctx.vfs.read_text(vpath)
        except Exception:
            continue
        out.append({
            "name": _doc_basename(vpath),
            "path": vpath,
            "lines": len(text.splitlines()),
        })
    return out


def _tool_read_doc(ctx, args):
    """读一份勾选暴露的 vfs 文档；path 用文件名（basename）匹配白名单。"""
    name = str(args.get("path") or "").strip()
    # 只接受纯文件名，挡住路径穿越
    if not name.endswith(".md") or "/" in name or ".." in name:
        return {"ok": False, "error": "path must be a document filename (.md)"}
    match = None
    for doc in _doc_index(ctx):
        if doc["name"] == name:
            match = doc
            break
    if match is None:
        return {"ok": False, "error": "document not exposed: %s" % name}
    try:
        text = ctx.vfs.read_text(match["path"])
    except Exception as e:
        return {"ok": False, "error": "read failed: %s" % e}
    offset = max(0, int(args.get("offset") or 0))
    limit = min(2000, max(1, int(args.get("limit") or 400)))
    lines = text.splitlines()
    chunk = "\n".join(lines[offset:offset + limit])
    return {"ok": True, "path": name, "total_lines": len(lines),
            "offset": offset, "content": chunk}


def _tool_write_file(ctx, args):
    name = args.get("name", "")
    content = args.get("content", "")
    if not name or not name.endswith(".py"):
        return {"ok": False, "error": "name must end with .py"}
    if ".." in name or "/" in name:
        return {"ok": False, "error": "name must be a bare filename, no path separators"}
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    vpath = "%s/%s" % (_script_dir(ctx), safe)
    try:
        ctx.vfs.write_text(vpath, content)
    except Exception as e:
        return {"ok": False, "error": "write failed: %s" % e}
    return {"ok": True, "path": vpath, "bytes": len(content.encode("utf-8"))}


def _build_tools(strict, script_dir=DEFAULT_SCRIPT_DIR):
    """构造 tools 定义。strict=True 时按结构化输出子集改写 schema：
    每个 object 需 additionalProperties=false，且所有字段都进 required
    （可选字段用 ``["type", "null"]`` 表达），并在 function 上带 strict 标志。"""
    if strict:
        read_params = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "文档文件名（系统提示词里的可用文档清单中列出）"},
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
                "path": {"type": "string", "description": "文档文件名（系统提示词里的可用文档清单中列出）"},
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
                "description": "读取用户暴露的参考文档全文。path 用系统提示词「可用文档」清单里列出的文件名。需要某个文档细节时调用；普通寒暄不要调。",
                "parameters": read_params,
                **({"strict": True} if strict else {}),
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "保存一份 Python 脚本（name 文件名 + content 源码）。通常直接用最终 JSON 的 scripts 交付即可，本工具仅按需使用。",
                "parameters": write_params,
                **({"strict": True} if strict else {}),
            },
        },
    ]


def _service_section(ctx):
    """用通信拓扑动态生成当前可用服务清单（SOME/IP-SD 式：谁上线谁出现）。

    运行时 ctx.list_services() 拿当前真实注册的服务，ctx.use() 取对象后
    inspect 反射每个方法的签名。没装/没启用的扩展不在表里，模型看不到，
    不会写出调用不存在服务的脚本。零静态文档、零版本号依赖。

    反射只拿得到方法名/参数名/默认值，拿不到参数类型与说明（那在源码注释里）；
    对写 Python 调用代码足够。任何环节异常都返回空串，不影响主 prompt。
    """
    try:
        rows = ctx.list_services() or []
    except Exception:
        return ""
    lines = []
    for row in rows:
        name = row.get("name") if isinstance(row, dict) else None
        methods = row.get("methods") or [] if isinstance(row, dict) else []
        if not name or not methods:
            continue
        sigs = []
        try:
            obj = ctx.use(name)
        except Exception:
            continue
        for meth in methods:
            try:
                fn = obj[meth] if isinstance(obj, dict) else getattr(obj, meth, None)
                sig = str(inspect.signature(fn)) if callable(fn) else "()"
            except Exception:
                sig = "(?)"
            sigs.append("%s%s" % (meth, sig))
        lines.append("- ctx.use(\"%s\"): %s" % (name, "；".join(sigs)))
    if not lines:
        return ""
    return "\n当前可用服务（脚本里按需 ctx.use 调用，方法签名如下）：\n" + "\n".join(lines)


def _doc_section(ctx, embed=False):
    """文档清单 + 可选全文。清单列 basename 与行数；内嵌模式再附全文。

    只来自用户勾选的 vfs 文档，扩展不预设任何文档内容。全文读取失败的文件
    在 _doc_index 阶段已跳过，这里再兜一层，不让单个坏文件拖垮 prompt。
    """
    docs = _doc_index(ctx)
    if not docs:
        return ""
    lines = "\n可用参考文档（需要全文时用 read_doc({path:文件名}) 读取）：\n"
    lines += "\n".join("- %s（%d 行）" % (d["name"], d["lines"]) for d in docs)
    if embed:
        lines += "\n\n参考文档全文：\n"
        for d in docs:
            try:
                text = ctx.vfs.read_text(d["path"])
            except Exception:
                continue
            lines += "\n===== %s =====\n%s\n" % (d["name"], text)
    return lines


def _system_prompt(ctx, cfg):
    """组装 system：用户可编辑的提示词 + 动态服务清单 + 文档清单/全文。

    用户提示词是唯一"规则"来源，默认只有输出契约；环境/库/时限/目录/savefig
    一概不写——那些是执行层与用户自己的事。动态部分（能力/文档）按本次运行时
    真实状态生成，不随扩展版本过期。
    """
    parts = [cfg["system_prompt"]]
    svc = _service_section(ctx)
    if svc:
        parts.append(svc)
    docs = _doc_section(ctx, embed=cfg["embed_docs"])
    if docs:
        parts.append(docs)
    return "\n".join(parts)


# ---------------------------------------------------------------- LLM 调用
def _post_chat(ctx, cfg, body, provider):
    """调用 chat/completions；读超时给足时间并对网络抖动重试一次。

    URL / headers 由 provider 构造；失败抛带可读中文的异常（保留原始错误文本），不吞细节。
    """
    url = provider.endpoint(cfg)
    headers = provider.headers(cfg)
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


def _post_chat_stream(ctx, cfg, body, job, provider):
    """流式调用 chat/completions（SSE）。

    逐 chunk 把正文/思考增量累加进 job["content"] / job["reasoning"]，前端轮询即可逐字渲染。
    工具调用按 index 分片累积（id/name/arguments 可能分多个 chunk 到达），
    最终组装成与非流式同构的 message（经 provider 归一）返回，让 agent loop 后续逻辑不变。
    URL / headers / choices 提取 / message 归一一律走 provider。
    """
    url = provider.endpoint(cfg)
    headers = provider.headers(cfg)
    timeout = (LLM_CONNECT_TIMEOUT, LLM_READ_TIMEOUT)

    def _open():
        # requests 的 stream=True 必须同时设在请求参数上；超时只约束连接与两次读取间隔。
        for attempt in range(LLM_MAX_RETRIES + 1):
            try:
                return requests.post(url, headers=headers, json=body,
                                     stream=True, timeout=timeout)
            except requests.exceptions.Timeout as e:
                if attempt < LLM_MAX_RETRIES:
                    _log(ctx, "LLM 流式连接超时，重试 %d/%d：%s"
                         % (attempt + 1, LLM_MAX_RETRIES, e))
                    continue
                raise RuntimeError(
                    "模型响应超时（连接 %ds / 读取 %ds，已重试 %d 次）。"
                    "可稍后重试、换用更快的模型或关闭「开启思考」。原始错误：%s"
                    % (LLM_CONNECT_TIMEOUT, LLM_READ_TIMEOUT, LLM_MAX_RETRIES, e)
                )
            except requests.exceptions.RequestException as e:
                raise RuntimeError("网络请求失败：%s" % e)

    resp = _open()
    try:
        if resp.status_code != 200:
            # Cloudflare 错误体常在 JSON 里给更具体的 message，尽量带出来
            detail = resp.text[:300]
            try:
                j = resp.json()
                if j.get("errors"):
                    detail = json.dumps(j["errors"], ensure_ascii=False)[:300]
            except Exception:
                pass
            raise RuntimeError("LLM %d: %s" % (resp.status_code, detail))

        content_parts = []          # 本轮正文分片
        tool_acc = {}               # index -> {"id","name","arguments_parts"}
        turn_usage = None           # 本轮 token 用量（收尾块才带真实值）

        for raw in resp.iter_lines():
            if not raw:
                continue
            # SSE 响应 Content-Type 常不带 charset：requests 的 decode_unicode=True
            # 会退回 ISO-8859-1，把 UTF-8 中文解成 ç¨æ· 这种 mojibake。
            # 这里直接拿 bytes 按 UTF-8 手动解码，避免依赖响应头。
            if isinstance(raw, bytes):
                line = raw.decode("utf-8", "replace").strip()
            else:
                line = raw.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            # token 用量：Cloudflare 收尾块是 {"response","usage"} 无 choices，
            # 硅基流动则在带 choices 的块里；每个块都试，后到的非零值覆盖前面的零值。
            u = provider.usage(chunk)
            if u:
                turn_usage = u
            choices = provider.stream_choices(chunk)
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            # 思考过程增量：硅基流动/Qwen3 的 reasoning_content
            reasoning = delta.get("reasoning_content")
            if reasoning:
                job["reasoning"] = job.get("reasoning", "") + reasoning
            # 正文增量
            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
                job["content"] = job.get("content", "") + piece

            # 工具调用分片：按 index 累积，arguments 是逐段 JSON 片段
            for tc in (delta.get("tool_calls") or []):
                idx = tc.get("index", 0)
                acc = tool_acc.setdefault(
                    idx, {"id": "", "name": "", "args": []})
                if tc.get("id"):
                    acc["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    acc["name"] = fn["name"]
                if fn.get("arguments"):
                    acc["args"].append(fn["arguments"])
    finally:
        try:
            resp.close()
        except Exception:
            pass

    content = "".join(content_parts)
    tool_calls = []
    for idx in sorted(tool_acc):
        acc = tool_acc[idx]
        tool_calls.append({
            "id": acc["id"],
            "type": "function",
            "function": {"name": acc["name"], "arguments": "".join(acc["args"])},
        })
    _add_usage(job, turn_usage)   # 本轮用量累加（跨轮累计）
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return provider.normalize_message(msg)


# ---------------------------------------------------------------- agent loop
def _run_agent(ctx, job, user_text, history):
    """在后台线程跑。job 是 _jobs[job_id]，实时写回状态供前端轮询。"""
    try:
        cfg = _conf(ctx)
        cfg["session_id"] = str(job.get("session_id") or "")
        if not cfg["api_key"]:
            job.update(state="error", error="未配置 API Key，请到设置页填写")
            return
        provider = providersmod.get_provider(cfg["provider"])
        caps = _model_caps(ctx, cfg["model"])
        # 模型 schema（若有）用于校验/覆盖模型级字段
        schema_input = (_schema_cache(ctx).get(cfg["model"]) or {}).get("input")
        # 不支持工具调用的模型强制内嵌文档：既不发 tools，也不会陷入工具循环。
        embed = cfg["embed_docs"] or not caps.get("tools", True)
        messages = [{"role": "system", "content": _system_prompt(ctx, cfg)}]
        # 历史窗口：旧轮按块折叠成摘要，块内新轮只追加在尾部（前缀缓存友好）。
        # 传进来的 history 已在上一轮存盘时经 _compact_history 瘦身，这里再按块折叠。
        messages += _window_history(history, cfg["history_turns"])
        messages.append({"role": "user", "content": user_text})
        job["steps"] = []              # 逐轮过程轨迹：让前端能看到每轮在做什么
        recent_signatures = []         # 最近几轮工具调用签名，用于识别原地打转

        # 最终响应强制结构化契约。内嵌模式没有工具，模型直接按 schema 出 JSON；
        # 工具模式下中间轮在调 tool 不产正文，只在收尾轮出 JSON，每轮带上无妨。
        payload_extra = {}
        if caps.get("response_format", True):
            payload_extra["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "assistant_response",
                                "strict": True,
                                "schema": RESPONSE_SCHEMA},
            }

        for _turn in range(MAX_TURNS):
            # 请求体由 provider 构造：OpenAI 兼容带 model+enable_thinking，
            # Cloudflare 原生把 model 放进 URL、body 不带 model。
            # 内嵌模式不发工具：空列表让 provider 省掉 tools/tool_choice 字段，
            # 模型无法陷入工具循环，只能直接产出结构化 JSON。
            tools = [] if embed else _build_tools(cfg["strict_tools"], cfg["script_dir"])
            body = provider.build_body(cfg, messages, tools, payload_extra, cfg["stream"])
            # 模型级字段覆盖：只覆盖该模型 schema 支持的字段（不支持的不发）。
            body = providersmod.apply_model_fields(
                body, cfg.get("model_gen_current") or {}, schema_input)
            # 每轮正文单独成段：流式时清空本轮 content 缓冲，思考 reasoning 跨轮累积不清。
            job["content"] = ""
            thought_before = job.get("reasoning", "")   # 本轮新增思考增量
            if cfg["stream"]:
                msg = _post_chat_stream(ctx, cfg, body, job, provider)
            else:
                resp = _post_chat(ctx, cfg, body, provider)
                if resp.status_code != 200:
                    detail = resp.text[:200]
                    try:
                        j = resp.json()
                        if j.get("errors"):
                            detail = json.dumps(j["errors"], ensure_ascii=False)[:200]
                    except Exception:
                        pass
                    job.update(state="error", error="LLM %d: %s" % (resp.status_code, detail))
                    return
                data = resp.json()
                _add_usage(job, provider.usage(data))   # 本轮用量累加
                msg = provider.normalize_message(provider.choices(data)[0]["message"])
                # 非流式也把思考文本回填，供前端展示
                thinking = msg.get("reasoning_content")
                if thinking:
                    job["reasoning"] = job.get("reasoning", "") + thinking
                job["content"] = msg.get("content") or ""
            messages.append(msg)
            calls = msg.get("tool_calls") or []

            # 过程轨迹：本轮模型说了什么 / 想了什么 / 要调什么工具。
            # tools 的 result 在下面逐条执行后回填，前端轮询能实时看到进展。
            step = {
                "turn": len(job["steps"]) + 1,
                "text": _brief(msg.get("content") or ""),
                "thinking": _brief(job.get("reasoning", "")[len(thought_before):]),
                "tools": [],
            }
            job["steps"].append(step)

            if not calls:
                job.update(state="done", reply=msg.get("content") or "",
                           history=_compact_history(messages[1:]))  # 去掉 system，存起来做多轮
                return

            # 原地打转检测：连续多轮发出完全相同的工具调用（同一批 name+args）
            # 就是在空转烧钱，提前停掉并让用户看到"模型卡住了"，而不是耗满 MAX_TURNS。
            signature = _brief([(c.get("function") or {}).get("name", "")
                                + ":" + _brief((c.get("function") or {}).get("arguments") or "", 500)
                                for c in calls], 1200)
            recent_signatures.append(signature)
            if len(recent_signatures) >= 3 and len(set(recent_signatures[-3:])) == 1:
                step["note"] = "检测到连续 3 轮工具调用完全相同，已提前终止以免继续消耗额度"
                job.update(state="error", error=step["note"],
                           history=_compact_history(messages[1:]))
                return

            for c in calls:
                fn = c.get("function", {})
                name = fn.get("name")
                try:
                    # normalize_message 已解码双重编码；这里用共享解码器再兜一层
                    args = json.loads(providersmod.decode_args(fn.get("arguments") or "{}"))
                except Exception:
                    args = {}
                if name == "read_doc":
                    result = _tool_read_doc(ctx, args)
                elif name == "write_file":
                    result = _tool_write_file(ctx, args)
                else:
                    result = {"ok": False, "error": "unknown tool: %s" % name}
                step["tools"].append({
                    "name": name or "(空)",
                    "args": _brief(args),
                    "result": _brief(result),
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": c.get("id"),
                    "content": json.dumps(result, ensure_ascii=False),
                })
        step["note"] = "达到最大轮数（%d）仍未给出最终回复，已终止" % MAX_TURNS
        job.update(state="error", error=step["note"], history=_compact_history(messages[1:]))
    except Exception as e:
        _log(ctx, "agent error: %s" % e)
        job.update(state="error", error=str(e))


# ---------------------------------------------------------------- 模型库路由
def models_action(ctx, action="", model="", label="", tags="",
                  price_in=None, price_out=None, provider=""):
    """模型列表的增 / 改 / 删 / 使用，统一走一个入口。"""
    raw = _load_raw(ctx)
    act = str(action or "").strip().lower()
    mid = _norm_model_id(model)
    customs = _norm_custom_models(raw.get("custom_models"))
    overrides = _norm_model_overrides(raw.get("model_overrides"))
    deleted = _norm_model_list(raw.get("model_deleted"))

    if act in ("add", "update"):
        if not mid:
            return {"ok": False, "error": "模型 ID 不合法"}
        existing = _public_models(raw)
        if act == "add" and any(m["id"] == mid for m in existing):
            return {"ok": False, "error": "这个模型已经在列表里"}
        row = {
            "id": mid,
            "label": " ".join(str(label or mid).split())[:48],
            "tags": _norm_tags(tags),
            "price_in": _norm_price(price_in),
            "price_out": _norm_price(price_out),
            "provider": str(provider or "cloudflare").strip().lower(),
        }
        if row["provider"] not in ("cloudflare", "openai"):
            row["provider"] = "cloudflare"
        idx = next((i for i, x in enumerate(customs) if x["id"] == mid), -1)
        if act == "add":
            customs.append(row)
            raw["model"] = mid
        elif idx >= 0:
            customs[idx] = row
        else:
            overrides[mid] = {k: row[k] for k in
                              ("label", "tags", "price_in", "price_out")}
        raw["custom_models"] = customs
        raw["model_overrides"] = overrides
    elif act == "delete":
        if not mid:
            return {"ok": False, "error": "模型 ID 不合法"}
        customs = [x for x in customs if x["id"] != mid]
        overrides.pop(mid, None)
        if mid not in deleted:
            deleted.append(mid)
        raw["custom_models"] = customs
        raw["model_overrides"] = overrides
        raw["model_deleted"] = deleted
        if raw.get("model") == mid:
            left = _public_models(raw)
            raw["model"] = left[0]["id"] if left else ""
    elif act == "active":
        if not mid:
            return {"ok": False, "error": "模型 ID 不合法"}
        if not any(m["id"] == mid for m in _public_models(raw)):
            return {"ok": False, "error": "列表里没有这个模型"}
        raw["model"] = mid
    else:
        return {"ok": False, "error": "未知操作：" + act}

    ctx.kv.set(CONFIG_KEY, raw)
    # 添加/更新模型时下载该模型的 schema（仅 Cloudflare 模型）；失败不阻塞模型操作。
    if act in ("add", "update") and _schema_slug(mid):
        try:
            _ensure_model_schema(ctx, mid)
        except Exception as e:
            _log(ctx, "拉取模型 schema 失败：%s" % e)
    return {"ok": True, **_public_config(ctx)}


# ---------------------------------------------------------------- 路由
def setup(ctx):
    # 多会话存 ctx.kv，重启 App 后历史仍在；首次使用自动建一个空会话。
    sessions = _sessions_all(ctx)
    if not sessions:
        sid, session = _session_make(sessions)
        _sessions_save(ctx, sessions)

    # 路由用仓库约定：ctx.route.post/get(path, handler) 普通注册，非装饰器。
    # handler 入参按名映射——POST body 的 JSON 字段 / 路径参数（{name} 花括号）。

    def chat(text="", session_id=None):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty text"}
        all_sessions = _sessions_all(ctx)
        sid = session_id if session_id in all_sessions else None
        if sid is None:
            sid, session = _session_make(all_sessions)
            # 立刻落盘：否则 _commit_jobhistory 重新读 kv 时找不到这个 sid，
            # 标题与历史会被静默丢弃（curSid 失效/外部删会话后就会走到这）。
            _sessions_save(ctx, all_sessions)
        else:
            session = all_sessions[sid]
        # 首条消息定标题
        history_in = list(session.get("history") or [])
        if not any(isinstance(m, dict) and m.get("role") == "user" for m in history_in):
            session["title"] = _session_title(text)
            _sessions_save(ctx, all_sessions)
        job_id = uuid.uuid4().hex
        job = {"state": "running",
               "content": "", "reasoning": "",
               "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                         "cached_tokens": 0},
               "usage_rounds": [],
               "session_id": sid, "history_in": history_in}
        _jobs[job_id] = job
        threading.Thread(target=_run_agent, args=(ctx, job, text, history_in), daemon=True).start()
        return {"ok": True, "job_id": job_id, "session_id": sid}

    def _commit_jobhistory(job):
        """把已完成 job 的多轮历史写回它所属会话（含标题/更新时间）。"""
        sid = job.get("session_id")
        if not sid:
            return
        all_sessions = _sessions_all(ctx)
        session = all_sessions.get(sid)
        if session is None:
            return
        session["history"] = job.get("history", job.get("history_in", []))
        session["updated"] = time.time()
        _sessions_save(ctx, all_sessions)

    def chat_poll(job_id):
        job = _jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "no such job"}
        if job.get("state") == "done":
            _commit_jobhistory(job)
            return {"ok": True, "state": "done", "reply": job.get("reply", ""),
                    "reasoning": job.get("reasoning", ""),
                    "usage": job.get("usage", {}),
                    "usage_rounds": job.get("usage_rounds", []),
                    "steps": job.get("steps", []),
                    "session_id": job.get("session_id")}
        if job.get("state") == "error":
            return {"ok": True, "state": "error", "error": job.get("error", ""),
                    "reasoning": job.get("reasoning", ""),
                    "usage": job.get("usage", {}),
                    "usage_rounds": job.get("usage_rounds", []),
                    "steps": job.get("steps", [])}
        # running：带上本轮已累积的正文与思考，前端逐字增量渲染
        return {"ok": True, "state": "running",
                "content": job.get("content", ""),
                "reasoning": job.get("reasoning", ""),
                "usage": job.get("usage", {}),
                "usage_rounds": job.get("usage_rounds", []),
                "steps": job.get("steps", [])}

    def scripts():
        directory = _script_dir(ctx)
        try:
            # ctx.vfs.list 返回 [{name, dir, size, mtime}]，不是字符串列表
            names = [e["name"] for e in ctx.vfs.list(directory)
                     if isinstance(e, dict) and not e.get("dir")
                     and str(e.get("name", "")).endswith(".py")]
        except Exception:
            names = []
        return {"ok": True, "scripts": names, "dir": directory}

    def browse(path="/"):
        """列一层 vfs 目录，供设置面板点选脚本目录。

        只返回目录项（前端要选的是目录），附当前路径与父路径用于导航。
        path 非法或不是目录时回退到根，保证前端总能浏览。
        """
        path = _browse_path(path)
        try:
            if not ctx.vfs.is_dir(path):
                path = "/"
            entries = []
            for it in (ctx.vfs.list(path) or []):
                if not isinstance(it, dict) or not it.get("dir"):
                    continue
                name = str(it.get("name") or "")
                if not name:
                    continue
                child = (path.rstrip("/") + "/" + name)
                entries.append({"name": name, "path": child})
            entries.sort(key=lambda e: e["name"])
            return {"ok": True, "path": path, "parent": _parent_path(path),
                    "entries": entries}
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    # ---- 文档管理：用户在 vfs 里挑 .md 暴露给模型，可在线编辑内容 ----
    def docs_list():
        """列出已勾选暴露的文档（name/path/lines/content），供设置页渲染与编辑。"""
        items = []
        for d in _doc_index(ctx):
            content = ""
            try:
                content = ctx.vfs.read_text(d["path"])
            except Exception:
                pass
            items.append({"name": d["name"], "path": d["path"],
                          "lines": d["lines"], "content": content})
        return {"ok": True, "docs": items, "suggest_dir": _docs_dir(ctx)}

    def docs_browse(path="/"):
        """浏览 vfs 目录，返回子目录 + .md 文件，供挑选要暴露的文档。"""
        path = _browse_path(path)
        try:
            if not ctx.vfs.is_dir(path):
                path = "/"
            dirs, files = [], []
            for it in (ctx.vfs.list(path) or []):
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or "")
                if not name:
                    continue
                child = (path.rstrip("/") + "/" + name)
                if it.get("dir"):
                    dirs.append({"name": name, "path": child})
                elif name.endswith(".md"):
                    files.append({"name": name, "path": child})
            dirs.sort(key=lambda e: e["name"])
            files.sort(key=lambda e: e["name"])
            return {"ok": True, "path": path, "parent": _parent_path(path),
                    "dirs": dirs, "files": files}
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def docs_add(path=""):
        """把一个 vfs .md 加入勾选列表；校验存在性与文件名唯一（basename 撞名会混淆模型）。"""
        vpath = _norm_doc_files([path])
        if not vpath:
            return {"ok": False, "error": "path must be a vfs .md absolute path"}
        vpath = vpath[0]
        try:
            if not ctx.vfs.is_file(vpath):
                return {"ok": False, "error": "document not found in vfs"}
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        raw = _load_raw(ctx)
        current = _norm_doc_files(raw.get("doc_files"))
        if vpath in current:
            return {"ok": True, "docs": current}  # 幂等
        new_name = _doc_basename(vpath)
        for existing in current:
            if _doc_basename(existing) == new_name:
                return {"ok": False, "error": "同名文档已存在：%s（请改名后再添加）" % new_name}
        current.append(vpath)
        raw["doc_files"] = current
        ctx.kv.set(CONFIG_KEY, raw)
        return {"ok": True, "docs": current}

    def docs_remove(path=""):
        vpath = str(path or "").strip()
        raw = _load_raw(ctx)
        current = _norm_doc_files(raw.get("doc_files"))
        updated = [p for p in current if p != vpath]
        if updated != current:
            raw["doc_files"] = updated
            ctx.kv.set(CONFIG_KEY, raw)
        return {"ok": True, "docs": updated}

    def docs_save(path="", content=""):
        """编辑勾选文档的内容，写回 vfs；只允许改已勾选的文件。"""
        vpath = str(path or "").strip()
        current = _norm_doc_files(_load_raw(ctx).get("doc_files"))
        if vpath not in current:
            return {"ok": False, "error": "document not exposed"}
        try:
            ctx.vfs.write_text(vpath, str(content))
        except Exception as e:
            return {"ok": False, "error": "save failed: %s" % e}
        return {"ok": True, "path": vpath, "bytes": len(str(content).encode("utf-8"))}

    # 执行权在用户：前端点「执行」才调，AI 不参与。
    # content 是卡片自带的源码：先落盘再跑，不依赖模型是否调用过 write_file
    # （工作模式 response_format 强制 JSON 时模型常直接返回代码、不调工具）。
    def run(name="", content=None):
        if not name or ".." in name or "/" in name:
            return {"ok": False, "error": "bad name"}
        vpath = "%s/%s" % (_script_dir(ctx), name)
        if content is not None:
            w = _tool_write_file(ctx, {"name": name, "content": str(content)})
            if not w.get("ok"):
                return {"ok": False, "error": w.get("error")}
            vpath = w["path"]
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

    # ---- 模型 schema：动态下载 + 字段清单 ----
    def model_schema(model=""):
        raw = _load_raw(ctx)
        mid = _norm_model_id(model) or str(raw.get("model") or DEFAULTS["model"])
        cache = _schema_cache(ctx)
        rec = cache.get(mid) if isinstance(cache.get(mid), dict) else {}
        if not rec.get("input") and _schema_slug(mid):
            rec = _ensure_model_schema(ctx, mid) or rec
        schema_input = rec.get("input")
        fields = providersmod.configurable_fields(schema_input)
        mg = _norm_model_gen(raw.get("model_gen")).get(mid, {})
        for f in fields:
            if f["key"] in mg:
                f["value"] = mg[f["key"]]
        special = _model_special(raw, mid)
        return {
            "ok": True,
            "model": mid,
            "slug": rec.get("slug") or _schema_slug(mid),
            "has_schema": bool(schema_input),
            "fetched_at": rec.get("fetched_at"),
            "error": rec.get("error"),
            "fields": fields,
            "special": {
                "thinking_level": special["thinking_level"],
                "strict_tools": special["strict_tools"],
                "embed_docs": special["embed_docs"],
            },
        }

    def model_schema_refresh(req):
        data = req.body if isinstance(req.body, dict) else {}
        mid = _norm_model_id(data.get("model")) or str(_load_raw(ctx).get("model") or "")
        _ensure_model_schema(ctx, mid, force=True)
        return model_schema(mid)

    # ---- 会话管理 ----
    def sessions_list():
        all_sessions = _sessions_all(ctx)
        rows = [_session_summary(s) for s in all_sessions.values()]
        rows.sort(key=lambda r: r.get("updated", 0), reverse=True)
        return {"ok": True, "sessions": rows}

    def session_new():
        all_sessions = _sessions_all(ctx)
        sid, session = _session_make(all_sessions)
        ok = _sessions_save(ctx, all_sessions)
        return {"ok": ok, "session": _session_summary(session)} if ok \
            else {"ok": False, "error": "保存会话失败"}

    def session_get(id):
        session = _sessions_all(ctx).get(id)
        if session is None:
            return {"ok": False, "error": "no such session"}
        return {"ok": True, "session": {
            "id": id, "title": session.get("title", "新对话"),
            "history": session.get("history") or [],
        }}

    def session_delete(id):
        all_sessions = _sessions_all(ctx)
        if id not in all_sessions:
            return {"ok": False, "error": "no such session"}
        del all_sessions[id]
        # 至少保留一个会话，删空了就补一个
        if not all_sessions:
            _session_make(all_sessions)
        ok = _sessions_save(ctx, all_sessions)
        return {"ok": ok}

    def session_title(id, title=""):
        all_sessions = _sessions_all(ctx)
        session = all_sessions.get(id)
        if session is None:
            return {"ok": False, "error": "no such session"}
        title = _session_title(title, fallback=session.get("title", "新对话"))
        session["title"] = title
        session["updated"] = time.time()
        ok = _sessions_save(ctx, all_sessions)
        return {"ok": ok, "title": title}

    # 启动补全：已有模型缺 schema 或已过期时，后台逐个下载（不阻塞启动、不轮询）。
    def _backfill_schemas():
        try:
            raw = _load_raw(ctx)
            now = time.time()
            seen = set()
            for m in _public_models(raw):
                mid = m.get("id")
                if not mid or mid in seen or m.get("provider") != "cloudflare":
                    continue
                seen.add(mid)
                rec = _schema_cache(ctx).get(mid)
                rec = rec if isinstance(rec, dict) else {}
                fresh = bool(rec.get("input")
                             and (now - float(rec.get("fetched_at") or 0)) < SCHEMA_TTL)
                if fresh:
                    continue
                _ensure_model_schema(ctx, mid)
        except Exception as e:
            _log(ctx, "启动补全模型 schema 失败：%s" % e)

    threading.Thread(target=_backfill_schemas, daemon=True).start()

    # 路由不带 /api 前缀：内核分发 /ext/<id>/api/xxx 时已剥掉 api，
    # 拿 /xxx 来匹配。写成 /api/xxx 会永远匹配不上（404 没有注册）。
    ctx.route.post("/chat", chat)
    ctx.route.get("/chat/{job_id}", chat_poll)
    ctx.route.get("/scripts", scripts)
    ctx.route.get("/browse", browse)
    ctx.route.get("/docs", docs_list)
    ctx.route.get("/docs/browse", docs_browse)
    ctx.route.post("/docs/add", docs_add)
    ctx.route.post("/docs/remove", docs_remove)
    ctx.route.post("/docs/save", docs_save)
    ctx.route.post("/run", run)
    ctx.route.get("/config", config_get)
    ctx.route.post("/config", config_set)
    ctx.route.get("/model_schema", model_schema)
    ctx.route.post("/model_schema/refresh", model_schema_refresh)
    ctx.route.get("/usage", lambda: _usage_stats(ctx))
    ctx.route.post("/models", lambda action="", model="", label="",
                   tags="", price_in=None, price_out=None, provider="":
                   models_action(ctx, action, model, label, tags,
                                 price_in, price_out, provider))
    ctx.route.get("/sessions", sessions_list)
    ctx.route.post("/sessions", session_new)
    ctx.route.get("/sessions/{id}", session_get)
    ctx.route.delete("/sessions/{id}", session_delete)
    ctx.route.post("/sessions/{id}/title", session_title)

    _log(ctx, "ai-assistant setup done")
