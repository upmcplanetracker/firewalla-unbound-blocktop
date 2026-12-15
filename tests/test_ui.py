"""UI helpers and a headless Textual smoke test."""

from __future__ import annotations

from blocktop import store
from blocktop.ui.app import BlocktopApp, LiveScreen
from blocktop.ui.data import bar, collapse, truncate
from tests.conftest import SAMPLE


def test_collapse_consecutive() -> None:
    rows = [
        (10, "a.x", "x", "A", "c"),
        (9, "a.x", "x", "A", "c"),
        (8, "a.x", "x", "AAAA", "c"),
        (7, "b.x", "x", "A", "c"),
        (6, "a.x", "x", "A", "c"),
    ]
    assert [(r[1], r[3], r[4]) for r in collapse(rows)] == [
        ("a.x", "A", 2),
        ("a.x", "AAAA", 1),
        ("b.x", "A", 1),
        ("a.x", "A", 1),
    ]


def test_bar_and_truncate() -> None:
    assert bar(10, 10, width=4) == "████"
    assert bar(0, 10) == ""
    assert truncate("very.long.tracker.example.com", 12) == "…example.com"


async def test_dashboard_smoke(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="20")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    env.clock.now = __import__("time").time()  # windows are relative to wall clock in the UI
    # Shift sample timestamps to "now" so they fall inside the 1h window.
    p = env.puller(conn)
    p.pull()
    conn.execute("UPDATE hits SET bucket = bucket + ?", (int(env.clock.now) - 1797353713,))
    conn.execute("UPDATE live_events SET ts = ts + ?", (int(env.clock.now) - 1797353713,))

    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        cols = [c.id for c in app.query(".col")]
        assert cols == ["c-1h", "c-24h", "c-7d"]  # 30d hidden: DAYS_KEEP_DATA=20
        table = app.query_one("#t-1h")
        assert table.row_count == 3  # 3 domains, 9 blocked lookups
        await pilot.press("4")
        assert app.view == "health"
        await pilot.press("1")
        await pilot.press("r")
        await pilot.pause()
        assert isinstance(app.screen, LiveScreen)
        live = app.screen
        assert live.query_one("#live-table").row_count >= 1
        await pilot.press("f")
        assert live.following_until > 0
        live.following_until = 1  # simulate LIVE_FOLLOW_MAX_MINUTES elapsed
        live.refresh_live()
        assert live.following_until == 0
        await pilot.press("slash")
        await pilot.press("w", "3")
        await pilot.pause()
        lt = live.query_one("#live-table")
        assert lt.row_count >= 1
        assert all("w3" in str(lt.get_row_at(i)[1]) for i in range(lt.row_count))
        await pilot.press("escape")  # hide filter
        await pilot.press("escape")  # leave live
        assert not isinstance(app.screen, LiveScreen)
    assert store.claim_pull_requests(conn, int(env.clock.now)) == "manual"
