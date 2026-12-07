import asyncio
import json

import pytest
import websockets
from mrl_client.ha import AuthError, HAConnection


async def _fake_ha(ws, *, close_after_auth=False, accept=True):
    await ws.send(json.dumps({"type": "auth_required", "ha_version": "test"}))
    await ws.recv()
    if not accept:
        await ws.send(json.dumps({"type": "auth_invalid", "message": "bad token"}))
        return
    await ws.send(json.dumps({"type": "auth_ok", "ha_version": "test"}))
    if close_after_auth:
        await ws.close()  # what HA does when it restarts
        return
    async for raw in ws:
        msg = json.loads(raw)
        await ws.send(json.dumps({"id": msg["id"], "type": "result", "success": True, "result": {}}))


async def _serve(handler):
    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


async def test_closed_connection_becomes_connection_error():
    server, url = await _serve(lambda ws: _fake_ha(ws, close_after_auth=True))
    async with server:
        conn = HAConnection(url, "token")
        await conn.connect()
        await asyncio.sleep(0.1)
        assert conn.closed
        with pytest.raises(ConnectionError):
            await conn.call("music_reactive/start")
        with pytest.raises(ConnectionError):
            await conn.send("music_reactive/frame", session_id=1, i=0.5)
        await conn.close()


async def test_auth_rejected_and_call_ok():
    server, url = await _serve(lambda ws: _fake_ha(ws, accept=False))
    async with server:
        with pytest.raises(AuthError):
            await HAConnection(url, "token").connect()
    server, url = await _serve(_fake_ha)
    async with server:
        conn = HAConnection(url, "token")
        await conn.connect()
        assert await conn.call("music_reactive/start") == {}
        await conn.close()


async def test_unreachable_is_oserror():
    with pytest.raises(OSError):
        await HAConnection("http://127.0.0.1:9", "token").connect()
