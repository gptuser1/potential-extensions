"""LLM 提供商适配层。

把「怎么发请求、怎么读响应」收敛到 provider 接口，agent loop 只面向接口，
以后加第三家只加一个 provider 类，不再往 _run_agent 里堆 if。

接口三件事：
- endpoint(cfg) / headers(cfg) / build_body(...)：构造请求
- choices(data) / stream_choices(chunk)：从响应里取出 choices 列表
- normalize_message(msg)：把 message 归一成 agent loop 认识的形状
  （reasoning 统一到 reasoning_content；tool_calls.arguments 统一成单层 JSON 字符串）

已验证两家（2026-12，真机 REST 探测）：
- openai：硅基流动等 OpenAI 兼容端点，POST {base_url}/chat/completions，
  model 在 body，响应顶层就是 {choices:[...]}，SSE chunk 顶层也是 choices。
- cloudflare：Workers AI 原生端点，POST /ai/run/{model}，model 在 URL path，
  body 不带 model；非流式响应包一层 {"result": {...}, "success": ...}，
  SSE chunk 不包 result（顶层直接 choices）。granite-4.0-h-micro 上
  tools / response_format(json_schema) / stream 均可用；strict=true 时
  tool arguments 会被双重 JSON 编码，normalize_message 里统一解码。

本模块只依赖标准库；不读 ctx、不读配置键，全部由 cfg 传入。
"""

import json

CF_API_ROOT = "https://api.cloudflare.com/client/v4/accounts"

# 支持 chat_template_kwargs.enable_thinking 的 Workers AI 模型（input schema 里有该字段）。
# 只对这些模型注入思考开关；其余模型（如 granite）schema 无此字段，发了可能 400。
_REASONING_MODELS = ("glm-4.7-flash", "gemma-4")

# 模型元数据：价格与神经元费率来自 Cloudflare 定价页；tags 用于模型卡片展示。
# 没有数据的模型留 None，前端显示「—」，不编造。
MODEL_META = {
    "@cf/google/gemma-4-26b-a4b-it": {
        "price_in": 0.100, "price_out": 0.300,
        "tags": ["推理", "文本"],
    },
    "@cf/zai-org/glm-4.7-flash": {
        "price_in": 0.0605, "price_out": 0.400,
        "tags": ["推理", "工具调用"],
    },
    "@cf/meta/llama-3.2-11b-vision-instruct": {
        "price_in": 0.0485, "price_out": 0.676,
        "tags": ["视觉", "LoRA", "零数据保留", "需协议"],
    },
    "@cf/openai/gpt-oss-20b": {
        "price_in": 0.200, "price_out": 0.300,
        "tags": ["工具调用", "推理", "零数据保留", "批处理"],
        "reasoning": "effort",
    },
    "@cf/ibm-granite/granite-4.0-h-micro": {
        "price_in": None, "price_out": None,
        "tags": ["工具调用", "轻量"],
    },
}

# 调用能力门控：未列入的模型按“全支持”处理，保持旧行为。
MODEL_CAPS = {
    "@cf/meta/llama-3.2-11b-vision-instruct": {
        "tools": False,          # 未验证工具调用；纯文本场景强制内嵌文档模式
        "response_format": True,  # 已实测 json_schema 可用
    },
    "@cf/openai/gpt-oss-20b": {
        "tools": True,            # 已实测标准 tool_calls 结构
        "response_format": True,
    },
}


def get_caps(model):
    """取模型的调用能力；未登记的模型保持原有全开行为。"""
    return MODEL_CAPS.get(str(model or ""), {"tools": True, "response_format": True})


