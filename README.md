# Potential 扩展仓库

Potential App 的远端扩展源。App 内置地址：

```
https://github.com/gptuser1/potential-extensions
```

## 开发扩展

面向 AI coding agent 的作业手顺：[**AGENTS.md**](AGENTS.md)。

它只覆盖本仓库的工作契约（MUST/NEVER）、`index.json` 规则、开发验证流程、发布清单和
一段可直接运行的自检脚本。`manifest.json` 字段、`ctx` 全部接口、网页规范与调试指南的
唯一权威在
[Potential 主仓库 docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)，
AGENTS.md 不再镜像，改内核接口时只需维护主仓一份。

## 目录约定

```
index.json                 仓库清单
AGENTS.md                  AI Agent 开发手顺
<path>/manifest.json       每个扩展一个目录
<path>/main.py
<path>/web/...
```

`index.json`：

```json
{
  "schema": 1,
  "name": "Potential 扩展仓库",
  "updated": "2026-11-29",
  "extensions": [
    {
      "id": "your-extension",
      "name": "你的扩展",
      "version": "1.0.0",
      "description": "一句话说明",
      "color": "#7C5CFF",
      "permissions": [],
      "path": "your-extension",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

上面只是字段示例，不是当前扩展清单。

- `path` 是扩展目录，`files` 是相对该目录的文件列表。
- App 只下载被选中扩展的 `files`，不会拉整个仓库。
- `manifest.json` 必须出现在 `files` 里，且其中的 `id` 必须与清单一致。
- 版本以 `manifest.json` 为准；清单里的 `version` 用于列表展示。
- 当前有哪些扩展以根目录 `index.json` 为准，本 README 不再维护列表。

## 更新线路

App 的「扩展仓库」面板可选择自动 / 直连 GitHub / jsDelivr / 内置镜像 / 自定义镜像。
自动模式默认先直连 `raw.githubusercontent.com`，失败后再回退 jsDelivr 与内置镜像；
jsDelivr 可能有缓存延迟。仓库本身不需要做镜像适配。
