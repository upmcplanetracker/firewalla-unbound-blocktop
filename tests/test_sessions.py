"""The limit on pages open at once."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from textual_serve.server import Server

from blocktop import cli
from blocktop.sessions import NoFreeSession, SessionLimit


async def test_places_are_taken_and_given_back() -> None:
    limit = SessionLimit(2, wait=0)
    async with limit.hold(), limit.hold():
        assert not await limit.free()
        with pytest.raises(NoFreeSession):
            async with limit.hold():
                pass
        assert limit.active == 2  # the refused one took nothing
    assert limit.active == 0
    with pytest.raises(RuntimeError):
        async with limit.hold():
            raise RuntimeError
    assert limit.active == 0


async def test_waits_for_a_page_that_is_just_closing() -> None:
    limit = SessionLimit(1, wait=5)

    async def closing() -> None:
        async with limit.hold():
            await asyncio.sleep(0.3)

    task = asyncio.create_task(closing())
    await asyncio.sleep(0)
    async with limit.hold():  # a reload: the old page ends a moment later
        assert limit.active == 1
    await task


def test_busy_page() -> None:
    page = SessionLimit(3).busy_page("a <b>")
    assert "a &lt;b&gt; is open in 3 other pages" in page
    assert 'http-equiv="refresh"' in page
    assert "1 other page," in SessionLimit(1).busy_page("x")


async def test_web_server_applies_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("FW_SSH_KEY", "FW_KNOWN_HOSTS"):
        (tmp_path / name).write_text("x")
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("FW_HOST", "192.0.2.1")
    monkeypatch.setenv("WEB_ENABLED", "true")
    monkeypatch.setenv("WEB_BIND", "127.0.0.1:8084")
    monkeypatch.setenv("WEB_MAX_SESSIONS", "2")
    monkeypatch.setattr("blocktop.sessions.WAIT_SECONDS", 0.2)
    servers: list[Server] = []

    def serve(self: Server) -> None:
        servers.append(self)

    async def page(_self: Server, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        return ws

    monkeypatch.setattr(Server, "serve", serve)
    monkeypatch.setattr(Server, "handle_websocket", page)
    assert cli.main(["web"]) == 0
    app = await servers[0]._make_app()
    app.on_startup.clear()
    app.on_shutdown.clear()
    async with TestClient(TestServer(app)) as client:
        first = await client.ws_connect("/ws")
        async with client.get("/") as response:
            assert response.status == 200
        await client.ws_connect("/ws")
        async with client.get("/") as response:
            assert response.status == 503
            assert "open in 2 other pages" in await response.text()
        async with client.get("/ws", headers={"Upgrade": "websocket"}) as response:
            assert response.status == 503
        await first.close()
        async with client.get("/") as response:
            assert response.status == 200
        await client.ws_connect("/ws")