# ---------------------------------------------------------------- 模型 schema → 可配置字段
# schema 里的结构字段由扩展自己管（messages/tools/stream…），不暴露给用户当参数。
_SCHEMA_SKIP = {
    "messages", "prompt", "model", "stream", "stream_options",
    "tools", "tool_choice", "parallel_tool_calls", "response_format",
    "functions", "function_call", "raw", "lora", "audio", "modalities",
    "prediction", "store", "metadata", "user", "n", "logprobs", "top_logprobs",
    "web_search_options", "logit_bias", "max_completion_tokens",
    "chat_template_kwargs",   # 思考开关由模型的 thinking_level 统一管理
    "image",                  # 视觉输入二进制，不作为文本参数暴露
}
# 常用字段排前面；其余收进“高级字段”
_SCHEMA_COMMON = {
    "temperature", "top_p", "max_tokens", "presence_penalty",
    "frequency_penalty", "seed", "stop", "top_k", "repetition_penalty",
}
# 没有 schema 时的兜底字段（OpenAI 兼容等）
_FALLBACK_FIELDS = [
    {"key": "temperature", "type": "number", "default": 1, "min": 0, "max": 2, "common": True},
    {"key": "top_p", "type": "number", "default": 1, "min": 0, "max": 1, "common": True},
    {"key": "max_tokens", "type": "integer", "default": None, "min": None, "max": None, "common": True},
]


def _collect_props(node, out):
    """递归展开 oneOf/anyOf/allOf，汇总 schema 顶层 properties。"""
    if not isinstance(node, dict):
        return
    props = node.get("properties")
    if isinstance(props, dict):
        for k, v in props.items():
            out.setdefault(k, v)
    for key in ("oneOf", "anyOf", "allOf"):
        for sub in (node.get(key) or []):
            _collect_props(sub, out)


def _scalar_type(prop):
    """从可能带 anyOf/oneOf 的 schema 节点推断控件类型，返回 (type, meta)。"""
    cand = prop
    variants = None
    for key in ("anyOf", "oneOf"):
        v = prop.get(key)
        if isinstance(v, list):
            variants = v
            break
    if variants:
        nonnull = [x for x in variants if isinstance(x, dict) and x.get("type") != "null"]
        if nonnull:
            types = [x.get("type") for x in nonnull]
            if "string" in types and "array" in types:
                return "string_list", prop
            cand = dict(prop)
            cand.update(nonnull[0])
    if isinstance(cand.get("enum"), list) and cand["enum"]:
        return "enum", cand
    t = cand.get("type")
    if t in ("number", "integer", "boolean", "string"):
        return t, cand
    if t == "array":
        items = cand.get("items") or {}
        if isinstance(items, dict) and items.get("type") == "string":
            return "string_list", cand
    return None, cand


def _field_from_prop(key, prop):
    ftype, meta = _scalar_type(prop)
    if not ftype:
        return None
    default = prop.get("default", meta.get("default"))
    return {
        "key": key,
        "type": ftype,
        "default": default,
        "min": meta.get("minimum"),
        "max": meta.get("maximum"),
        "enum": meta.get("enum") or prop.get("enum"),
        "common": key.split(".")[0] in _SCHEMA_COMMON,
    }


def configurable_fields(schema):
    """把模型 input schema 解析成 UI 可动态渲染的字段清单。"""
    if not isinstance(schema, dict):
        return [dict(f) for f in _FALLBACK_FIELDS]
    top = {}
    _collect_props(schema, top)
    fields = []

    def walk(prefix, props):
        for k, v in props.items():
            if not isinstance(v, dict) or k in _SCHEMA_SKIP:
                continue
            key = prefix + k
            if isinstance(v.get("properties"), dict) and not v.get("enum"):
                walk(key + ".", v["properties"])
                continue
            f = _field_from_prop(key, v)
            if f:
                fields.append(f)

    walk("", top)
    fields.sort(key=lambda x: (0 if x.get("common") else 1, x.get("key")))
    return fields or [dict(f) for f in _FALLBACK_FIELDS]


