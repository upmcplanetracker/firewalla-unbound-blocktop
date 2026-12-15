"""Newly blocked: domains first-seen tracking, v1→v2 migration and the view query."""

from __future__ import annotations

import sqlite3

from blocktop import store
from tests.conftest import T0, block_line

DAY = 86400


def test_first_seen_and_newly_blocked(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(block_line(T0, "old.example") + block_line(T0 + 5, "old.example", "AAAA"))
    env.append(block_line(T0 + 3 * DAY, "old.example"))
    env.append(block_line(T0 + 3 * DAY + 10, "new.example"))
    env.append(block_line(T0 + 3 * DAY + 20, "new.example", "AAAA"))
    env.append(block_line(T0 + 3 * DAY + 30, "other.test"))
    env.clock.now = T0 + 3 * DAY + 60
    conn = env.conn()
    env.puller(conn).pull()
    first, last = conn.execute(
        "SELECT first_seen, last_seen FROM domains WHERE domain='old.example'"
    ).fetchone()
    assert (first, last) == (T0, T0 + 3 * DAY)
    since = T0 + 2 * DAY
    assert store.newly_blocked(conn, since, 20) == [
        ("new.example", T0 + 3 * DAY + 10, T0 + 3 * DAY + 20, 2),
        ("other.test", T0 + 3 * DAY + 30, T0 + 3 * DAY + 30, 1),
    ]
    assert store.newly_blocked(conn, since, 20, substring="OTHER") == [
        ("other.test", T0 + 3 * DAY + 30, T0 + 3 * DAY + 30, 1)
    ]


def test_v1_database_is_migrated_and_backfilled(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(block_line(T0, "a.example") + block_line(T0 + 120, "a.example"))
    conn = env.conn()
    env.puller(conn).pull()
    # Turn it back into a v1 database: no domains rows, schema_version 1.
    conn.execute("DELETE FROM domains")
    conn.execute("UPDATE meta SET v='1' WHERE k='schema_version'")
    conn.close()
    conn = store.connect_rw(env.cfg.db_path)
    assert store.meta_get(conn, "schema_version") == str(store.SCHEMA_VERSION)
    row = conn.execute("SELECT first_seen, last_seen FROM domains WHERE domain='a.example'")
    assert row.fetchone() == (T0 - T0 % 60, (T0 + 120) - (T0 + 120) % 60)


def test_new_database_is_stamped_without_backfill(tmp_path) -> None:  # type: ignore[no-untyped-def]
    conn = store.connect_rw(tmp_path / "x.db")
    assert store.meta_get(conn, "schema_version") == str(store.SCHEMA_VERSION)
    assert isinstance(conn, sqlite3.Connection)
