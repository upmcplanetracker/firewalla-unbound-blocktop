"""Reputation lookup links: URL building, the parent chain, config and the UI actions."""

from __future__ import annotations

import time

import pytest

from blocktop import config
from blocktop.lookup import DEFAULT_LOOKUP_URL, lookup_chain, lookup_url
from blocktop.ui.app import BlocktopApp, DrillScreen, lookup_links
from tests.conftest import block_line


def test_lookup_url_and_chain() -> None:
    assert lookup_url(DEFAULT_LOOKUP_URL, "A.NYTimes.com.") == (
        "https://www.talosintelligence.com/reputation_center/lookup?search=a.nytimes.com"
    )
    assert lookup_url(DEFAULT_LOOKUP_URL, "x';alert(1)//.com") is None
    assert lookup_url("", "nytimes.com") is None
    assert lookup_chain("a.b.nytimes.com") == ["a.b.nytimes.com", "b.nytimes.com", "nytimes.com"]
    assert lookup_chain("x.example.co.uk") == ["x.example.co.uk", "example.co.uk"]
    assert lookup_chain("nytimes.com") == ["nytimes.com"]


def test_lookup_config() -> None:
    def load(**env: str) -> config.Config:
        return config.load({"FW_HOST": "192.168.1.1", **env}, require_ssh=False)

    assert load().lookup_url == DEFAULT_LOOKUP_URL
    vt = "https://www.virustotal.com/gui/domain/{domain}"
    assert load(LOOKUP_URL=vt).lookup_url == vt
    assert load(LOOKUP_URL="off").lookup_url == ""
    with pytest.raises(config.ConfigError, match="LOOKUP_URL"):
        load(LOOKUP_URL="javascript:alert({domain})")
    with pytest.raises(config.ConfigError, match="LOOKUP_URL"):
        load(LOOKUP_URL="https://example.com/no-placeholder")


def test_lookup_links_markup() -> None:
    plain = lookup_links(DEFAULT_LOOKUP_URL, "a.nytimes.com").plain
    assert plain == "Look up (click, or o for the first): a.nytimes.com · nytimes.com"


async def test_o_key_and_drill_click(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="1")
    now = int(time.time())
    env.append(block_line(now - 30, "a.nytimes.com", zone="nytimes.com"))
    env.clock.now = now
    env.puller(env.conn()).pull()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        copied: list[str] = []
        opened: list[str] = []
        app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
        app.open_url = lambda url, **_: opened.append(url)  # type: ignore[method-assign,assignment]
        await pilot.pause()
        app.query_one("#t-1h").focus()
        await pilot.press("o")  # site row: nytimes.com (terminal: copied)
        assert copied == [lookup_url(DEFAULT_LOOKUP_URL, "nytimes.com")]
        await pilot.press("g", "enter")  # flat list → drill into a.nytimes.com
        await pilot.pause()
        assert isinstance(app.screen, DrillScreen)
        await pilot.click("#drill-lookup", offset=(40, 0))  # first link: a.nytimes.com
        assert copied[-1] == lookup_url(DEFAULT_LOOKUP_URL, "a.nytimes.com")
        type(app).is_web = property(lambda self: True)  # type: ignore[assignment,method-assign]
        try:
            await pilot.press("o")
        finally:
            del type(app).is_web
        assert opened == [lookup_url(DEFAULT_LOOKUP_URL, "a.nytimes.com")]