def apply_model_fields(body, values, schema):
    """把用户为该模型设置的字段值覆盖进请求体；只覆盖该模型 schema 支持的字段。"""
    if not isinstance(body, dict) or not isinstance(values, dict) or not values:
        return body
    allowed = {f["key"] for f in configurable_fields(schema)}
    for key, val in values.items():
        if str(key) not in allowed:
            continue
        parts = str(key).split(".")
        cur = body
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = val
    return body


def caps_from_schema(schema):
    """从模型 input schema 探出能力（tools/response_format/并行/思考字段）；无 schema 返回 None。"""
    if not isinstance(schema, dict):
        return None
    top = {}
    _collect_props(schema, top)
    if not top:
        return None
    return {
        "tools": "tools" in top,
        "response_format": "response_format" in top,
        "parallel_tools": "parallel_tool_calls" in top,
        "thinking": "chat_template_kwargs" in top,
    }


def decode_args(raw):
    """把 tool_calls.function.arguments 解成规范的「单层 JSON 字符串」。

    OpenAI 兼容端点给的是 '{"name":...}'，一次 loads 即到 dict。
    Cloudflare strict 模式给的是 '"{\\"name\\":...}"'（双重编码），
    要 loads 两次。循环解到非字符串为止（最多 4 层），再 dumps 回字符串，
    让 agent loop 里固定的一次 json.loads 永远拿到 dict。
    解不出来就原样返回字符串，交给上层报错，不吞数据。
    """
    obj = raw
    for _ in range(4):
        if not isinstance(obj, str):
            break
        try:
            obj = json.loads(obj)
        except Exception:
            return raw if isinstance(raw, str) else "{}"
    if isinstance(obj, dict):
        return json.dumps(obj, ensure_ascii=False)
    return raw if isinstance(raw, str) else "{}"


def _norm_usage(u):
    """把各家 usage 归一成 {prompt_tokens, completion_tokens, total_tokens}；无有效值返回 None。"""
    if not isinstance(u, dict):
        return None
    try:
        p = int(u.get("prompt_tokens") or 0)
        c = int(u.get("completion_tokens") or 0)
        t = int(u.get("total_tokens") or (p + c))
    except (TypeError, ValueError):
        return None
    if p == 0 and c == 0 and t == 0:
        return None
    out = {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}
    # Workers AI 额外返回 neurons（神经元组消耗量）；OpenAI 兼容端点没有这字段。
    try:
        out["neurons"] = float(u.get("neurons") or 0)
    except (TypeError, ValueError):
        out["neurons"] = 0.0
    # 前缀缓存命中的输入 token（OpenAI 风格 prompt_tokens_details.cached_tokens）。
    details = u.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict):
        try:
            cached = int(details.get("cached_tokens") or 0)
        except (TypeError, ValueError):
            cached = 0
    out["cached_tokens"] = cached
    return out


