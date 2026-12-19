"""Header "next:" with date + countdown, and the footer flash on a key press."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from blocktop.ui.app import (
    KEY_FLASH_SECONDS,
    BlocktopApp,
    FooterKey,  # type: ignore[attr-defined]
)
from blocktop.ui.data import fmt_next

NY = ZoneInfo("America/New_York")


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=NY).timestamp())


@pytest.mark.parametrize(
    ("now", "nxt", "shown"),
    [
        ("2026-12-17 10:48:00", "2026-12-17 11:00:00", "11:00 (12 m)"),
        ("2026-12-17 10:59:30", "2026-12-17 11:00:00", "11:00 (1 m)"),  # never "0 m"
        ("2026-12-17 23:30:00", "2026-12-18 00:15:00", "tomorrow 00:15 (45 m)"),
        ("2026-12-17 10:00:00", "2026-12-19 04:00:00", "Dec 19 04:00 (42 h 0 m)"),
        ("2026-12-17 10:00:00", "2026-12-17 11:05:00", "11:05 (1 h 5 m)"),
        ("2026-12-17 11:01:00", "2026-12-17 11:00:00", "11:00 (due)"),
    ],
)
def test_fmt_next(now: str, nxt: str, shown: str) -> None:
    assert fmt_next(at(nxt), at(now), NY) == shown


def test_fmt_next_unknown() -> None:
    assert fmt_next(None, 0, NY) == "—"


async def test_pressed_key_lights_up_in_footer(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("p")  # pause: harmless
        lit = [k.action for k in app.screen.query(FooterKey) if k.has_class("-pressed")]
        assert lit == ["pause"]
        await asyncio.sleep(KEY_FLASH_SECONDS + 0.3)
        await pilot.pause()
        assert not [k for k in app.screen.query(FooterKey) if k.has_class("-pressed")]


async def test_pause_is_shown_until_resumed(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def pause_lit() -> bool:
        return any(k.has_class("-on") for k in app.screen.query(FooterKey) if k.action == "pause")

    def header() -> str:
        return str(app.query_one("#status").render())

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert not pause_lit() and "PAUSED" not in header()
        await pilot.press("p")
        await asyncio.sleep(KEY_FLASH_SECONDS + 0.3)  # outlasts the key-press flash
        await pilot.pause()
        assert pause_lit() and "⏸ PAUSED" in header()
        await pilot.press("p")
        await pilot.pause()
        assert not pause_lit() and "PAUSED" not in header()


async def test_group_and_expand_are_lit_while_on(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def lit() -> set[str]:
        return {k.action for k in app.screen.query(FooterKey) if k.has_class("-on")}

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert lit() == {"group"}  # grouped by site is the default
        await pilot.press("x")
        await pilot.pause()
        assert lit() == {"group", "expand"}
        await pilot.press("g")  # flat list: nothing to expand
        await pilot.pause()
        assert lit() == set()
        await pilot.press("g", "x")  # grouped again, collapsed again
        await pilot.pause()
        assert lit() == {"group"}


async def test_filter_shows_esc_back_first(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def footer() -> list[tuple[str, str]]:
        return [(k.key_display, k.description) for k in app.screen.query(FooterKey)]

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert ("esc", "Back") not in footer()
        await pilot.press("slash", "a")
        await pilot.pause()
        assert footer()[0] == ("esc", "Back")  # bottom-left, like Help's "esc Exit"
        assert app.filter == "a"
        await pilot.press("escape")
        await pilot.pause()
        assert app.filter == "" and not app.query_one("#filter").display
        assert ("esc", "Back") not in footer()


async def test_maximize_shows_esc_back(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def footer() -> list[str]:
        return [f"{k.key_display} {k.description}" for k in app.screen.query(FooterKey)]

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert "esc Back" not in footer()
        app.screen.action_maximize()  # what the palette's Maximize does
        await pilot.pause()
        assert app.screen.maximized is not None
        assert footer()[0] == "esc Back"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.maximized is None
        assert "esc Back" not in footer()


async def test_ctrl_k_toggles_keys_panel(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def keys_key() -> FooterKey:
        return next(k for k in app.screen.query(FooterKey) if k.action == "toggle_keys")

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        first = next(iter(app.screen.query(FooterKey)))
        assert (first.key_display, first.description) == ("^k", "Keys")  # bottom-left
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert app.screen.query("HelpPanel") and keys_key().has_class("-on")
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert not app.screen.query("HelpPanel") and not keys_key().has_class("-on")


async def test_palette_has_no_screenshot_quit_or_keys(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        titles = [c.title for c in app.get_system_commands(app.screen)]
        assert "Screenshot" not in titles and "Quit" not in titles and "Keys" not in titles


async def test_esc_still_clears_filter_from_the_table(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("slash", "a", "b")
        app.query_one("#tops DataTable").focus()  # filter applied, box no longer focused
        await pilot.pause()
        assert app.filter == "ab"
        await pilot.press("escape")
        await pilot.pause()
        assert app.filter == ""


async def test_ctrl_f_toggles_maximize(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)

    def max_key() -> FooterKey:
        return next(k for k in app.screen.query(FooterKey) if k.action == "toggle_maximize")

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert not max_key().has_class("-on")
        await pilot.press("ctrl+f")
        await pilot.pause()
        assert app.screen.maximized is not None and max_key().has_class("-on")
        await pilot.press("ctrl+f")
        await pilot.pause()
        assert app.screen.maximized is None and not max_key().has_class("-on")
        await pilot.press("enter")  # Enter must never maximize (why not ^m)
        await pilot.pause()
        assert app.screen.maximized is None


async def test_footer_labels_say_what_they_act_on(make_env) -> None:  # type: ignore[no-untyped-def]
    """`r` pulls block data, `u` updates blocklists: the footer must not leave that to guesswork."""
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(80, 40)) as pilot:  # phone-ish width: wraps onto rows
        await pilot.pause()
        labels = {k.action: str(k.description) for k in app.query("ToggleFooter FooterKey")}
        assert labels["pull_now"] == "Pull latest blocks"
        assert labels["group"] == "Group by site"
        footer = app.query_one("ToggleFooter")
        assert all(
            k.region.right <= footer.region.right for k in app.query("ToggleFooter FooterKey")
        )
