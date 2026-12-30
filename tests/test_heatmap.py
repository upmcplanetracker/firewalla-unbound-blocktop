"""Hours view: the grid, its shades, DST days, and the view itself."""

from __future__ import annotations

import csv
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from textual.widgets import DataTable, Static

from blocktop import heatmap, store
from blocktop.ui.app import BlocktopApp, ClientScreen, DrillScreen, HourScreen
from blocktop.ui.data import Reader
from tests.conftest import T0, acl_line, block_line

NY = ZoneInfo("America/New_York")
H = 3600


def at(text: str, tz: ZoneInfo = NY) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=tz).timestamp())


def test_days_and_hours_are_local() -> None:
    now = at("2026-12-30T17:36")
    quarters = {at("2026-12-30T00:00"): 1, at("2026-12-30T03:45"): 5, at("2026-12-29T23:45"): 7}
    days = heatmap.build(quarters, now, 2, NY, at("2026-12-29T05:30"))
    assert [str(d.day) for d in days] == ["2026-12-30", "2026-12-29"]
    today, yesterday = ([c.count if c else "skip" for c in d.cells] for d in days)
    assert today[:5] == [1, 0, 0, 5, 0]
    assert today[17] == 0 and today[18:] == [None] * 6  # still to come
    assert yesterday[:6] == [None] * 5 + [0]  # before the history starts
    assert yesterday[23] == 7
    assert (days[0].total, days[1].total) == (6, 7)
    assert days[0].cells[3] == heatmap.Cell(at("2026-12-30T03:00"), at("2026-12-30T04:00"), 5)


def test_dst_days() -> None:
    spring = heatmap.build({}, at("2026-03-08T12:00"), 1, NY, 0)[0]
    assert spring.cells[2] is None
    one, three = spring.cells[1], spring.cells[3]
    assert one and three and one.end == three.start
    first = at("2026-11-01T01:00")
    autumn = heatmap.build({first: 2, first + H: 3}, at("2026-11-01T12:00"), 1, NY, 0)[0]
    twice = autumn.cells[1]
    assert twice == heatmap.Cell(first, first + 2 * H, 5)


def test_a_time_zone_that_is_not_whole_hours() -> None:
    tz = ZoneInfo("Asia/Kolkata")
    start = at("2026-12-30T07:00", tz)
    day = heatmap.build({start: 1, start + 2700: 2, start + H: 4}, start + 5 * H, 1, tz, 0)[0]
    assert [c.count for c in day.cells[6:9] if c] == [0, 3, 4]


def test_averages_leave_out_the_running_hour() -> None:
    now = at("2026-12-30T01:30")
    quarters = {at("2026-12-30T00:00"): 10, at("2026-12-29T00:00"): 20, at("2026-12-30T01:00"): 99}
    days = heatmap.build(quarters, now, 2, NY, at("2026-12-29T00:00"))
    average = heatmap.averages(days, now)
    assert average[0] == 15
    assert average[1] == 0  # yesterday only
    assert heatmap.averages([], now) == [None] * 24


def test_one_burst_does_not_hide_the_rest() -> None:
    now = at("2026-12-30T23:59")
    quarters = {at("2026-12-01T00:00") + i * H: 100 for i in range(400)}
    quarters[at("2026-12-20T03:00")] = 90_000
    top = heatmap.scale(heatmap.build(quarters, now, 30, NY, 0))
    assert top == 100
    assert heatmap.level(90_000, top) == heatmap.LEVELS
    assert [heatmap.level(n, top) for n in (None, 0, 1, 25, 26, 100)] == [0, 0, 1, 1, 2, 4]
    assert heatmap.scale([]) == 0 and heatmap.level(5, 0) == 0


@pytest.mark.parametrize(
    ("n", "text"),
    [(0, "0"), (999, "999"), (1000, "1.0k"), (9949, "9.9k"), (9951, "10k"), (999_600, "1.0M"),
     (12_345_678, "12M"), (5e10, ">1G"), (2.4, "2")],
)  # fmt: skip
def test_compact(n: float, text: str) -> None:
    assert heatmap.compact(n) == text
    assert len(heatmap.cell_text(n, 10, numbers=True).plain) == 4


def fill(env) -> None:  # type: ignore[no-untyped-def]
    env.append("".join(block_line(T0 - 26 * H + i, "night.example") for i in range(30)))
    env.append("".join(block_line(T0 + i, "a.example") for i in range(5)))
    env.append(block_line(T0 + 9, "b.example"))
    env.clock.now = float(T0 + 60)
    env.puller(env.conn()).pull()


