"""WebSocket 透传（可选能力）。

上游若使用 WebSocket，普通 HTTP 反代是不够的，这里做一次双向管道：
浏览器 <-> 本服务 <-> 上游 ws/wss。
未安装 websockets 时自动降级为「关闭连接」，不影响主流程。
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

LOG = logging.getLogger("rp.ws")

try:  # pragma: no cover - 依赖可选
    import websockets
    from websockets.exceptions import ConnectionClosed, WebSocketException

    HAS_WEBSOCKETS = True
except Exception:  # pragma: no cover
    websockets = None  # type: ignore
    HAS_WEBSOCKETS = False
    ConnectionClosed = Exception  # type: ignore
    WebSocketException = Exception  # type: ignore


def _connect_kwargs(subprotocols: Optional[Iterable[str]], headers) -> dict:
    kwargs: dict = {
        "max_size": None,
        "max_queue": None,
        "ping_interval": 20,
        "ping_timeout": 20,
        "close_timeout": 5,
        "open_timeout": 20,
    }
    if subprotocols:
        kwargs["subprotocols"] = list(subprotocols)
    if headers:
        kwargs["additional_headers"] = dict(headers)
    return kwargs


async def tunnel(ws, target_url: str, headers=None, subprotocols=None) -> None:
    """在 FastAPI WebSocket 与上游之间搬运消息。"""
    if not HAS_WEBSOCKETS:
        await ws.close(code=1011)
        return

    try:
        connector = websockets.connect(target_url, **_connect_kwargs(subprotocols, headers))
    except TypeError:  # 旧版参数名不同
        connector = websockets.connect(
            target_url,
            subprotocols=list(subprotocols) if subprotocols else None,
            extra_headers=dict(headers) if headers else None,
            max_size=None,
        )

    try:
        remote = await connector
    except Exception as exc:  # 上游拒绝握手
        LOG.warning("ws upstream handshake failed: %s", exc)
        try:
            await ws.close(code=1002)
        except Exception:
            pass
        return

    try:
        import anyio

        async def client_to_remote() -> None:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    await remote.close(msg.get("code") or 1000)
                    return
                if msg.get("text") is not None:
                    await remote.send(msg["text"])
                elif msg.get("bytes") is not None:
                    await remote.send(msg["bytes"])

        async def remote_to_client() -> None:
            while True:
                data = await remote.recv()
                if isinstance(data, (bytes, bytearray)):
                    await ws.send_bytes(bytes(data))
                else:
                    await ws.send_text(data)

        async def runner(fn) -> None:
            try:
                await fn()
            except (ConnectionClosed, WebSocketException):
                pass
            except Exception as exc:
                LOG.debug("ws pump end: %r", exc)
            finally:
                # 任一侧断开即结束整个隧道
                tg.cancel_scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(runner, client_to_remote)
            tg.start_soon(runner, remote_to_client)
    finally:
        try:
            await remote.close()
        except Exception:
            pass
