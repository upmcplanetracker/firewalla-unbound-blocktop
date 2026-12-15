"""Window clamping, coverage footers, DST-safe calendar week, and pruning."""

from __future__ import annotations

import os
import random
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


def test_rollup_matches_minute_buckets(make_env) -> None:  # type: ignore[no-untyped-def]
    """Daily-rollup top-N/total equal a brute-force scan of minute buckets."""
    rnd = random.Random(1)
    env = make_env(DEDUP_SECONDS="0", DAYS_KEEP_DATA="30")
    env.append(
        "".join(
            block_line(T0 - rnd.randrange(29 * DAY), f"d{rnd.randrange(40)}.example", port=i)
            for i in range(5000)
        )
    )
    conn = env.conn()
    env.puller(conn).pull()
    for raw in (T0 - 3600, T0 - DAY, T0 - 7 * DAY - 1234, T0 - 29 * DAY + 77, 0):
        since = raw - raw % 60  # windows are compared at minute granularity
        brute = dict(
            conn.execute(
                "SELECT domain, SUM(n) FROM hits WHERE bucket >= ? GROUP BY domain", (since,)
            ).fetchall()
        )
        assert dict(store.top(conn, since, 1000)) == brute
        assert store.total(conn, since) == sum(brute.values())


def test_top_sites_groups_subdomains(make_env) -> None:  # type: ignore[no-untyped-def]
    """Sites sum their subdomains; children sorted by count; apex kept as its own child."""
    env = make_env(DEDUP_SECONDS="0")
    names = ["a.ads.net"] * 3 + ["b.ads.net"] * 2 + ["ads.net"] + ["x.other.org"] * 4
    env.append("".join(block_line(T0 + i, d, port=i) for i, d in enumerate(names)))
    conn = env.conn()
    env.puller(conn).pull()
    got = store.top_sites(conn, 0, 10)
    assert [(g.site, g.total) for g in got] == [("ads.net", 6), ("other.org", 4)]
    assert got[0].children == [("a.ads.net", 3), ("b.ads.net", 2), ("ads.net", 1)]
    assert store.top_sites(conn, 0, 1)[0].site == "ads.net"
    assert store.top_sites(conn, 0, 10, substring="other")[0].site == "other.org"
