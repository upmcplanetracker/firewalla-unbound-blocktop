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
