# example-pulse 对外服务契约

本扩展通过 `ctx.service.provide` 暴露一个只读的「最近一次脉冲」快照。凡是别处用
`ctx.use("pulse.info")` 拿到的对象，其方法签名、返回值与失败形态**以本文件为准**，
不以保证在 `main.py` 注释或调用方代码里。

- 服务名：`pulse.info`（示例服务名，不带 `example-` 前缀，保持历史兼容）
- 权限：提供方与调用方都需在 `manifest.json` 的 `permissions` 声明 `service`
- 发现：`ctx.list_services()` 可确认服务是否已注册
- 稳定性：实验（示例扩展，接口可能随内核演示需要调整）

## 方法

### `snapshot() -> dict`

返回当前计数与最近一次发布的记录，读的是共享读模型，不触发新的事件。

返回：

```json
{ "sent": 3, "last": { "n": 3, "at": 1700000000.0, "listeners": 1 } }
```

- 从未发过时 `last` 为 `null`。
- `listeners` 是发那次事件时 `demo.tick` 的订阅者数量快照。

### `sent() -> int`

只返回当前计数（来自本扩展私有 kv），等价于 `snapshot()["sent"]`。

返回：`3`（未发过为 `0`）。

副作用：两个方法都是**只读**，不写 kv / store，不发布 bus，不落 fs。
失败：正常路径不抛异常；若 store 不可用由内核按权限/错误策略处理，调用方按普通 dict 取值即可。

## 调用示例

```python
# 在 repl 或其他扩展里（counter 就是这么用的）
svc = ctx.use("pulse.info")
n = svc.sent()
snap = svc.snapshot()
print(n, snap["last"])
```

## 相关只读接口（非 service，本扩展 HTTP 路由）

- `GET /state` → `{ok, sent, last, listeners}`；
- `GET /card` → 桌面卡片 `{value, hint}`；
- `POST /fire` → 发一次脉冲，返回 `{ok, sent, listeners, at}`（写操作，会写 kv/store 并发布 `demo.tick`）。

这些路由是演示用，不保证作为跨扩展契约。`snapshot`/`sent` 才是稳定的只读服务面。
