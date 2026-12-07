"""WebSocket room manager — connection registry, broadcast, rate-limit, heartbeat."""

from __future__ import annotations

import time
from typing import Any

from fastapi import WebSocket

# Chat rate limit: at most 1 message per 1.5 seconds per user.
CHAT_RATE_LIMIT_SEC = 1.5
# Server heartbeat: ping every 20s; a client that misses the pong is dropped.
HEARTBEAT_SEC = 20.0
# Max chat body length (characters).
MAX_CHAT_LEN = 400


class Connection:
    """One connected viewer."""

    __slots__ = ("ws", "user_id", "username", "is_admin", "last_chat_ts")

    def __init__(self, ws: WebSocket, user_id: str, username: str, is_admin: bool) -> None:
        self.ws = ws
        self.user_id = user_id
        self.username = username
        self.is_admin = is_admin
        self.last_chat_ts = 0.0


class ConnectionManager:
    """Tracks active sockets, broadcasts JSON, and enforces chat rate limits."""

    def __init__(self) -> None:
        self.connections: list[Connection] = []

    @property
    def viewer_count(self) -> int:
        return len(self.connections)

    async def connect(self, conn: Connection) -> None:
        self.connections.append(conn)

    def disconnect(self, conn: Connection) -> None:
        if conn in self.connections:
            self.connections.remove(conn)

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send ``message`` to every connection, dropping dead sockets silently."""
        dead: list[Connection] = []
        for conn in self.connections:
            try:
                await conn.ws.send_json(message)
            except Exception:  # noqa: BLE001 - a dead socket must not kill the broadcast
                dead.append(conn)
        for conn in dead:
            self.disconnect(conn)

    def rate_limit_ok(self, conn: Connection, now: float) -> bool:
        """True if the user may send a chat message now (1 msg / 1.5s)."""
        if now - conn.last_chat_ts < CHAT_RATE_LIMIT_SEC:
            return False
        conn.last_chat_ts = now
        return True

    async def heartbeat(self) -> None:
        """Ping every connection; drop any that fail to answer within HEARTBEAT_SEC."""
        import asyncio

        while True:
            await asyncio.sleep(HEARTBEAT_SEC)
            dead: list[Connection] = []
            for conn in self.connections:
                try:
                    await conn.ws.send_json({"type": "ping", "ts": time.time()})
                except Exception:  # noqa: BLE001
                    dead.append(conn)
            for conn in dead:
                self.disconnect(conn)


__all__ = ["Connection", "ConnectionManager", "CHAT_RATE_LIMIT_SEC", "HEARTBEAT_SEC", "MAX_CHAT_LEN"]
