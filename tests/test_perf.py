"""Ingest throughput and top-N query latency on a large synthetic log.

The log is deliberately worse than real use: 300k events over 29 days across 5000
domains, so nearly every event lands in its own minute row.
"""

from __future__ import annotations

import os
import time

import pytest

from blocktop import store
from tests.conftest import T0, block_line

LINES = int(os.environ.get("BLOCKTOP_PERF_LINES", "300000"))


@pytest.mark.skipif(os.environ.get("BLOCKTOP_SKIP_PERF") == "1", reason="perf disabled")
def test_ingest_and_query_speed(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DEDUP_SECONDS="0")
    with env.active.open("w", encoding="utf-8") as fh:
        for i in range(LINES):
            fh.write(
                block_line(
                    T0 - (i * 97) % (29 * 86400),
                    f"t{i % 5000}.tracker{i % 50}.example",
                    port=i % 65000,
                )
            )
    conn = env.conn()
    started = time.perf_counter()
    stats = env.puller(conn).pull()
    ingest = time.perf_counter() - started
    assert stats.blocks == LINES
    # ≥ 25k lines/s keeps a 10M-line backfill under ~7 minutes even on slow CI runners.
    assert LINES / ingest > 25_000, f"{LINES / ingest:.0f} lines/s"

    timings = []
    for _ in range(3):  # best of 3: ignore cold-cache / noisy-neighbour outliers
        started = time.perf_counter()
        rows = store.top(conn, int(env.clock.now) - 30 * 86400, 20)
        timings.append((time.perf_counter() - started) * 1000)
    query_ms = min(timings)
    print(f"ingest {LINES / ingest:.0f} lines/s, top-20 {query_ms:.1f} ms")
    assert len(rows) == 20
    assert query_ms < 100, f"top-20 took {query_ms:.1f} ms"
