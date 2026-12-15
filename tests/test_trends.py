"""Previous-period counts (daily rollup + ragged minute ends) and trend symbols."""

from __future__ import annotations

import random
from collections import Counter

from blocktop import store
from blocktop.ui.data import trend
from tests.conftest import T0, block_line

DAY = 86400


def test_counts_between_matches_brute_force(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DEDUP_SECONDS="0", DAYS_KEEP_DATA="30")
    rng = random.Random(7)
    base = T0 - 10 * DAY
    events = [
        (base + rng.randrange(9 * DAY), f"d{rng.randrange(40)}.s{rng.randrange(6)}.example")
        for _ in range(4000)
    ]
    with env.active.open("w", encoding="utf-8") as fh:
        for i, (ts, name) in enumerate(sorted(events)):
            fh.write(block_line(ts, name, port=i % 60000))
    env.clock.now = T0
    conn = env.conn()
    env.puller(conn).pull()
    for raw_start, raw_end in (
        (base + 3 * DAY + 1234, base + 6 * DAY + 77),  # spans whole days
        (base + DAY + 100, base + DAY + 5000),  # inside one day
        (base + 2 * DAY - 600, base + 2 * DAY + 600),  # across one midnight
    ):
        start, end = raw_start - raw_start % 60, raw_end - raw_end % 60  # 1-minute storage
        want = Counter(name for ts, name in events if start <= ts < end)
        assert store.counts_between(conn, start, end) == want
        sites = Counter(name.split(".", 1)[1] for ts, name in events if start <= ts < end)
        assert store.counts_between(conn, start, end, "site") == sites
        assert sum(store.counts_between(conn, start, end, "tld").values()) == want.total()


def test_trend_symbols() -> None:
    assert trend(10, None) == ("", "")
    assert trend(10, 0)[0] == "★"
    assert trend(125, 100)[0] == "▲"
    assert trend(124, 100)[0] == ""
    assert trend(80, 100)[0] == "▼"
    assert trend(81, 100)[0] == ""