class BaseProvider:
    key = ""
    label = ""

    def endpoint(self, cfg):
        raise NotImplementedError

    def headers(self, cfg):
        return {"Authorization": "Bearer " + str(cfg.get("api_key") or "")}

    def build_body(self, cfg, messages, tools, payload_extra, stream):
        """构造 chat 请求体。payload_extra 是 response_format 等扩展字段。"""
        body = {
            "messages": messages,
            "temperature": 0.2,
            "stream": bool(stream),
        }
        # 内嵌文档模式不带 tools：空数组对部分兼容端点会触发 400，
        # 干脆整个字段不发，让模型只按 response_format 产出结构化 JSON。
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        body.update(payload_extra or {})
        return body

    def choices(self, data):
        """非流式 JSON -> choices 列表；供应商级错误转成可读异常。"""
        raise NotImplementedError

    def stream_choices(self, chunk):
        """SSE 单块 JSON -> choices 列表。"""
        return chunk.get("choices") or []

    def usage(self, data):
        """从一次响应里取 token 用量，归一成 {prompt, completion, total}。

        非流式传完整响应体；流式传单个 chunk（用量在 [DONE] 前的收尾块）。
        取不到返回 None，由调用方跳过累加，不打断主流程。
        """
        u = None
        if isinstance(data, dict):
            # 非流式：OpenAI 顶层 usage / Cloudflare result.usage
            for cand in (data.get("usage"),
                         (data.get("result") or {}).get("usage")
                         if isinstance(data.get("result"), dict) else None):
                if isinstance(cand, dict) and (cand.get("total_tokens") or 0) > 0:
                    u = cand
                    break
        return _norm_usage(u)

    def normalize_message(self, msg):
        """归一 assistant message：reasoning 字段 + tool_calls 参数解码 + content 非空。

        Cloudflare 原生端点在模型只调工具、不吐正文时返回 content=null；
        该值原样存进 history 后，下一轮会被当成非法消息（schema 要求 content 是 string）
        导致 400。这里统一把 None 归一成空串，流式/非流式两条路径都过本函数。
        """
        msg = dict(msg or {})
        if msg.get("content") is None:
            msg["content"] = ""
        reasoning = msg.get("reasoning_content")
        if reasoning is None:
            reasoning = msg.get("reasoning")
        if reasoning:
            msg["reasoning_content"] = reasoning
        calls = []
        for c in (msg.get("tool_calls") or []):
            c = dict(c)
            fn = dict(c.get("function") or {})
            if "arguments" in fn:
                fn["arguments"] = decode_args(fn["arguments"])
            c["function"] = fn
            calls.append(c)
        if calls:
            msg["tool_calls"] = calls
        return msg


class OpenAICompatProvider(BaseProvider):
    """硅基流动等 OpenAI 兼容 chat/completions。现状行为，作为默认。"""

    key = "openai"
    label = "OpenAI 兼容"
    models = [
        {"id": "Qwen/Qwen3-8B", "label": "Qwen3-8B"},
        {"id": "Qwen/Qwen3-30B-A3B", "label": "Qwen3-30B-A3B"},
        {"id": "deepseek-ai/DeepSeek-V3", "label": "DeepSeek-V3"},
    ]

    def endpoint(self, cfg):
        base = str(cfg.get("base_url") or "").rstrip("/")
        if not base:
            raise RuntimeError("未配置 Base URL")
        return base + "/chat/completions"

    def build_body(self, cfg, messages, tools, payload_extra, stream):
        body = super().build_body(cfg, messages, tools, payload_extra, stream)
        body["model"] = cfg.get("model") or ""
        # 统一思考档位：关闭/低/中/高显式发开关；默认不发送，由模型决定。
        level = str(cfg.get("thinking_level") or "off").strip().lower()
        if level != "default":
            body["enable_thinking"] = level not in ("off",)
        if cfg.get("max_tokens"):
            body["max_tokens"] = int(cfg["max_tokens"])
        return body

    def choices(self, data):
        error = data.get("error")
        if error:
            raise RuntimeError("LLM error: %s" % json.dumps(error, ensure_ascii=False)[:300])
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("LLM 响应无 choices: %s" % json.dumps(data, ensure_ascii=False)[:200])
        return choices


