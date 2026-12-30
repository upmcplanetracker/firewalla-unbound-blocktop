"""UI helpers and a headless Textual smoke test."""

from __future__ import annotations

import re
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text
from textual.widgets import DataTable

from blocktop import store
from blocktop.daemon import Daemon
from blocktop.store import ListCount
from blocktop.ui.app import BlocktopApp, LiveScreen, header_text, join_parts, view_bar
from blocktop.ui.data import Cooldown, Reader, bar, collapse, wrap
from tests.conftest import SAMPLE, block_line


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


def test_bar_and_wrap() -> None:
    assert bar(10, 10, width=4) == "████"
    assert bar(0, 10) == ""
    assert wrap("example.com", 20) == "example.com"
    assert wrap("very.long.tracker.example.com", 12) == "very.long.\ntracker.\nexample.com"
    assert wrap("▸ googlesyndication.com  +3", 22, "  ") == "▸ googlesyndication.\n  com  +3"
    assert wrap("▸ googlesyndication.com", 19, "  ") == "▸ googlesyndication\n  .com"
    assert wrap("a" * 25, 10) == "\n".join(["a" * 10, "a" * 10, "a" * 5])


async def test_bar_hidden_on_narrow_terminals(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="7")
    now = int(time.time())
    env.append(block_line(now - 30, "ads.example.com") + "\n")
    env.clock.now = now
    env.puller(env.conn()).pull()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        table = app.query_one("#t-1h")
        assert len(table.columns) == 4
        await pilot.resize_terminal(45, 40)
        await pilot.pause()
        assert len(table.columns) == 3
        assert table.row_count == 1


async def test_columns_sized_before_first_idle(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="7")
    now = int(time.time())
    env.append(block_line(now - 30, "ads.googlesyndication.com") + "\n")
    env.clock.now = now
    env.puller(env.conn()).pull()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.refresh_data()  # no await: nothing has had a chance to go idle
        table = app.query_one("#t-1h")
        widths = [c.get_render_width(table) - 2 * table.cell_padding for c in table.ordered_columns]
        assert widths[1] > len("Site / domain")  # not just the header width
        assert widths[3] == 12  # bar column visible


async def test_dashboard_smoke(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="20")
    now = int(time.time())
    # Real sample lines, re-stamped to "now" so they fall inside the 1h window.
    env.append(re.sub(r"^\[1797353\d{3}\]", f"[{now - 30}]", SAMPLE.read_text(), flags=re.M))
    env.clock.now = now
    conn = env.conn()
    env.puller(conn).pull()

    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        cols = [c.id for c in app.query(".col")]
        assert cols == ["c-1h", "c-24h", "c-7d"]  # 30d hidden: DAYS_KEEP_DATA=20
        table = app.query_one("#t-1h")
        assert table.row_count == 2  # grouped: rlcdn.com + reddit.com (3 domains, 9 lookups)
        await pilot.press("x")  # expand all into subdomain rows
        await pilot.pause()
        assert table.row_count > 2
        await pilot.press("g")  # flat list of full domains
        await pilot.pause()
        assert table.row_count == 3
        await pilot.press("g", "x")  # back to collapsed groups
        await pilot.pause()
        assert table.row_count == 2
        await pilot.press("4")
        assert app.view == "health"
        await pilot.press("1")
        await pilot.press("r")  # pull now: request only, stays on the dashboard
        await pilot.pause()
        assert not isinstance(app.screen, LiveScreen)
        assert app._bt_pull_timer is not None
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, LiveScreen)
        live = app.screen
        assert live.query_one("#live-table").row_count >= 1
        assert live.following_until > 0  # follows on open
        await pilot.press("f")
        assert live.following_until == 0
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


