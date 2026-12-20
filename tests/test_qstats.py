"""Unbound query stats: sampling, failure isolation, reset handling and block-ratio math."""

from __future__ import annotations

import pytest

from blocktop import store
from blocktop.remote import Remote, RemoteError, local_prefix, parse_stats, parse_uptime
from tests.conftest import T0, block_line


def test_parse_stats_keeps_integers_only() -> None:
    text = "total.num.queries=18342\ntotal.num.cachehits=2885\ntotal.requestlist.avg=0.5\nx\n"
    assert parse_stats(text) == {"total.num.queries": 18342, "total.num.cachehits": 2885}


def test_sample_each_pull_and_block_ratio(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    p = env.puller(conn)
    env.set_stats(1000, 100)
    env.clock.now = T0
    p.pull()
    # 10 blocked lookups, each logged twice by dnsmasq's double forward (20 raw lines),
    # while Unbound counted 200 more queries (≈100 real ones).
    for i in range(10):
        line = block_line(T0 + 60 + i, f"ad{i}.example", port=1)
        env.append(line + line.replace("@1 ", "@2 "))
    env.set_stats(1200, 150)
    env.clock.now = T0 + 3600
    p.pull()
    assert store.meta_get(conn, "qstats_status") == "ok"
    qs = store.query_stats(conn, 0, env.cfg.source)
    assert qs is not None
    assert (qs.queries, qs.cachehits, qs.raw_blocks, qs.counted) == (200, 50, 20, 10)
    assert qs.block_pct == pytest.approx(10.0)  # duplication cancels: 20 / 200
    assert qs.est_queries == 100
    assert qs.cache_pct == pytest.approx(25.0)
    assert qs.per_minute == pytest.approx(100 / 60)


def test_counter_reset_counts_from_zero(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    for ts, q, h in ((T0, 5000, 10), (T0 + 60, 5100, 20), (T0 + 120, 40, 4)):
        store.qstats_add(conn, "firewalla", ts, q, h)
    qs = store.query_stats(conn, 0, "firewalla")
    assert qs is not None
    assert (qs.queries, qs.cachehits) == (100 + 40, 10 + 4)


def test_window_uses_sample_before_since(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    store.qstats_add(conn, "firewalla", T0, 0, 0)
    store.qstats_add(conn, "firewalla", T0 + 3600, 600, 0)
    assert store.query_stats(conn, T0 + 3600, "firewalla") is not None
    assert store.query_stats(conn, T0 + 3601, "firewalla") is None  # only one sample
    assert store.query_stats(conn, 0, "other") is None


def test_stats_failure_does_not_fail_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()  # no stats file: fake unbound-control exits 1
    env.append(block_line(T0, "x.example"))
    conn = env.conn()
    assert env.puller(conn).pull().blocks == 1
    assert str(store.meta_get(conn, "qstats_status")).startswith("error: command")


def test_stats_disabled_never_calls_control(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(QSTATS_ENABLED="false")
    env.set_stats(1, 1)
    conn = env.conn()
    env.puller(conn).pull()
    assert store.meta_get(conn, "qstats_status") is None


def test_connectivity_error_still_fails_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()

    class Down(Remote):
        def stats(self) -> tuple[int, int]:
            raise RemoteError("network", "ssh: connect to host: Network is unreachable")

    conn = env.conn()
    with pytest.raises(RemoteError, match="network"):
        env.puller(conn, Down(env.cfg, local_prefix())).pull()


def test_missing_keys_is_a_stats_error(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    (env.unbound_dir / "stats").write_text("thread0.num.queries=5\n")
    with pytest.raises(RemoteError, match=r"missing total\.num\.queries"):
        Remote(env.cfg, local_prefix()).stats()


def test_prune_removes_old_stats_and_raw(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.append(block_line(T0, "old.example"))
    env.set_stats(1, 1)
    env.puller(conn).pull()
    deleted = store.prune(conn, T0 + 86400, T0 + 86400)
    assert deleted["qstats"] == 1 and deleted["raw_blocks"] == 1 and deleted["domains"] == 1


# ------------------------------------------------- restarts from Unbound's uptime (§39)


def test_parse_uptime() -> None:
    assert parse_uptime("total.num.queries=5\ntime.up=1234.567890\n") == pytest.approx(1234.56789)
    assert parse_uptime("time.up=nan\n") is None
    assert parse_uptime("time.up=-3\n") is None
    assert parse_uptime("time.up=soon\n") is None
    assert parse_uptime("total.num.queries=5\n") is None


def test_restart_with_a_higher_counter_is_detected(make_env) -> None:  # type: ignore[no-untyped-def]
    """Unbound restarted and has already counted more than at the previous sample: the
    plain difference (6000 - 5000) dropped the 6000 queries counted since the restart."""
    env = make_env()
    conn = env.conn()
    store.qstats_add(conn, "firewalla", T0, 5000, 10, up=1000.0)
    store.qstats_add(conn, "firewalla", T0 + 3600, 6000, 50, up=600.0)  # started at T0+3000
    qs = store.query_stats(conn, 0, "firewalla")
    assert qs is not None and (qs.queries, qs.cachehits) == (6000, 50)


def test_no_restart_when_uptime_kept_growing(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    store.qstats_add(conn, "firewalla", T0, 5000, 10, up=1000.0)
    store.qstats_add(conn, "firewalla", T0 + 3600, 6000, 50, up=4602.5)  # sampling latency
    qs = store.query_stats(conn, 0, "firewalla")
    assert qs is not None and (qs.queries, qs.cachehits) == (1000, 40)


def test_samples_without_uptime_use_the_counter_rule(make_env) -> None:  # type: ignore[no-untyped-def]
    """Rows from before v8 (and one side missing ``up``) keep the old rule."""
    env = make_env()
    conn = env.conn()
    store.qstats_add(conn, "firewalla", T0, 5000, 10)
    store.qstats_add(conn, "firewalla", T0 + 60, 40, 4, up=30.0)
    store.qstats_add(conn, "firewalla", T0 + 120, 100, 9, up=90.0)
    qs = store.query_stats(conn, 0, "firewalla")
    assert qs is not None and (qs.queries, qs.cachehits) == (40 + 60, 4 + 5)


def test_pull_stores_the_uptime(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.set_stats(1000, 100, up=1234.5)
    env.puller(conn).pull()
    assert conn.execute("SELECT up FROM qstats").fetchone()[0] == pytest.approx(1234.5)


def test_v7_database_gets_the_uptime_column(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    store.qstats_add(conn, "firewalla", T0, 5000, 10)
    conn.execute("ALTER TABLE qstats DROP COLUMN up")
    store.meta_set(conn, schema_version=7)
    conn.close()
    conn = env.conn()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(qstats)")}
    assert "up" in cols and store.meta_get(conn, "schema_version") == str(store.SCHEMA_VERSION)
    assert conn.execute("SELECT queries, up FROM qstats").fetchone() == (5000, None)
