#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_service_docs.py — 从各扩展 main.py 顶部 docstring 的围栏块生成对外接口文档。

单一事实源：每个对外提供服务的扩展，在 main.py 的模块 docstring 里写一段
围栏包裹的结构化块（YAML）。脚本扫描全部扩展，抽取围栏内容，派生：

  1. <id>/SERVICE.md            人类可读契约（固定模板，勿手改）
  2. services.registry.json     聚合注册表，供 App / ai-assistant 的 read_doc 消费

接口变更只改 main.py 的围栏块，跑一次本脚本即全链路刷新，不存在漏改。

围栏格式（写在 main.py 模块 docstring 内）：

    .. service-api:: repl.run
       service: repl.run
       stability: stable | beta | deprecated
       permissions: {provider: [service, storage], caller: [service]}
       summary: 一句话说明
       methods:
         - name: run_file
           signature: "run_file(path) -> dict"
           desc: 按 vfs 虚拟绝对路径读取脚本并执行
           params:
             - {name: path, type: str, required: true, desc: "以 / 开头的 vfs 虚拟绝对路径"}
           returns:
             success: {example: {ok: true, stdout: "", vars: [], path: "/<卷名>/scripts/plot.py"}, notes: ["..."]}
             failure: {raises: false, example: {ok: false, error: "FileNotFoundError: ..."}}
           constraints: ["受内核看门狗限制（默认 5s，用户可调大）", "共享持久命名空间"]
       side_effects: {vfs: "读取脚本；产物落共享卷"}
       example: |
         ctx.use("repl.run").run_file("/<卷名>/scripts/plot.py")
    .. end-service-api::

用法：
  python3 tools/gen_service_docs.py            # 生成（写文件）
  python3 tools/gen_service_docs.py --check    # 只校验，与已提交内容不一致则退出码 1
