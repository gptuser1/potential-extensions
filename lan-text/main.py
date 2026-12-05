"""局域网文本共享：一个去中心化的实时文本值。

同一个 UDP 广播域里的所有设备共享一段文本。谁改谁广播，别人收下。
没有服务器、没有节点列表、没有历史、没有持久化——重启后从邻居的心跳里拿回当前值。

设计要点：
- LWW 寄存器：state = {t: 文本, v: 逻辑时钟, id: 最后写入者}
- 一种消息 STATE，心跳即状态：每 3 秒广播一次当前值，变化时立即广播
- 心跳同时解决节点发现、状态同步、丢包兜底、新节点追赶
- 255.255.255.255 是受限广播，路由器不转发，广播域天然等于局域网
"""

import json
import socket
import threading
import uuid

PORT = 31050          # 约定端口，必须落在内核 31001-31999 区间
MAX_TEXT = 8192       # 单条文本上限，超过 UDP 单包会分片，直接拒绝
HEARTBEAT = "3s"      # 心跳间隔，兼作发现/同步/兜底

MY_ID = uuid.uuid4().hex

_state = {"t": "", "v": 0, "id": ""}   # 当前共享值
_lock = threading.Lock()
_sock = None
_stop = threading.Event()
_thread = None


def _broadcast():
    """把当前状态发给全网段。同一 socket 收发，忽略发送异常（网络可能暂时不可用）。"""
    if _sock is None:
        return
    with _lock:
        payload = dict(_state)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        _sock.sendto(data, ("255.255.255.255", PORT))
    except OSError:
        pass


def _receive_loop():
    """后台守护线程：持续收广播包，LWW 比较后更新本地状态。"""
    while not _stop.is_set():
        try:
            data, _addr = _sock.recvfrom(MAX_TEXT + 4096)
        except socket.timeout:
            continue
        except OSError:
            if _stop.is_set():
                return
            continue

        try:
            msg = json.loads(data.decode("utf-8"))
            mid = str(msg["id"])
            mv = int(msg["v"])
            mt = str(msg["t"])
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            continue
        if len(mt) > MAX_TEXT or mid == MY_ID:
            continue  # 拒绝超大文本 + 丢弃自己的回环包

        with _lock:
            # LWW：先比逻辑时钟，平局用 node id 打破，保证全网一致收敛
            if (mv, mid) > (_state["v"], _state["id"]):
                _state.update(t=mt, v=mv, id=mid)


def state():
    """前端读取当前文本。"""
    with _lock:
        return {"text": _state["t"], "version": _state["v"]}


def write(text=""):
    """前端写入文本：本地时钟 +1，立即广播。"""
    text = str(text)[:MAX_TEXT]
    with _lock:
        _state["v"] += 1
        _state["t"] = text
        _state["id"] = MY_ID
    _broadcast()
    return {"ok": True, "version": _state["v"]}


def setup(ctx):
    global _sock, _thread

    # 幂等：ctx.port.acquire 只是账本登记，同 owner 重复申请仍返回同一端口，
    # 不会替我们关旧 socket。若 reload 走了非 teardown 路径（如上次 setup 半途
    # 失败），旧 _sock 仍占着 PORT，第二次 bind 必抛 EADDRINUSE。先清干净。
    teardown()

    port = ctx.port.acquire(preferred=PORT)
    if port != PORT:
        # 静默顺延会让本机脱离约定广播域，必须显式失败
        raise RuntimeError(f"约定端口 {PORT} 被占用（分配到 {port}），无法加入广播域")

    _sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # 重启后端口立即可复用
    _sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    _sock.settimeout(0.5)
    try:
        _sock.bind(("0.0.0.0", PORT))
    except OSError as e:
        _sock.close()
        _sock = None
        raise RuntimeError(
            f"无法绑定 UDP 端口 {PORT}（{e}）。"
            "通常是上一次加载的 socket 尚未释放，或设备上其他程序占用了该端口。"
        ) from e

    _stop.clear()
    _thread = threading.Thread(target=_receive_loop, name="lan-text-rx", daemon=True)
    _thread.start()

    ctx.route.get("/state", state)
    ctx.route.post("/write", write)
    ctx.task.every(HEARTBEAT, _broadcast, name="心跳广播")
    ctx.log.info(f"lan-text 已启动，端口 {PORT}，节点 {MY_ID[:8]}")


def teardown(ctx=None):
    """只清理自己创建的线程和 socket；路由/任务/端口由内核注册表自动撤销。"""
    global _sock, _thread
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=1.0)
        _thread = None
    if _sock is not None:
        _sock.close()
        _sock = None
