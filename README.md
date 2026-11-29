# Potential 扩展仓库

Potential App 的远端扩展源。App 内置地址：

```
https://github.com/gptuser1/potential-extensions
```

## 开发扩展

面向 AI coding agent 的完整作业手顺：[**AGENTS.md**](AGENTS.md)。

它包含仓库约定、`manifest.json` 校验规则、`ctx` 速查、网页规范、发布检查清单和
一段可直接运行的自检脚本。人类可读的完整版在
[Potential 主仓库 docs/EXTENSIONS.md](https://github.com/gptuser1/potential/blob/main/docs/EXTENSIONS.md)。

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
      "id": "remote-demo",
      "name": "远端示例",
      "version": "1.0.0",
      "description": "一句话说明",
      "color": "#7C5CFF",
      "permissions": [],
      "path": "remote-demo",
      "files": ["manifest.json", "main.py", "web/index.html", "icon.svg"]
    }
  ]
}
```

- `path` 是扩展目录，`files` 是相对该目录的文件列表。
- App 只下载被选中扩展的 `files`，不会拉整个仓库。
- `manifest.json` 必须出现在 `files` 里，且其中的 `id` 必须与清单一致。
- 版本以 `manifest.json` 为准；清单里的 `version` 用于列表展示。

## 当前扩展

| id | 名称 | 说明 |
|---|---|---|
| `remote-demo` | 远端示例 | 验证远端获取、页面、图标、KV 与桌面卡片 |
| `wordcards` | 单词卡 | 导入 CSV，按单元和顺序过单词卡 |
| `counter` | 计数器 | 订阅 `demo.*` 累加事件，读取脉冲状态 |
| `lab` | 能力实验室 | 逐项验证 kv / fs / db / http / notify / task / port |
| `pulse` | 脉冲 | 向总线发 `demo.tick`，展示跨扩展事件与共享存储 |

## 镜像

App 会优先尝试 jsDelivr，再按 ghfast.top、ghproxy.cn、gh-proxy.com 等内置镜像回退；
用户也可以自定义镜像前缀或含 `{url}` 的模板。仓库本身不需要做镜像适配。
