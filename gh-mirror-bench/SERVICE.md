# gh-mirror-bench.mirror 对外服务契约

本扩展通过 `ctx.service.provide` 对外暴露能力。凡是别处用 `ctx.use("gh-mirror-bench.mirror")` 拿到的对象，其方法签名、返回值、副作用与失败形态**以本文件为准**。

> 本文件由 `main.py` 顶部 docstring 的 `service-api` 围栏块自动生成，**请勿手改**；改接口请编辑 `main.py` 注释后运行 `python3 tools/gen_service_docs.py`。

- 服务名：`gh-mirror-bench.mirror`
- 权限：提供方需声明 `['service']`；调用方需声明 `['service']`
- 发现：`ctx.list_services()` 可确认服务是否已注册
- 稳定性：beta

## 方法

### `best() -> dict`

返回当前缓存的最优镜像前缀；从未测速或缓存超过 BEST_MAX_AGE 时返回 ok=false，调用方应退回内置线路。

参数：

（无参数）


返回（成功）：

```json
{
  "ok": true,
  "mirror": "https://ghfast.top/",
  "eq": 0.412,
  "at": 1760000000,
  "age": 120
}
```
- mirror 以 / 结尾，拼在完整 GitHub URL 前
- eq 为 512KiB 等效耗时（秒），越小越好
- at/age 用于判断是否新鲜

返回（失败，**不抛异常**）：

```json
{
  "ok": false,
  "reason": "no-record"
}
```

约束：

- 只读内存缓存，不触发测速
- 缓存超过 6 小时自动失效
- 5s 看门狗内完成

## 副作用

- `kv`：读取本扩展写入的 best 记录

## 调用示例

```python
# 内核 repo.py：弱依赖，拿不到就走内置线路
svc = service.optional()
if svc:
    res = svc.call("gh-mirror-bench.mirror", "best")
    if res.get("ok"):
        url = res["mirror"] + raw_url
```