"""
import json
import re
import sys
from pathlib import Path

import yaml

SCHEMA = 1
ROOT = Path(__file__).resolve().parent.parent
BEGIN = re.compile(r"^\s*\.\.\s*service-api::\s*(?P<name>\S+)\s*$", re.M)
END = re.compile(r"^\s*\.\.\s*end-service-api::\s*$", re.M)


# ---------------------------------------------------------------- 抽取

def extract_blocks(main_py):
    """从 main.py 源码里抽取所有 service-api 围栏块，返回 [(svc_name, yaml_text)]。"""
    text = main_py.read_text(encoding="utf-8")
    blocks = []
    for m in BEGIN.finditer(text):
        end = END.search(text, m.end())
        if not end:
            raise SystemExit(f"[gen] {main_py.name}: service-api 围栏未闭合")
        blocks.append((m.group("name"), text[m.end():end.start()]))
    return blocks


def load_all():
    docs = []
    for main in sorted(ROOT.glob("*/main.py")):
        for _name, ytext in extract_blocks(main):
            doc = yaml.safe_load(ytext)
            if not isinstance(doc, dict):
                raise SystemExit(f"[gen] {main.name}: 围栏块不是合法 YAML 映射")
            doc["_service_api_name"] = _name
            doc.setdefault("service", _name)
            doc["_ext"] = main.parent.name
            validate(doc, main.name)
            docs.append(doc)
    return docs


def validate(doc, where):
    for k in ("service", "summary", "methods"):
        if k not in doc:
            raise SystemExit(f"[gen] {where}: 围栏块缺少必填字段 `{k}`")
    if doc["service"] != doc.get("_service_api_name"):
        pass  # 允许标题与字段不一致时用字段为准
    for m in doc["methods"]:
        for k in ("name", "signature"):
            if k not in m:
                raise SystemExit(f"[gen] {where}: methods[] 缺少 `{k}`")


# ---------------------------------------------------------------- 渲染

def _param_table(params):
    if not params:
        return "（无参数）\n"
    out = ["| 参数 | 类型 | 必填 | 说明 |", "|---|---|---|---|"]
    for p in params:
        out.append(f"| `{p['name']}` | {p.get('type','')} | "
                   f"{'是' if p.get('required') else '否'} | {p.get('desc','')} |")
    return "\n".join(out) + "\n"


def _json(obj):
    return "```json\n" + json.dumps(obj, ensure_ascii=False, indent=2) + "\n```"


def render_md(doc):
    svc = doc["service"]
    L = [f"# {svc} 对外服务契约\n",
         f"本扩展通过 `ctx.service.provide` 对外暴露能力。凡是别处用 "
         f'`ctx.use("{svc}")` 拿到的对象，其方法签名、返回值、副作用与失败形态'
         f"**以本文件为准**。\n",
         "> 本文件由 `main.py` 顶部 docstring 的 `service-api` 围栏块自动生成，"
         "**请勿手改**；改接口请编辑 `main.py` 注释后运行 "
         "`python3 tools/gen_service_docs.py`。\n"]
    perm = doc.get("permissions", {}) or {}
    L += [f"- 服务名：`{svc}`",
          f"- 权限：提供方需声明 `{perm.get('provider', [])}`；调用方需声明 `{perm.get('caller', [])}`",
          f"- 发现：`{doc.get('discovery', 'ctx.list_services()')}` 可确认服务是否已注册",
          f"- 稳定性：{doc.get('stability', '未标注')}", "", "## 方法\n"]
    for m in doc["methods"]:
        L.append(f"### `{m['signature']}`\n")
        if m.get("desc"):
            L.append(m["desc"].strip() + "\n")
        L.append("参数：\n")
        L.append(_param_table(m.get("params", [])))
        ret = m.get("returns", {}) or {}
        if "success" in ret:
            sc = ret["success"] or {}
            L.append("\n返回（成功）：\n")
            L.append(_json(sc.get("example", {})))
            L += [f"- {n}" for n in sc.get("notes", [])]
        if "failure" in ret:
            fc = ret["failure"] or {}
            head = "抛异常" if fc.get("raises") else "**不抛异常**"
            L.append(f"\n返回（失败，{head}）：\n")
            L.append(_json(fc.get("example", {})))
            L += [f"- {n}" for n in fc.get("notes", [])]
        if m.get("constraints"):
            L.append("\n约束：\n")
            L += [f"- {c}" for c in m["constraints"]]
        L.append("")
    if doc.get("side_effects"):
        L.append("## 副作用\n")
        L += [f"- `{k}`：{v}" for k, v in doc["side_effects"].items()]
        L.append("")
    if doc.get("example"):
        L.append("## 调用示例\n")
        L.append("```python\n" + doc["example"].strip() + "\n```\n")
    if doc.get("http_routes"):
        L.append("## 相关 HTTP 路由（非 service，本扩展自有）\n")
        L += [f"- `{r['method']} {r['path']}` → {r['desc']}" for r in doc["http_routes"]]
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def render_services_md(registry):
    """把聚合注册表渲染成 ai-assistant 的 read_doc 语料（doc/services.md）。

    这样 ai-assistant 的渐进式披露与各扩展 main.py 的围栏注释共用同一事实源：
    改接口→跑脚本→SERVICE.md / registry / 助手语料 三处一起刷新。
    """
    L = ["# 跨扩展服务契约一览（自动生成）\n",
         "> 由 `tools/gen_service_docs.py` 从各扩展 main.py 的 `.. service-api::` "
         "围栏生成，**请勿手改**。\n",
         "| 服务 | 稳定性 | 方法 | 说明 |", "|---|---|---|---|"]
    for s in registry["services"]:
        methods = "、".join("`%s`" % m["name"] for m in s["methods"])
        L.append("| `%s` | %s | %s | %s |" % (
            s["service"], s.get("stability", "未标注"), methods, s.get("summary", "")))
    L.append("")
    for s in registry["services"]:
        L.append("## `%s`\n" % s["service"])
        L.append(s.get("summary", "") + "\n")
        for m in s["methods"]:
            L.append("### `%s`\n" % m["signature"])
            if m.get("params"):
                L.append("| 参数 | 类型 | 必填 | 说明 |")
                L.append("|---|---|---|---|")
                for p in m["params"]:
                    L.append("| `%s` | %s | %s | %s |" % (
                        p["name"], p["type"], "是" if p["required"] else "否", p["desc"]))
                L.append("")
            ret = m.get("returns", {})
            if "success" in ret:
                L.append("成功返回：`%s`\n" % json.dumps(
                    ret["success"].get("example", {}), ensure_ascii=False))
            if "failure" in ret:
                raises = "抛异常" if ret["failure"].get("raises") else "不抛异常"
                L.append("失败（%s）：`%s`\n" % (raises, json.dumps(
                    ret["failure"].get("example", {}), ensure_ascii=False)))
    return "\n".join(L).rstrip() + "\n"


def registry_entry(doc):
    return {
        "service": doc["service"],
        "ext": doc["_ext"],
        "summary": doc["summary"],
        "stability": doc.get("stability", "未标注"),
        "permissions": doc.get("permissions", {}),
        "methods": [
            {"name": m["name"], "signature": m["signature"],
             "params": [{"name": p["name"], "type": p.get("type", ""),
                         "required": bool(p.get("required")), "desc": p.get("desc", "")}
                        for p in m.get("params", [])]}
            for m in doc["methods"]
        ],
        "http_routes": doc.get("http_routes", []),
    }


# ---------------------------------------------------------------- 主流程

def main():
    check = "--check" in sys.argv
    docs = load_all()
    if not docs:
        print("（没有 main.py 含 service-api 围栏块，跳过）")
        return 0
    registry = {"schema": SCHEMA, "services": []}
    dirty = []
    for doc in docs:
        md = render_md(doc)
        target = ROOT / doc["_ext"] / "SERVICE.md"
        if check:
            cur = target.read_text(encoding="utf-8") if target.exists() else None
            if cur != md:
                dirty.append(target.relative_to(ROOT).as_posix())
        else:
            target.write_text(md, encoding="utf-8")
        registry["services"].append(registry_entry(doc))
    reg_path = ROOT / "services.registry.json"
    reg_text = json.dumps(registry, ensure_ascii=False, indent=2) + "\n"
    services_md_path = ROOT / "ai-assistant" / "doc" / "services.md"
    services_md = render_services_md(registry)
    if check:
        cur = reg_path.read_text(encoding="utf-8") if reg_path.exists() else None
        if cur != reg_text:
            dirty.append("services.registry.json")
        cur = services_md_path.read_text(encoding="utf-8") if services_md_path.exists() else None
        if cur != services_md:
            dirty.append("ai-assistant/doc/services.md")
        if dirty:
            print("[--check] 以下文件与 main.py 注释不一致，请运行生成器：")
            print("\n".join("  - " + d for d in dirty))
            return 1
        print(f"[--check] OK：{len(docs)} 个 service 契约与 main.py 注释一致")
        return 0
    reg_path.write_text(reg_text, encoding="utf-8")
    services_md_path.write_text(services_md, encoding="utf-8")
    print(f"生成完成：{len(docs)} 个 SERVICE.md + services.registry.json + ai-assistant/doc/services.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