async def test_hours_view(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DEDUP_SECONDS="0", DAYS_KEEP_DATA="7")
    fill(env)
    monkeypatch.setattr(Reader, "now", staticmethod(lambda: T0 + 60))
    local = datetime.fromtimestamp(T0, env.cfg.tz)
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(170, 45)) as pilot:
        await pilot.press("7")
        await pilot.pause()
        table = app.query_one("#hours-table", DataTable)
        assert app.view == "hours" and table.has_focus
        assert table.row_count == 1 + 2  # the average, and the days with data
        row = [str(cell) for cell in table.get_row(f"h:{local:%Y-%m-%d}")]
        assert row[0] == f"{local:%a %b %d}" and row[-1] == "6"
        assert row[1 + local.hour] == "   6"
        assert "busiest: " in str(app.query_one("#hours-summary", Static).render())

        table.move_cursor(row=table.get_row_index(f"h:{local:%Y-%m-%d}"), column=1 + local.hour)
        app.refresh_data()  # nothing new: the cursor stays
        assert table.cursor_coordinate.column == 1 + local.hour
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, HourScreen)
        title = str(app.screen.query_one("#hour-title", Static).render())
        assert title.endswith(": 6 blocks") and f"{local:%H}:00 to " in title
        domains = app.screen.query_one("#hour-domains", DataTable)
        assert [domains.get_row_at(i)[1:] for i in range(2)] == [
            ["a.example", "5"], ["b.example", "1"],
        ]  # fmt: skip
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, DrillScreen)
        await pilot.press("escape", "escape")
        await pilot.pause()

        table.move_cursor(row=0, column=3)  # the average row, and an hour without data
        await pilot.press("enter")
        table.move_cursor(row=1, column=24)
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, HourScreen)

        await pilot.press("e")
        (export,) = env.cfg.export_dir.glob("blocktop-hours-*.csv")
        rows = list(csv.DictReader(export.open(encoding="utf-8")))
        assert {"window": f"{local:%Y-%m-%d}", "rank": str(local.hour + 1),
                "name": f"{local:%H}:00", "count": "6"} in rows  # fmt: skip

        await pilot.resize_terminal(90, 45)  # too narrow for numbers: only shades
        await pilot.pause()
        assert set("".join(str(c) for c in table.get_row_at(1)[1:25])) <= set("·░▒▓█ ")
        assert app.query_one("#hours-table", DataTable).virtual_size.width <= 90


async def test_hours_view_follows_the_filter_and_new_data(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DEDUP_SECONDS="0", DAYS_KEEP_DATA="7")
    fill(env)
    now = [T0 + 60]
    monkeypatch.setattr(Reader, "now", staticmethod(lambda: now[0]))
    reader = Reader(env.cfg)
    assert sum(d.total for d in reader.heat("")) == 36
    assert sum(d.total for d in reader.heat("night")) == 30
    env.append(block_line(T0 + 70, "a.example"))
    env.clock.now = float(T0 + 90)
    assert reader.heat("night") is reader.heat("night")  # read once per pull
    env.puller(env.conn()).pull()
    assert sum(d.total for d in reader.heat("")) == 37


async def test_empty_database(make_env) -> None:  # type: ignore[no-untyped-def]
    app = BlocktopApp(make_env().cfg)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("7")
        await pilot.pause()
        assert app.query_one("#hours-table", DataTable).row_count == 1
        await pilot.press("enter")


async def test_a_device_by_hour(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    mac = "02:00:00:00:00:01"
    env = make_env(CLIENTS="on", DEDUP_SECONDS="0", CLIENT_NAMES=f"{mac}=tv")
    for i in range(4):
        env.acl_append(acl_line(T0 + i, "a.example", mac))
        env.append(block_line(T0 + i, "a.example"))
    env.append(block_line(T0 + 8, "a.example"))  # unknown client
    env.clock.now = float(T0 + 60)
    env.puller(env.conn()).pull()
    monkeypatch.setattr(Reader, "now", staticmethod(lambda: T0 + 60))
    days = Reader(env.cfg).client_heat(mac)
    assert len(days) == 1 and days[0].total == 4
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(150, 60)) as pilot:
        app.push_screen(ClientScreen(app.reader, mac))
        await pilot.pause()
        lines = str(app.screen.query_one("#client-hours", Static).render()).splitlines()
        assert len(lines) == 2 and lines[1].endswith(" 4") and "██" in lines[1]
        app.pop_screen()
        cell = next(c for c in days[0].cells if c and c.count)
        app.push_screen(HourScreen(app.reader, cell, ""))
        await pilot.pause()
        text = str(app.screen.query_one("#hour-clients", Static).render())
        assert "tv (4)" in text and "unknown client (1)" in text


def test_query_speed(make_env) -> None:  # type: ignore[no-untyped-def]
    conn = make_env().conn()
    assert store.quarter_hours(conn, 0) == {}
    assert store.span_top(conn, 0, 10, 5, by="client") == []
    with pytest.raises(KeyError):
        store.span_top(conn, 0, 10, 5, by="zone")
