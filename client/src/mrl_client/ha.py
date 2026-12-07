"""Minimal Home Assistant websocket client for the music_reactive commands."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import websockets


class AuthError(Exception):
    pass


class CommandError(Exception):
    pass


def websocket_url(url: str) -> str:
    url = url.rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://") :]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://") :]
    elif not url.startswith(("ws://", "wss://")):
        url = "ws://" + url
    if not url.endswith("/api/websocket"):
        url += "/api/websocket"
    return url


class HAConnection:
    """One authenticated websocket connection."""

    def __init__(self, url: str, token: str) -> None:
        self._url = websocket_url(url)
        self._token = token
        self._ws: Any = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self.ended: asyncio.Queue[tuple[int, str]] = asyncio.Queue()
        self.ha_version = ""

    async def connect(self) -> None:
        self._ws = await websockets.connect(self._url, max_size=2**22, ping_interval=20)
        hello = json.loads(await self._ws.recv())
        self.ha_version = hello.get("ha_version", "")
        await self._ws.send(json.dumps({"type": "auth", "access_token": self._token}))
        reply = json.loads(await self._ws.recv())
        if reply.get("type") != "auth_ok":
            await self._ws.close()
            raise AuthError(reply.get("message", "authentication failed"))
        self._reader = asyncio.create_task(self._read())

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()

    @property
    def closed(self) -> bool:
        return self._reader is None or self._reader.done()

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if msg.get("type") == "result":
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if msg.get("success"):
                            fut.set_result(msg.get("result"))
                        else:
                            err = msg.get("error", {})
                            fut.set_exception(CommandError(f"{err.get('code')}: {err.get('message')}"))
                    elif not msg.get("success"):
                        # an unacknowledged frame failed: its session is gone
                        await self.ended.put((-1, msg.get("error", {}).get("code", "error")))
                elif msg.get("type") == "event" and "ended" in msg.get("event", {}):
                    await self.ended.put((msg["id"], msg["event"]["ended"]))
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("connection closed"))
            self._pending.clear()

    def _next(self) -> int:
        self._id += 1
        return self._id

    async def call(self, msg_type: str, **data: Any) -> Any:
        msg_id = self._next()
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        await self._ws.send(json.dumps({"id": msg_id, "type": msg_type, **data}))
        return await asyncio.wait_for(fut, 10)

    async def send(self, msg_type: str, **data: Any) -> None:
        """Fire and forget (frames)."""
        await self._ws.send(json.dumps({"id": self._next(), "type": msg_type, **data}))
