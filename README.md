# Potential 扩展仓库

Potential App 的远端扩展源。App 内置地址：

```
https://github.com/gptuser1/potential-extensions
```

## 目录约定

```
index.json                 仓库清单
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

## 镜像

App 会按内置镜像顺序尝试 `raw.githubusercontent.com`，例如 ghfast.top、ghproxy.cn、
gh-proxy.com；用户也可以自定义镜像前缀或含 `{url}` 的模板。仓库本身不需要做镜像适配。