class CloudflareProvider(BaseProvider):
    """Cloudflare Workers AI 原生 /ai/run/{model}。

    account_id 由用户在设置面板填（落 ctx.kv），不写进代码。
    model 在 URL path，body 不带 model；非流式响应取 result.choices，
    SSE chunk 顶层直接 choices（实测不包 result）。
    """

    key = "cloudflare"
    label = "Cloudflare Workers AI"
    models = [
        {"id": "@cf/zai-org/glm-4.7-flash", "label": "GLM 4.7 Flash"},
        {"id": "@cf/ibm-granite/granite-4.0-h-micro", "label": "Granite 4.0 Micro"},
        {"id": "@cf/google/gemma-4-26b-a4b-it", "label": "Gemma 4 26B"},
        {"id": "@cf/meta/llama-3.2-11b-vision-instruct", "label": "Llama 3.2 11B Vision"},
        {"id": "@cf/openai/gpt-oss-20b", "label": "GPT-OSS 20B"},
    ]

    def build_body(self, cfg, messages, tools, payload_extra, stream):
        body = super().build_body(cfg, messages, tools, payload_extra, stream)
        # 原生端点 max_tokens 默认仅 256，工作模式生成整段脚本会被截断；给足上限。
        body["max_tokens"] = int(cfg.get("max_tokens") or 4096)
        # 用户选什么就发什么，不替模型做省略判断：
        # 关闭 -> enable_thinking=false + reasoning.low
        # 低/中/高 -> enable_thinking=true + 对应 effort
        # 默认 -> 两者都不发
        model = str(cfg.get("model") or "").lower()
        level = str(cfg.get("thinking_level") or "off").strip().lower()
        if level == "off":
            enable, effort = False, "low"
        elif level in ("low", "medium", "high"):
            enable, effort = True, level
        else:
            enable, effort = None, None
        if enable is not None:
            body["chat_template_kwargs"] = {
                "enable_thinking": enable,
                "clear_thinking": False,
            }
        if effort is not None and "gpt-oss" in model:
            body["reasoning"] = {"effort": effort}
        return body

    def endpoint(self, cfg):
        account = str(cfg.get("cf_account_id") or "").strip().strip("/")
        model = str(cfg.get("model") or "").strip().strip("/")
        if not account:
            raise RuntimeError("未配置 Cloudflare Account ID，请到设置页填写")
        if not model:
            raise RuntimeError("未配置模型，请到设置页填写（如 @cf/ibm-granite/granite-4.0-h-micro）")
        return "%s/%s/ai/run/%s" % (CF_API_ROOT, account, model)

    def headers(self, cfg):
        """带上会话亲和头：同一会话的请求路由到同一模型实例，前缀缓存才可能命中。"""
        headers = super().headers(cfg)
        sid = str(cfg.get("session_id") or "").strip()
        if sid:
            headers["x-session-affinity"] = sid
        return headers

    def choices(self, data):
        if data.get("success") is False:
            errs = data.get("errors") or []
            detail = "; ".join(
                e.get("message", str(e)) if isinstance(e, dict) else str(e) for e in errs
            ) or "unknown error"
            raise RuntimeError("Cloudflare 请求失败: %s" % detail[:300])
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("Cloudflare 响应无 result: %s" % json.dumps(data, ensure_ascii=False)[:200])
        choices = result.get("choices") or []
        if not choices:
            raise RuntimeError("Cloudflare 响应无 choices: %s" % json.dumps(result, ensure_ascii=False)[:200])
        return choices


_PROVIDERS = {
    OpenAICompatProvider.key: OpenAICompatProvider(),
    CloudflareProvider.key: CloudflareProvider(),
}


def get_provider(name):
    """按 key 取 provider；未知值回退默认（cloudflare），避免旧配置升级后失效。"""
    return _PROVIDERS.get(str(name or "").lower().strip(), _PROVIDERS["cloudflare"])


def all_providers():
    """给模型卡片与设置面板回显：模型附带价格 / 神经元 / 能力标签。"""
    out = []
    for p in _PROVIDERS.values():
        models = []
        for m in getattr(p, "models", []):
            row = dict(m)
            row.update(MODEL_META.get(row.get("id"), {}))
            # Workers AI 的 neuron 与价格是固定换算：1 USD = 11 neurons（按 /M token 口径），
            # 所以 neurons/token = (USD/M) / 11。只存价格，避免两份数据不同步。
            for key in ("in", "out"):
                price = row.get("price_" + key)
                row["neurons_" + key] = round(price / 11.0, 6) if price else None
            models.append(row)
        out.append({"key": p.key, "label": p.label, "models": models})
    return out
