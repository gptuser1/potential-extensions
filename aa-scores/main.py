"""AA 模型得分 — 查询 Artificial Analysis 的语言模型评测数据。

数据源：https://artificialanalysis.ai/api/v2/language/models（标准端点，Pro 及以上）；
Free key 调标准端点会返回 403，此时自动回退到同形的 /language/models/free
（字段是公开子集：综合/能力指数、输入输出定价、吞吐与首 token 耗时）。
官方没有搜索参数，所以一次拉全量分页后缓存在扩展私有 kv，页面内本地检索；
缓存刷新由用户点「刷新」触发，不做定时轮询（免费 key 每日请求数有限）。
"""

import json
import time

API_BASE = "https://artificialanalysis.ai/api/v2/language/models"
FREE_BASE = API_BASE + "/free"
ATTRIBUTION = "Artificial Analysis"
TIMEOUT = 4.0                    # 单页请求超时，给 5s 看门狗留余量

KEY_KV = "api_key"
MODE_KV = "tier_mode"            # "pro" | "free"
CACHE_KV = "models_cache"

MAX_ITEMS = 2000                 # 防御异常响应撑爆 kv


def _trim(row):
    """只保留页面要用的字段，去掉 token 计数、providers 等大块数据。"""
    evals = {}
    for k, v in (row.get("evaluations") or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            evals[k] = v
    pr = row.get("pricing") or {}
    pv3 = row.get("performance_v3") or {}
    creator = row.get("model_creator") or {}
    return {
        "id": row.get("id"),
        "name": row.get("name") or row.get("slug") or "",
        "slug": row.get("slug") or "",
        "release_date": row.get("release_date"),
        "creator": creator.get("name") or "",
        "country": creator.get("country") or "",
        "reasoning": bool(row.get("reasoning_model")),
        "evaluations": evals,
        "pricing": {
            "input": pr.get("price_1m_input_tokens"),
            "output": pr.get("price_1m_output_tokens"),
            "cache_hit": pr.get("price_1m_cache_hit_tokens"),
            "blended": pr.get("price_1m_blended_3_to_1"),
        },
        "perf": {
            "tps": pv3.get("mean_output_tokens_per_second"),
            "ttft": pv3.get("mean_time_to_first_token_seconds"),
            "ttat": pv3.get("mean_time_to_first_answer_token_seconds"),
        },
        "context": row.get("context_window_tokens"),
    }


def _mask(key):
    key = str(key or "")
    if not key:
        return ""
    if len(key) <= 8:
        return "•" * len(key)
    return "••••" + key[-4:]


def _err_text(status, text):
    if status == 401:
        return "API Key 无效（401）"
    if status == 403:
        return "当前 Key 无权访问该端点（403）"
    if status == 429:
        return "请求过于频繁或超出每日额度（429），稍后再试"
    if status >= 500:
        return "Artificial Analysis 服务端错误（%d）" % status
    return "请求失败（%d）：%s" % (status, (text or "")[:120])


def setup(ctx):
    def _key():
        v = ctx.kv.get(KEY_KV)
        return str(v).strip() if isinstance(v, str) else ""

    def _cache():
        c = ctx.kv.get(CACHE_KV)
        return c if isinstance(c, dict) else {}

    def _meta(cache):
        return {
            "tier": cache.get("tier") or "",
            "ii_version": cache.get("ii_version"),
            "fetched_at": cache.get("fetched_at") or 0,
            "page": cache.get("page") or 0,
            "total_pages": cache.get("total_pages") or 0,
            "has_more": bool(cache.get("has_more")),
            "count": len(cache.get("items") or []),
        }

    def state():
        key = _key()
        return {
            "ok": True,
            "has_key": bool(key),
            "key_hint": _mask(key),
            "mode": ctx.kv.get(MODE_KV) or "",
            **_meta(_cache()),
        }

    def set_key(key=""):
        text = str(key or "").strip()
        if not text:
            ctx.kv.set(KEY_KV, "")
            ctx.kv.set(MODE_KV, "")
            return {"ok": True, "has_key": False, "key_hint": ""}
        if len(text) < 8:
            return 400, {"ok": False, "error": "API Key 看起来不完整"}
        ctx.kv.set(KEY_KV, text)
        # 新 key 可能换档位，重新探测端点
        ctx.kv.set(MODE_KV, "")
        return {"ok": True, "has_key": True, "key_hint": _mask(text)}

    def models():
        cache = _cache()
        return {"ok": True, "items": cache.get("items") or [], "meta": _meta(cache),
                "mode": ctx.kv.get(MODE_KV) or ""}

    def sync(page=1):
        """拉取一页模型列表并写入缓存。前端按 total_pages 逐页调用，
        单次调用只发一个 HTTP 请求，避免一次翻完所有页撞上 5s 看门狗。"""
        key = _key()
        if not key:
            return 400, {"ok": False, "error": "还没有填写 API Key"}
        try:
            page = max(1, int(page or 1))
        except (TypeError, ValueError):
            page = 1

        mode = str(ctx.kv.get(MODE_KV) or "")
        headers = {"x-api-key": key, "Accept": "application/json"}

        def get(base):
            return ctx.http.get("%s?page=%d" % (base, page), headers=headers, timeout=TIMEOUT)

        try:
            if mode == "free":
                resp = get(FREE_BASE)
            else:
                resp = get(API_BASE)
                if resp.status == 403:
                    # Free key 无权访问标准端点，改用公开子集端点并记住档位
                    resp = get(FREE_BASE)
                    if resp.status < 400:
                        ctx.kv.set(MODE_KV, "free")
                        mode = "free"
                    else:
                        return {"ok": False, "error": _err_text(resp.status, resp.text)}
                elif resp.status < 400:
                    if mode != "pro":
                        ctx.kv.set(MODE_KV, "pro")
                        mode = "pro"
        except TimeoutError:
            return {"ok": False, "error": "请求超时，检查网络后重试"}
        except ConnectionError as exc:
            return {"ok": False, "error": "网络连接失败：%s" % exc}
        except Exception as exc:
            return {"ok": False, "error": "请求异常：%s" % exc}

        if resp.status >= 400:
            return {"ok": False, "error": _err_text(resp.status, resp.text)}
        try:
            data = json.loads(resp.text)
        except ValueError:
            return {"ok": False, "error": "响应不是合法 JSON"}
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            return {"ok": False, "error": "响应结构不符合预期"}

        paging = data.get("pagination") or {}
        total_pages = int(paging.get("total_pages") or 1)
        has_more = bool(paging.get("has_more"))

        cache = _cache()
        items = [] if page == 1 else list(cache.get("items") or [])
        seen = {it.get("id") for it in items if isinstance(it, dict)}
        for row in data["data"]:
            if not isinstance(row, dict) or len(items) >= MAX_ITEMS:
                continue
            item = _trim(row)
            if item["id"] in seen or not item["name"]:
                continue
            seen.add(item["id"])
            items.append(item)

        now = int(time.time())
        cache = {
            "tier": str(data.get("tier") or ""),
            "ii_version": data.get("intelligence_index_version"),
            "fetched_at": cache.get("fetched_at") if page > 1 else now,
            "page": page,
            "total_pages": total_pages,
            "has_more": has_more,
            "items": items,
        }
        ctx.kv.set(CACHE_KV, cache)
        return {"ok": True, **_meta(cache)}

    ctx.route.get("/state", state)
    ctx.route.get("/models", models)
    ctx.route.post("/key", set_key)
    ctx.route.post("/sync", sync)
    ctx.log.info("AA 模型得分就绪")
