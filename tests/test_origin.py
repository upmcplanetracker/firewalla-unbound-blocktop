"""Which pages may open the web UI's websocket."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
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


@pytest.mark.parametrize(
    "host",
    [
        LAN,
        "192.0.2.5",
        "[2001:db8::5]:8084",
        "localhost:8084",
        "nas",
        "NAS.lan:8084",
        "nas.lan.",
        "ui.home.arpa",
        "ui.internal:8084",
    ],
)
def test_private_names_and_addresses_may_be_used(host: str) -> None:
    assert origin.host_allowed(host)


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "evil.example:8084",
        "evil.example.",
        "192.0.2.5.evil.example",
        "nas.lan.evil.example",
        "",
        ":8084",
        "[::1",
        "user@evil.example",
    ],
)
def test_public_names_are_refused_unless_configured(host: str) -> None:
    assert not origin.host_allowed(host)
    assert not origin.host_allowed(host, "https://ui.example", ("ui.example", "*.p1.example"))
    assert origin.host_allowed(host, names=("*",))


@pytest.mark.parametrize(
    ("host", "public", "names", "ok"),
    [
        ("ui.example", "https://ui.example", (), True),
        ("ui.example:8443", "https://ui.example:8443", (), True),
        ("UI.example", "", ("ui.example",), True),
        ("a.p1.example", "", ("*.p1.example",), True),
        ("a.b.p1.example", "", ("*.p1.example",), True),
        ("p1.example", "", ("*.p1.example",), False),
        ("evilp1.example", "", ("*.p1.example",), False),
        ("ui.example.evil.example", "https://ui.example", ("ui.example",), False),
    ],
)
def test_configured_names(host: str, public: str, names: tuple[str, ...], ok: bool) -> None:
    assert origin.host_allowed(host, public, names) is ok


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Server:
    """The web UI's server as ``web`` sets it up, not listening; WEB_ALLOWED_HOSTS is set."""
    for name in ("FW_SSH_KEY", "FW_KNOWN_HOSTS"):
        (tmp_path / name).write_text("x")
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("FW_HOST", "192.0.2.1")
    monkeypatch.setenv("WEB_ENABLED", "true")
    monkeypatch.setenv("WEB_BIND", "127.0.0.1:8084")
    monkeypatch.setenv("WEB_ALLOWED_HOSTS", "ui.example, *.p1.example")
    monkeypatch.delenv("WEB_PUBLIC_URL", raising=False)
    servers: list[Server] = []

    def serve(self: Server) -> None:
        servers.append(self)

    monkeypatch.setattr(Server, "serve", serve)
    assert cli.main(["web"]) == 0
    return servers[0]


async def _status(server: Server, path: str, host: str) -> int:
    app = await server._make_app()
    app.on_startup.clear()
    app.on_shutdown.clear()
    async with TestClient(TestServer(app)) as client:
        # As a rebound page sends it: Host and Origin both name the attacker's site.
        headers = {"Host": host, "Origin": f"http://{host}"}
        async with client.get(path, headers=headers) as response:
            return response.status


@pytest.mark.parametrize("path", ["/", "/ws", "/static/js/textual.js", "/api/summary"])
async def test_a_rebound_page_gets_nothing(server: Server, path: str) -> None:
    assert await _status(server, path, "evil.example:8084") == 403


@pytest.mark.parametrize("host", [LAN, "nas.lan:8084", "ui.example", "a.p1.example"])
async def test_known_names_get_the_page(server: Server, host: str) -> None:
    assert await _status(server, "/", host) == 200


def test_web_server_checks_the_origin(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    async def accept(_self: Server, _request: web.Request) -> str:
        return "accepted"

    monkeypatch.setattr(Server, "handle_websocket", accept)

    def connect(page: str) -> object:
        request = make_mocked_request("GET", "/ws", headers={"Host": LAN, "Origin": page})
        return asyncio.run(server.handle_websocket(request))

    assert connect(f"http://{LAN}") == "accepted"
    with pytest.raises(web.HTTPForbidden):
        connect("http://evil.example")
