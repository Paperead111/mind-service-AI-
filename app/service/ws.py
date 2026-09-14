"""WebSocket 连接管理：聊天通道 + 主动消息推送。"""
from fastapi import WebSocket

from app.logging_setup import get_logger

log = get_logger("service.ws")


class WSManager:
    def __init__(self):
        self.clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)
        log.info("WS 客户端接入（当前 %d）", len(self.clients))

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, payload: dict) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    async def broadcast_proactive(self, payload: dict) -> None:
        """主动消息推送（心跳引擎 on_send 回调）。"""
        await self.broadcast({**payload, "type": "proactive"})
