"""Window clamping, coverage footers, DST-safe calendar week, and pruning."""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

from blocktop import retention, store
from blocktop.windows import DAY, human_span, windows
from tests.conftest import T0, block_line

NY = ZoneInfo("America/New_York")


def keys(days: int) -> list[str]:
    return [w.key for w in windows(T0, days, NY, T0 - 400 * DAY)]


def test_window_clamping() -> None:
    assert keys(30) == ["1h", "24h", "7d", "30d"]
    assert keys(20) == ["1h", "24h", "7d"]
    assert keys(3) == ["1h", "24h"]
    assert keys(1) == ["1h", "24h"]
    assert keys(365) == ["1h", "24h", "7d", "30d"]


def test_partial_coverage_footer() -> None:
    oldest = T0 - 9 * DAY
    ws = {w.key: w for w in windows(T0, 30, NY, oldest)}
    assert ws["1h"].footer == ""
    assert ws["7d"].footer == ""
    assert ws["30d"].footer == "partial: 9d, since Dec 6"
    assert all(w.footer == "no data yet" for w in windows(T0, 30, NY, None))


def test_calendar_week_starts_monday_local_midnight() -> None:
    w = next(w for w in windows(T0, 30, NY, None, "calendar") if w.key == "7d")
    start = datetime.fromtimestamp(w.since, NY)
    assert (start.weekday(), start.hour, start.minute) == (0, 0, 0)
    assert w.title == "This week"


def test_calendar_week_across_dst_end() -> None:
    # Wed 2026-11-04 12:00 EST; week began Mon 2026-11-02 00:00 EST (DST ended Sun 11-01).
    now = int(datetime(2026, 11, 4, 12, tzinfo=NY).timestamp())
    w = next(w for w in windows(now, 30, NY, None, "calendar") if w.key == "7d")
    assert datetime.fromtimestamp(w.since, NY) == datetime(2026, 11, 2, tzinfo=NY)


def test_human_span() -> None:
    assert [human_span(s) for s in (30, 600, 7200, 9 * DAY)] == ["0m", "10m", "2h", "9d"]


def test_prune_db_and_mirrors(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="20", BACKFILL_ON_FIRST_RUN="true")
    env.append(block_line(T0 - 10 * DAY, "keep.example") + block_line(T0, "now.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert store.total(conn, 0) == 2
    old_mirror = env.cfg.log_dir / "blocks-1700000000-1.log"
    old_mirror.write_text("old")
    os.utime(old_mirror, (T0 - 30 * DAY, T0 - 30 * DAY))
    foreign = env.cfg.log_dir / "notes.txt"
    foreign.write_text("mine")
    os.utime(foreign, (T0 - 30 * DAY, T0 - 30 * DAY))

    # Lower retention to 5 days: the 10-day-old hit goes, the active mirror stays.
    deleted = retention.run(conn, env.cfg.log_dir, 5, int(env.clock.now))
    assert deleted["hits"] == 1
    assert deleted["mirrors"] == 1
    assert store.total(conn, 0) == 1
    assert not old_mirror.exists()
    assert foreign.exists()
    assert all(
        (env.cfg.log_dir / os.path.basename(f.mirror_path)).exists()
        for f in store.file_states(conn)
    )


def test_live_events_capped_at_24h(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(block_line(T0 - 2 * DAY, "older.example") + block_line(T0, "recent.example"))
    conn = env.conn()
    env.puller(conn).pull()
    rows = store.live(conn, 0)
    assert [r[1] for r in rows] == ["recent.example"]