async def test_new_view_stats_and_allow(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    now = int(time.time())
    env.set_stats(1000, 100)
    env.clock.now = now - 7200
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    env.append(re.sub(r"^\[1797353\d{3}\]", f"[{now - 30}]", SAMPLE.read_text(), flags=re.M))
    env.set_stats(1180, 130)
    env.clock.now = now
    p.pull()

    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        title = str(app.query_one("#c-1h").border_title)
        assert "% of queries" in title  # 18 raw lines / 180 Unbound queries
        assert "10.0%" in title
        await pilot.press("4")
        await pilot.pause()
        health = str(app.query_one("#health-summary").render())
        assert "Blocked:      10.0% of queries" in health
        await pilot.press("5")
        await pilot.pause()
        assert app.view == "new"
        table = app.query_one("#new-table")
        assert table.row_count == 3  # every domain is new on a fresh database
        assert "Not much history" in str(app.query_one("#new-summary").render())
        await pilot.press("enter")
        await pilot.pause()
        assert type(app.screen).__name__ == "DrillScreen"
        assert "local_zone" in str(app.screen.query_one("#drill-allow").render())
        copied: list[str] = []
        app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
        await pilot.press("a")
        assert copied and "transparent" in copied[0] and copied[0].count("\n") == 2
        await pilot.press("escape")
        await pilot.press("e")  # export the New view
        await pilot.pause()
    exports = list(env.cfg.export_dir.glob("blocktop-new-*.json"))
    assert len(exports) == 1


def test_cooldown() -> None:
    t = [100.0]
    cd = Cooldown(5, clock=lambda: t[0])
    assert cd.ready()
    t[0] = 104.9
    assert not cd.ready()
    t[0] = 105.0
    assert cd.ready()


async def test_pull_key_mashing_requests_once(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.puller(conn).pull()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        notes: list[str] = []
        app.notify = lambda message, **_: notes.append(str(message))  # type: ignore[method-assign,assignment]
        await pilot.press("r", "r", "r", "r", "r")
        await pilot.pause()
        assert notes == ["pull requested"]
        await pilot.press("L")
        await pilot.pause()
        live = app.screen
        live.notify = lambda message, **_: notes.append(str(message))  # type: ignore[method-assign,assignment]
        await pilot.press("r", "r", "r")
        assert [n for n in notes if not n.startswith("follow on")] == ["pull requested"] * 2
    rows = conn.execute("SELECT COUNT(*) FROM pull_requests").fetchone()[0]
    assert rows == 1  # dashboard request still unclaimed: live request coalesced into it


async def test_trends_last_seen_and_allow_list(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow = tmp_path / "00-allow.conf"
    allow.write_text('server:\n    local-zone: "up.example." transparent\n')
    env = make_env(DEDUP_SECONDS="0", ALLOW_FILE=str(allow))
    now = int(time.time())
    lines = [block_line(now - 7300, "old.example")]  # history reaches past the previous hour
    lines += [block_line(now - 5000, "up.example", port=1)]
    lines += [block_line(now - 600 - i, "up.example", port=i) for i in range(3)]
    lines += [block_line(now - 4000 - i, "down.example", port=i) for i in range(5)]
    lines += [block_line(now - 300, "down.example")]
    env.append("".join(lines))
    env.clock.now = now
    conn = env.conn()
    env.puller(conn).pull()

    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("g")  # flat domains
        await pilot.pause()
        t = app.query_one("#t-1h")
        cells = {str(t.get_row_at(i)[1]): str(t.get_row_at(i)[2]) for i in range(t.row_count)}
        assert cells == {"up.example": "3 ▲", "down.example": "1 ▼"}
        assert all(
            "▲" not in str(c) for c in app.query_one("#t-7d").get_column_at(2)
        )  # no baseline
        await pilot.press("4")
        await pilot.pause()
        assert "Allow list (1): up.example" in str(app.query_one("#health-summary").render())
        await pilot.press("5")
        await pilot.pause()
        nt = app.query_one("#new-table")
        assert len(nt.columns) == 6  # incl. Last blocked
        await pilot.press("1")
        await pilot.pause()
        app.query_one("#t-1h").focus()
        await pilot.press("enter")  # first row: up.example (3)
        await pilot.pause()
        assert "Already in ALLOW_FILE" in str(app.screen.query_one("#drill-allow").render())


async def test_lists_view_drill_and_tags(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DEDUP_SECONDS="0", DAYS_KEEP_DATA="1")  # 2 columns: names fit
    fixtures = Path(__file__).parent / "fixtures" / "lists" / "nodedupe"
    for f in fixtures.glob("*.conf"):
        shutil.copy(f, Path(env.cfg.list_dir) / f.name)
    now = int(time.time())
    env.append(
        block_line(now - 60, "x.ads.example", zone="ads.example")
        + block_line(now - 50, "shared.example")
        + block_line(now - 40, "mal.example")
        + block_line(now - 30, "other.unlisted.example", zone="unlisted.example")
    )
    env.clock.now = now
    conn = env.conn()
    env.puller(conn).pull()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6")
        await pilot.pause()
        table = app.query_one("#lists-table")
        rows = [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]
        assert [r[0] for r in rows] == ["hagezi_pro", "oisd_big", "(unlisted)"]
        assert rows[0][1] == "1 · 25%" and rows[1][1] == "2 · 50%"
        assert "zones are in more than one list" in str(app.query_one("#lists-summary").render())
        await pilot.press("1", "g", "t")  # flat domains with list tags
        await pilot.pause()
        t1 = app.query_one("#t-1h")
        labels = {str(t1.get_row_at(i)[1]) for i in range(t1.row_count)}
        assert "shared.example · oisd_big" in labels and "other.unlisted.example" in labels
        app.query_one("#t-1h").focus()
        for i in range(t1.row_count):
            if str(t1.get_row_at(i)[1]).startswith("shared.example"):
                t1.move_cursor(row=i)
        await pilot.press("enter")
        await pilot.pause()
        text = str(app.screen.query_one("#drill-lists").render())
        assert text == "Lists: oisd_big (used), hagezi_pro"


def test_view_bar_menu_style() -> None:
    bar_text = view_bar("health", "#FFA62B")
    assert bar_text.plain == (
        " 1 Domains  │  2 Clients  │  3 TLDs  │  4 Health  │  5 New  │  6 Lists  │  7 Hours "
    )
    keys = [s for s in bar_text.spans if "#FFA62B" in str(s.style)]
    assert len(keys) == 7  # every number in the footer key colour
    active = [bar_text.plain[s.start : s.end] for s in bar_text.spans if "reverse" in str(s.style)]
    assert active == [" 4", " Health "]


async def test_lists_view_on_unmigrated_db(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    conn.execute("DROP TABLE zone_owner")  # UI newer than the DB the daemon left behind
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 30)) as pilot:
        await pilot.press("6")
        await pilot.pause()
        assert app.query_one("#lists-table").row_count == 0


async def test_symbol_legend_and_help(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 30)) as pilot:
        await pilot.pause()
        legend = app.query_one("#legend")
        assert legend.display and "▲" in str(legend.render()) and "★" in str(legend.render())
        await pilot.press("4")
        await pilot.pause()
        assert not legend.display  # only under the Domains / TLDs columns
        await pilot.press("question_mark")
        await pilot.pause()
        assert "Symbols" in app.screen.query_one("#help-body Static").render().plain


async def test_github_link_only_when_it_fits(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    app = BlocktopApp(env.cfg)
    copied: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        views = app.query_one("#views")
        line = views.render_line(0).text
        assert line.rstrip().endswith("upmcplanetracker github")
        await pilot.click("#views", offset=(line.index("upmcplanetracker") + 2, 0))
        await pilot.pause()
        assert copied == ["https://github.com/upmcplanetracker"]
        await pilot.resize_terminal(45, 40)
        await pilot.pause()
        assert "github" not in "".join(views.render_line(y).text for y in range(views.size.height))


@pytest.mark.parametrize(("name", "shown"), [("Gold Plus", "Gold Plus"), ("", "Firewalla")])
def test_header_shows_firewalla_name(make_env, name: str, shown: str) -> None:  # type: ignore[no-untyped-def]
    env = make_env(FW_NAME=name)
    env.conn()
    text = header_text(Reader(env.cfg)).plain
    assert f"{shown} (192.168.1.1)" in text


async def test_live_follows_on_open(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(LIVE_POLL_SECONDS="5")
    env.clock.now = int(time.time())
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=threading.Event())
    d.next_pull = int(env.clock.now) + 3600  # only on-demand pulls in this test
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        env.append(block_line(int(env.clock.now) - 10, "first.example.com") + "\n")
        await pilot.press("L")
        await pilot.pause()
        d.tick()  # serves the request made on open
        screen = app.screen
        assert isinstance(screen, LiveScreen)
        screen.refresh_live()
        assert screen.query_one("#live-table", DataTable).row_count == 1

        env.append(block_line(int(env.clock.now) - 5, "second.example.com") + "\n")
        env.clock.now += 10
        await pilot.pause(5.5)  # one follow interval
        d.tick()
        screen.refresh_live()
        assert screen.query_one("#live-table", DataTable).row_count == 2

        await pilot.press("L")  # already open: no second screen
        await pilot.pause()
        assert app.screen is screen
        await pilot.press("escape")
        await pilot.pause()
        assert screen.following_until == 0


async def test_lookup_off_in_tld_view(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    now = int(time.time())
    env.append(block_line(now - 30, "ads.example.com") + "\n")
    env.clock.now = now
    env.puller(env.conn()).pull()
    app = BlocktopApp(env.cfg)
    looked: list[str] = []
    notes: list[str] = []
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.action_lookup = looked.append  # type: ignore[method-assign]
        app.notify = lambda message, **_: notes.append(str(message))  # type: ignore[method-assign,assignment]
        app.query_one("#t-1h", DataTable).focus()
        await pilot.press("o")  # Domains view: looks up the site
        await pilot.press("3")
        await pilot.pause()
        app.query_one("#t-1h", DataTable).focus()
        await pilot.press("o")  # TLDs view: no lookup for "com"
        await pilot.pause()
    assert looked == ["example.com"]  # grouped by site by default
    assert notes == ["lookups work on sites and domains, not TLDs"]


def test_header_wraps_between_items(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn()
    reader = Reader(env.cfg)
    wide = header_text(reader).plain
    assert "\n" not in wide
    items = wide.split("  │ ")
    narrow = header_text(reader, 40).plain
    lines = narrow.split("\n")
    assert len(lines) > 1
    # every item survives intact on one line: breaks only happen at separators
    for item in items:
        assert any(item.strip() in line for line in lines), item
    assert all(not line.rstrip().endswith("│") for line in lines)


def test_join_parts_fits_width() -> None:
    parts = [Text("a" * 10), Text("b" * 10), Text("c" * 10)]
    assert join_parts(parts).plain == "aaaaaaaaaa  │ bbbbbbbbbb  │ cccccccccc"
    assert join_parts(parts, 28).plain == "aaaaaaaaaa  │ bbbbbbbbbb\n cccccccccc"


def test_unlisted_row_hidden_while_tiny() -> None:
    show = BlocktopApp._bt_show_unlisted

    def counts(unlisted: int, listed: int) -> dict:
        return {
            "24h": {
                "": ListCount("", "(unlisted)", False, unlisted, 1, 0),
                "a.conf": ListCount("a.conf", "a", False, listed, 1, 0),
            }
        }

    def app(pct: int):
        return SimpleNamespace(cfg=SimpleNamespace(lists_unlisted_min_pct=pct))

    big = counts(12, 19_868)
    totals = {"24h": 19_880}
    assert not show(app(1), big, totals)
    assert show(app(0), big, totals)  # 0 = always
    assert show(app(1), counts(500, 19_380), totals)
    assert not show(app(0), {"24h": {}}, {"24h": 0})  # nothing unlisted: nothing to show


async def test_timers_that_fire_during_shutdown_do_nothing(make_env) -> None:  # type: ignore[no-untyped-def]
    """The screens go before the timers; a refresh in between raised ScreenStackError."""
    env = make_env()
    env.conn()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.pause()
    app._bt_tick_header()
    app._bt_auto_refresh()
    app.refresh_data()
