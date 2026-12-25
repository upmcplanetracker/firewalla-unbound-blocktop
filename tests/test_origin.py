"""Which pages may open the web UI's websocket."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from textual_serve.server import Server

from blocktop import cli, origin

LAN = "192.0.2.5:8084"


@pytest.mark.parametrize(
    ("page", "host", "public"),
    [
        (None, LAN, ""),  # not a browser
        (f"http://{LAN}", LAN, ""),
        ("http://[2001:db8::5]:8084", "[2001:db8::5]:8084", ""),
        ("http://NAS.example", "nas.example:80", ""),
        ("https://ui.example", "ui.example", ""),  # TLS proxy that keeps Host
        ("https://ui.example", "127.0.0.1:8084", "https://ui.example"),  # proxy that changes it
        ("https://ui.example", "127.0.0.1:8084", "https://ui.example:443"),
        (f"http://{LAN}", LAN, "https://ui.example"),
    ],
)
def test_own_page_is_allowed(page: str | None, host: str, public: str) -> None:
    assert origin.allowed(page, host, public)


@pytest.mark.parametrize(
    "page",
    [
        "http://evil.example",
        "null",
        "",
        "http://192.0.2.5",  # another service on the same computer
        "http://192.0.2.5:9000",
        f"http://{LAN}.evil.example",
        f"http://{LAN}@evil.example",
        f"file://{LAN}",
        "http://[",
    ],
)
@pytest.mark.parametrize("public", ["", "https://ui.example"])
def test_other_pages_are_refused(page: str, public: str) -> None:
    assert not origin.allowed(page, LAN, public)


def test_web_server_checks_the_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("FW_SSH_KEY", "FW_KNOWN_HOSTS"):
        (tmp_path / name).write_text("x")
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("FW_HOST", "192.0.2.1")
    monkeypatch.setenv("WEB_ENABLED", "true")
    monkeypatch.setenv("WEB_BIND", "127.0.0.1:8084")
    monkeypatch.delenv("WEB_PUBLIC_URL", raising=False)
    servers: list[Server] = []

    def serve(self: Server) -> None:
        servers.append(self)

    monkeypatch.setattr(Server, "serve", serve)

    async def accept(_self: Server, _request: web.Request) -> str:
        return "accepted"

    monkeypatch.setattr(Server, "handle_websocket", accept)
    assert cli.main(["web"]) == 0

    def connect(page: str) -> object:
        request = make_mocked_request("GET", "/ws", headers={"Host": LAN, "Origin": page})
        return asyncio.run(servers[0].handle_websocket(request))

    assert connect(f"http://{LAN}") == "accepted"
    with pytest.raises(web.HTTPForbidden):
        connect("http://evil.example")
