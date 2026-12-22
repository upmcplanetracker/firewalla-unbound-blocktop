"""External-boundary failures: interrupted runs, failed commits, odd clocks, odd replies.

Each test reproduces one way an unexpected input, partial write or interrupted run used to
lose data silently, crash the daemon or repeat work on retry (plan.md §32, §37 to §40).
"""

from __future__ import annotations

import dataclasses
import gzip
import http.client
import json
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from blocktop import (
    acl,
    alerts,
    allow,
    clients,
    config,
    envfile,
    listmgr,
    lists,
    manage,
    pull,
    store,
)
from blocktop.daemon import WATCHDOG_TIMEOUTS, Daemon, Watchdog
from blocktop.pull import MAX_CLOCK_SKEW_SECONDS, DiskLowError, reconcile_mirrors
from blocktop.remote import Remote, RemoteError, local_prefix
from blocktop.ui import app, data
from tests.conftest import SAMPLE, T0, acl_line, block_line

REAL_REMOTE_NOW = Remote.now  # conftest replaces it in every test environment
MAC1 = "02:00:00:00:00:01"
MAC2 = "02:00:00:00:00:02"


def total(conn) -> int:  # type: ignore[no-untyped-def]
    return store.total(conn, 0)


def fw_names(env) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(f.name for f in env.fw_dir.iterdir())


# ------------------------------------------------------- interrupted rotation


class KilledAfterRename(Remote):
    """The process dies between ``mv`` and ``log_reopen`` (container stop, OOM, crash)."""

    def log_reopen(self) -> None:
        raise KeyboardInterrupt


def _kill_mid_rotation(env):  # type: ignore[no-untyped-def]
    """Pull once, then run a due rotation that dies right after the rename."""
    env.append(SAMPLE.read_text())
    conn = env.conn()
    env.puller(conn).pull()
    env.clock.now += 3601
    env.append(block_line(T0 + 3600, "before-kill.example"))
    with pytest.raises(KeyboardInterrupt):
        env.puller(conn, KilledAfterRename(env.cfg, local_prefix())).pull()
    pending = store.meta_get(conn, "rotate_pending")
    assert pending is not None and fw_names(env) == [pending]  # active name is gone
    return conn, env.fw_dir / pending


def test_interrupted_rotation_is_undone_not_deleted(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn, renamed = _kill_mid_rotation(env)
    # Unbound still holds the renamed file open and keeps writing to it.
    with renamed.open("a", encoding="utf-8") as fh:
        fh.write(block_line(T0 + 3700, "after-kill.example"))
    stats = env.puller(conn).pull()
    assert any("interrupted rotation recovered" in w for w in stats.warnings)
    # Renamed back, not drained-as-final and deleted while Unbound still wrote to it.
    assert fw_names(env) == ["blocks.log"]
    assert store.meta_get(conn, "rotate_pending") is None
    assert total(conn) == 11
    # Unbound's next lines land in the same (restored) file and are picked up.
    env.append(block_line(T0 + 3800, "later.example"))
    env.puller(conn).pull()
    assert total(conn) == 12


def test_interrupted_rotation_with_file_gone_reopens(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn, renamed = _kill_mid_rotation(env)
    renamed.unlink()  # e.g. an older blocktop already deleted it
    stats = env.puller(conn).pull()
    assert any("ran log_reopen" in w for w in stats.warnings)
    assert fw_names(env) == ["blocks.log"]  # Unbound writes to a visible file again


def test_unrecoverable_rotation_fails_pull_and_keeps_files(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn, renamed = _kill_mid_rotation(env)
    renamed.unlink()
    env.reopen_fails()
    with pytest.raises(RemoteError):
        env.puller(conn).pull()
    assert str(store.meta_get(conn, "rotation_status")).startswith("disabled")
    assert store.meta_get(conn, "rotate_pending") is not None  # retried next pull


def test_kill_after_reopen_just_clears_marker(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    env.puller(conn).pull()
    env.clock.now += 3601
    rotated = env.puller(conn).remote.rotated_name(int(env.clock.now))
    store.meta_set(conn, rotate_pending=rotated)  # died after log_reopen, before clearing
    os.rename(env.active, env.fw_dir / rotated)
    env.active.touch()  # what log_reopen did
    env.puller(conn).pull()
    assert fw_names(env) == ["blocks.log"]  # rotated file drained, verified, deleted
    assert store.meta_get(conn, "rotate_pending") is None
    assert total(conn) == 9


class ReplacedAfterRename(Remote):
    """Unbound restarted between the listing and the rename: the renamed file is new."""

    def rename_active(self, epoch: int) -> str:
        dst = super().rename_active(epoch)
        tmp = Path(self.cfg.fw_log_dir) / "fresh.tmp"
        tmp.write_text(block_line(T0 + 3650, "fresh.example"))
        os.replace(tmp, Path(self.cfg.fw_log_dir) / dst)
        return dst


def test_rotation_with_untracked_inode_does_not_crash(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    env.puller(conn).pull()
    env.clock.now += 3601
    stats = env.puller(conn, ReplacedAfterRename(env.cfg, local_prefix())).pull()
    assert any("next pull reads it" in w for w in stats.warnings)
    env.puller(conn).pull()
    assert fw_names(env) == ["blocks.log"]
    assert total(conn) == 10


# ----------------------------------------------------- failed commit / retry


def test_failed_commit_is_counted_on_retry(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)
    real = store.commit_chunk
    calls = {"n": 0}

    def flaky(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "commit_chunk", flaky)
    with pytest.raises(sqlite3.OperationalError):
        p.pull()
    assert total(conn) == 0
    stats = p.pull()  # same daemon: the deduper must not remember the lost chunk
    assert stats.blocks == 9 and stats.duplicates == 9
    assert total(conn) == 9


def test_clients_are_resolved_before_dedup(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", DEDUP_SECONDS="10", CLIENT_NAMES_FIREWALLA="off")
    env.acl_append(acl_line(T0, "a.example", MAC1) + acl_line(T0 + 5, "a.example", MAC2))
    env.append(block_line(T0, "a.example") + block_line(T0 + 5, "a.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert dict(store.top_clients(conn, 0, 10)) == {MAC1: 1, MAC2: 1}


class RotateFailsOnce(Remote):
    def rename_active(self, epoch: int) -> str:
        raise RemoteError("network", "injected")


def test_failed_first_run_does_not_skip_new_log(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(BACKFILL_ON_FIRST_RUN="false", REMOTE_MAX_MB="1")
    old = "".join(block_line(T0 - 600 + i % 500, f"old{i}.example") for i in range(12000))
    env.append(old)  # > REMOTE_MAX_MB: the first pull rotates
    conn = env.conn()
    with pytest.raises(RemoteError):
        env.puller(conn, RotateFailsOnce(env.cfg, local_prefix())).pull()
    assert total(conn) == 0  # existing bytes skipped, as configured
    # Unbound now writes a new log file (new inode; keep the old one so it isn't reused).
    os.rename(env.active, env.fw_dir / "kept.txt")
    env.append(block_line(T0 + 10, "new.example"))
    env.puller(conn).pull()
    assert total(conn) == 1


# -------------------------------------------------------------- timestamps


def test_future_and_too_old_lines_are_reported(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="7")
    now = int(env.clock.now)
    env.append(
        block_line(now - 8 * 86400, "old.example")
        + block_line(now + MAX_CLOCK_SKEW_SECONDS + 60, "future.example")
        + block_line(now, "ok.example")
    )
    conn = env.conn()
    stats = env.puller(conn).pull()
    assert (stats.blocks, stats.too_old, stats.future) == (1, 1, 1)
    assert any("older than DAYS_KEEP_DATA" in w for w in stats.warnings)
    assert any("in the future" in w for w in stats.warnings)
    assert store.top(conn, 0, 10) == [("ok.example", 1)]


# ---------------------------------------------------------------- ACL log


class RotatesDuringSecondRead(Remote):
    """Firewalla rotates the ACL log between two chunk reads of the current file."""

    def __init__(self, cfg, env) -> None:  # type: ignore[no-untyped-def]
        super().__init__(cfg, local_prefix())
        self.env, self.calls = env, 0

    def read_acl(self, suffix, inode, offset, length, out) -> None:  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.calls == 2:
            self.env.acl_rotate()
        super().read_acl(suffix, inode, offset, length, out)


def test_acl_rotated_mid_read_is_not_read_twice(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", PULL_CHUNK_MB="1")
    rows = 10_000
    env.acl_append("".join(acl_line(T0 + i % 50, f"d{i}.example", MAC1) for i in range(rows)))
    assert env.acl.stat().st_size > 1024 * 1024  # two chunks
    conn = env.conn()
    env.puller(conn)  # creates RUN_DIR, as the daemon does
    now = int(env.clock.now)
    acl.poll(conn, RotatesDuringSecondRead(env.cfg, env), env.cfg, now)
    acl.poll(conn, Remote(env.cfg, local_prefix()), env.cfg, now)  # resumes from .1
    assert conn.execute("SELECT COUNT(*) FROM acl_events").fetchone()[0] == rows


def test_acl_rows_kept_until_blocks_are_pulled(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    store.meta_set(conn, ingested_through=T0)  # last good Unbound pull
    later = T0 + 5 * 3600  # pulls failing (or PULL_INTERVAL_MINUTES > 180) since
    store.acl_commit(conn, [store.AclRow(T0 + 60, "a.example", MAC1, "", "")], later)
    assert conn.execute("SELECT COUNT(*) FROM acl_events").fetchone()[0] == 1
    store.prune(conn, cutoff=0, now=later)
    assert store.resolve_client(conn, "a.example", T0 + 60) == MAC1
    # Never kept past ACL_MAX_KEEP_SECONDS, however long pulls fail.
    store.prune(conn, cutoff=0, now=T0 + store.ACL_MAX_KEEP_SECONDS + 3600)
    assert conn.execute("SELECT COUNT(*) FROM acl_events").fetchone()[0] == 0


# ------------------------------------------------------------ local disk


def test_database_volume_is_checked(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(MIN_FREE_MB="100")
    usage = namedtuple("usage", "total used free")
    db_dir = env.cfg.db_path.parent

    def fake(path):  # type: ignore[no-untyped-def]
        return usage(0, 0, 10 * 1024 * 1024 if Path(path) == db_dir else 10**12)

    monkeypatch.setattr(shutil, "disk_usage", fake)
    conn = env.conn()
    with pytest.raises(DiskLowError, match="database volume"):
        env.puller(conn).pull()


class ListCopyFails(Remote):
    def read_blocklist_file(self, name, out) -> None:  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")


def test_list_copy_error_does_not_fail_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    (Path(env.cfg.list_dir) / "mine.conf").write_text('server:\n local-zone: "a.x." always_null\n')
    env.append(block_line(T0, "a.x"))
    conn = env.conn()
    stats = env.puller(conn, ListCopyFails(env.cfg, local_prefix())).pull()
    assert stats.blocks == 1
    assert str(store.meta_get(conn, "lists_status")).startswith("error: OSError")


def test_list_zones_stream_in_batches(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    monkeypatch.setattr(lists, "INSERT_BATCH", 2)
    body = "".join(f'    local-zone: "{z}." always_null\n' for z in "abacbdd")
    (Path(env.cfg.list_dir) / "l.conf").write_text("# List: mylist\nserver:\n" + body)
    conn = env.conn()
    env.puller(conn).pull()
    (row,) = store.lists_all(conn)
    assert (row.name, row.zones, row.is_list) == ("mylist", 4, True)
    assert conn.execute("SELECT COUNT(*) FROM list_zones").fetchone()[0] == 4


# ----------------------------------------------------------------- daemon


def _daemon(env):  # type: ignore[no-untyped-def]
    conn = env.conn()
    return Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=threading.Event()), conn


def test_unexpected_pull_error_is_a_failed_pull(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="3")
    d, conn = _daemon(env)

    def boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise ValueError("bad input")

    monkeypatch.setattr(d.puller, "pull", boom)
    assert d.run_pull("scheduled") is False
    assert str(store.meta_get(conn, "last_error")).startswith("internal: ValueError")
    ok, finished = conn.execute("SELECT ok, finished FROM pulls").fetchone()
    assert ok == 0 and finished is not None
    assert conn.execute("SELECT COUNT(*) FROM pulls").fetchone()[0] == 1  # not retried


def test_loop_survives_unexpected_error(make_env, monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d, _conn = _daemon(env)
    calls = {"n": 0}

    def tick() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        d.stop.set()

    monkeypatch.setattr(d, "tick", tick)
    monkeypatch.setattr("blocktop.daemon.TICK_SECONDS", 0.01)
    with caplog.at_level(logging.ERROR):
        d.run_forever()
    assert calls["n"] == 2
    assert "unexpected error in loop" in caplog.text


def test_watchdog_beats_until_loop_is_stuck(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_TIMEOUT_SECONDS="10")
    now = {"t": 1000.0}
    w = Watchdog(env.cfg, threading.Event(), clock=lambda: now["t"])
    assert w.beat()  # idle
    w.busy()
    now["t"] += WATCHDOG_TIMEOUTS * 10 - 1
    assert w.beat()  # a long pull: still healthy
    now["t"] += 2
    assert not w.beat()  # stuck: let the healthcheck fail
    w.idle()
    assert w.beat()


def test_stored_breaker_is_clamped(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(BREAKER_COOLDOWN_MINUTES="30")
    conn = env.conn()
    store.meta_set(conn, breaker_until=int(env.clock.now) + 30 * 86400)
    conn.close()
    d, _ = _daemon(env)
    assert d.breaker_until == int(env.clock.now) + 30 * 60


def test_garbled_alert_reply_is_retried_not_fatal(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(NOTIFY_URL="https://ntfy.example/t", NOTIFY_STALE_HOURS="1")
    conn = env.conn()

    def send(alert, resolved) -> None:  # type: ignore[no-untyped-def]
        raise http.client.IncompleteRead(b"")

    alerts.check(conn, env.cfg, T0 + 7200, T0, send)
    assert conn.execute("SELECT COUNT(*) FROM alerts_sent").fetchone()[0] == 0


# ----------------------------------------------------------------- config


def test_non_utf8_secret_file_is_a_config_error(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    bad = tmp_path / "token"
    bad.write_bytes(b"\xff\xfe\x00")
    raw = {k: v for k, v in os.environ.items() if k == "PATH"}
    raw.update(
        FW_HOST="192.168.1.1",
        FW_SSH_KEY=str(env.cfg.fw_ssh_key),
        FW_KNOWN_HOSTS=str(env.cfg.fw_known_hosts),
        NOTIFY_TOKEN_FILE=str(bad),
    )
    with pytest.raises(config.ConfigError, match="NOTIFY_TOKEN_FILE: file is not UTF-8"):
        config.load(raw)


def test_chunk_size_fits_container_tmpfs(make_env) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(config.ConfigError, match="PULL_CHUNK_MB"):
        make_env(PULL_CHUNK_MB="64")


# ---------------------------------------- ACL rows without a MAC (ff:ff:ff:ff:ff:ff)

NO_MAC = "ff:ff:ff:ff:ff:ff"
PHONE = "02:00:00:00:00:0a"
PHONE_V6 = "2001:db8:1d8:fa00:1ee7:3fc9:3eec:eeef"
FW_V4 = "192.0.2.1"


def _no_mac_pull(env, *, ip4: str = "", ip6: str = ""):  # type: ignore[no-untyped-def]
    env.acl_append(acl_line(T0, "app.example", NO_MAC, ip4=ip4, ip6=ip6))
    env.append(block_line(T0, "app.example"))
    conn = env.conn()
    env.puller(conn).pull()
    return conn


def test_no_mac_ipv6_resolved_through_firewalla(make_env, fake_redis, fake_ip) -> None:  # type: ignore[no-untyped-def]
    fake_ip([f"{FW_V4}/24"])
    fake_redis({}, ips={PHONE_V6: PHONE})
    env = make_env(CLIENTS="on")
    conn = _no_mac_pull(env, ip6=PHONE_V6)
    assert dict(store.top_clients(conn, 0, 10)) == {PHONE: 1}
    assert store.client_addresses(conn) == {PHONE: ("", PHONE_V6)}  # never ff:ff:…


def test_no_mac_from_firewalla_itself(make_env, fake_redis, fake_ip) -> None:  # type: ignore[no-untyped-def]
    fake_ip([f"{FW_V4}/24", "10.217.234.1/24"])
    env = make_env(CLIENTS="on")
    conn = _no_mac_pull(env, ip4="10.217.234.1")
    assert dict(store.top_clients(conn, 0, 10)) == {store.CLIENT_FIREWALLA: 1}
    assert clients.label(env.cfg, store.CLIENT_FIREWALLA) == "this Firewalla"
    assert not clients.is_device(store.CLIENT_FIREWALLA)
    assert store.client_macs(conn) == []  # not sent to the Redis name lookup


@pytest.mark.parametrize("names", ["on", "off"])
def test_no_mac_unknown_address_is_the_ip(make_env, fake_redis, fake_ip, names) -> None:  # type: ignore[no-untyped-def]
    fake_ip([f"{FW_V4}/24"])
    fake_redis({}, ips={PHONE_V6: PHONE})  # only used with CLIENT_NAMES_FIREWALLA=on
    env = make_env(CLIENTS="on", CLIENT_NAMES_FIREWALLA=names)
    other = "2001:db8::99"
    conn = _no_mac_pull(env, ip6=other)
    assert dict(store.top_clients(conn, 0, 10)) == {other: 1}
    assert store.client_macs(conn) == []


def test_old_placeholder_client_is_dropped_and_shown_unknown(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    conn.execute(
        "INSERT INTO clients(mac, first_seen, last_seen) VALUES(?, 0, 0), (?, 0, 0)",
        (NO_MAC, MAC1),
    )
    conn.execute("UPDATE meta SET v='5' WHERE k='schema_version'")
    conn.close()
    conn = env.conn()  # migrates to v6
    assert store.client_macs(conn) == [MAC1]
    assert clients.label(env.cfg, NO_MAC) == "unknown client"
    assert not clients.is_device(NO_MAC)


# ------------------------------- ACL log rotated with copytruncate (Firewalla's way)


def _acl_rows(conn) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(r[0] for r in conn.execute("SELECT domain FROM acl_events"))


def _acl_poll(env, conn) -> acl.AclStats:  # type: ignore[no-untyped-def]
    return acl.poll(conn, Remote(env.cfg, local_prefix()), env.cfg, int(env.clock.now))


@pytest.mark.parametrize("regrown", [False, True])
def test_acl_copytruncate_reads_the_rest_from_dot1(make_env, regrown) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)  # RUN_DIR
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    inode = env.acl.stat().st_ino
    env.acl_append(acl_line(T0 + 1, "b.example", MAC1))  # written after the poll …
    env.acl_copytruncate()  # … then copied to .1 and emptied in place
    assert env.acl.stat().st_ino == inode
    after = [acl_line(T0 + 2, "c.example", MAC1)]
    if regrown:  # past the old read position: used to skip the start silently
        after += [acl_line(T0 + 3, f"d{i}.example", MAC1) for i in range(3)]
    env.acl_append("".join(after))
    stats = _acl_poll(env, conn)
    assert not stats.gap
    expected = ["a.example", "b.example", "c.example"]
    expected += [f"d{i}.example" for i in range(3)] if regrown else []
    assert _acl_rows(conn) == expected
    assert _acl_poll(env, conn).rows == 0  # nothing read twice


def test_acl_two_copytruncates_between_polls_is_a_gap(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    env.acl_append(acl_line(T0 + 1, "lost.example", MAC1))
    env.acl_copytruncate()
    env.acl_append(acl_line(T0 + 2, "lost2.example", MAC1))
    env.acl_copytruncate()  # .1 no longer starts like the file we were reading
    env.acl_append(acl_line(T0 + 3, "c.example", MAC1))
    assert _acl_poll(env, conn).gap
    # "lost" went to .2 (not gzipped here, so out of reach); .1 is read, it is all new
    assert sorted(_acl_rows(conn)) == ["a.example", "c.example", "lost2.example"]


def _gzip_dot2(env, mtime: int) -> None:  # type: ignore[no-untyped-def]
    """Firewalla gzips ``.2`` after the second rotation; stamp it with its rotation time."""
    src = env.acl.with_name(env.acl.name + ".2")
    dst = src.with_name(src.name + ".gz")
    dst.write_bytes(gzip.compress(src.read_bytes()))
    src.unlink()
    os.utime(dst, (mtime, mtime))


def test_acl_gap_is_recovered_from_the_gzipped_rotations(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    env.clock.now = T0 + 10
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    env.acl_append(acl_line(T0 + 11, "lost.example", MAC1))
    env.acl_copytruncate()
    env.acl_append(acl_line(T0 + 12, "lost2.example", MAC1))
    env.acl_copytruncate()  # the file we were reading is .2 now
    _gzip_dot2(env, T0 + 20)
    env.acl_append(acl_line(T0 + 13, "c.example", MAC1))
    env.clock.now = T0 + 30
    stats = _acl_poll(env, conn)
    assert not stats.gap and stats.recovered >= 2
    assert store.meta_get(conn, "acl_gaps") is None
    assert set(_acl_rows(conn)) == {"a.example", "lost.example", "lost2.example", "c.example"}
    assert _acl_poll(env, conn).rows == 0  # nothing read twice


def test_acl_gap_stays_a_gap_when_the_archives_do_not_reach_back(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    env.clock.now = T0 + 10
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    env.acl_append(acl_line(T0 + 11, "lost.example", MAC1))
    env.acl_copytruncate()
    env.acl_append(acl_line(T0 + 12, "lost2.example", MAC1))
    env.acl_copytruncate()
    env.acl.with_name(env.acl.name + ".2").unlink()
    gz = env.acl.with_name(env.acl.name + ".3.gz")
    gz.write_bytes(gzip.compress(acl_line(T0 + 500, "later.example", MAC1).encode()))
    os.utime(gz, (T0 + 600, T0 + 600))  # newer than the last read, but starts after it: a hole
    env.clock.now = T0 + 700
    assert _acl_poll(env, conn).gap
    assert store.meta_get(conn, "acl_gaps") == "1"


def test_block_after_copytruncate_gets_its_device(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", CLIENT_NAMES_FIREWALLA="off")
    conn = env.conn()
    p = env.puller(conn)
    env.acl_append(acl_line(T0, "warmup.example", MAC1))
    p.pull()
    env.acl_append(acl_line(T0 + 5, "beacons.example", MAC2))
    env.acl_copytruncate()
    env.append(block_line(T0 + 5, "beacons.example"))
    p.pull()
    assert dict(store.top_clients(conn, 0, 10)) == {MAC2: 1}  # was '?' before


def test_exact_second_beats_a_neighbour(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", CLIENT_NAMES_FIREWALLA="off")
    env.acl_append(acl_line(T0, "x.example", MAC1) + acl_line(T0 + 1, "x.example", MAC2))
    env.append(block_line(T0, "x.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert dict(store.top_clients(conn, 0, 10)) == {MAC1: 1}  # was "several clients"


# =============================================== §37: round 2 (list management, allow)

# ------------------------------------------------------------ failed COMMIT


def test_failed_commit_does_not_leave_the_transaction_open(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    # A deferred foreign key fails at COMMIT, the way SQLITE_FULL or an I/O error can.
    conn.execute("CREATE TABLE p(id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE c(pid INTEGER REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError), store.transaction(conn):
        conn.execute("INSERT INTO c VALUES (42)")
    assert not conn.in_transaction
    store.meta_set(conn, after="written")  # autocommit again, not inside a dead transaction
    with store.transaction(conn):  # and a new transaction can start
        store.meta_set(conn, again="yes")
    other = env.conn()
    assert store.meta_get(other, "after") == "written" and store.meta_get(other, "again") == "yes"


# ------------------------------------------------- maintenance must not stop pulls


def test_failed_vacuum_does_not_block_the_pull(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="0")
    env.append(block_line(T0, "a.example"))
    d, conn = _daemon(env)
    calls = {"n": 0}

    def full() -> None:
        calls["n"] += 1
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "vacuum", lambda _conn: full())
    d.tick()
    assert total(conn) == 1  # the pull ran in the same tick
    d.tick()
    assert calls["n"] == 1  # not retried on every tick ...
    env.clock.now += 3601
    d.tick()
    assert calls["n"] == 2  # ... but after an hour


def test_failing_alert_check_does_not_block_the_pull(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="0")
    env.append(block_line(T0, "a.example"))
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, sender=lambda _a, _r: None)
    d.next_alert_check = 0

    def broken(*_a, **_k):  # type: ignore[no-untyped-def]
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(alerts, "check", broken)
    d.tick()
    assert total(conn) == 1


def test_pull_cut_off_by_a_restart_is_closed(make_env) -> None:  # type: ignore[no-untyped-def]
    conn = make_env().conn()
    store.pull_start(conn, "scheduled", T0)
    assert store.pulls_interrupted(conn, T0 + 5) == 1
    finished, ok, err = conn.execute("SELECT finished, ok, err FROM pulls").fetchone()
    assert finished == T0 + 5 and ok == 0 and "restart" in err


# --------------------------------------------------------- blocklists.env writes


def _mgr(env, clock=lambda: 1_800_000_000):  # type: ignore[no-untyped-def]
    return listmgr.ListManager(env.cfg, Remote(env.cfg, local_prefix()), clock=clock)


def test_truncated_stage_is_never_installed(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A candidate cut short at a line boundary still validates; update_dns.sh would then
    delete the list files of every line missing from it."""
    env, fake = fake_lists()
    mgr = _mgr(env)
    before = fake.env_file.read_text()
    new = before + "extra|https://example.com/extra.txt|extra.conf\n"
    real = Remote.run_rc

    def cut(self, cmd, data=None, timeout=None):  # type: ignore[no-untyped-def]
        if data and cmd.startswith("umask 077; cat >"):
            data = data[: data.index(b"\n") + 1]  # only the first line arrives
        return real(self, cmd, data=data, timeout=timeout)

    monkeypatch.setattr(Remote, "run_rc", cut)
    res = mgr.apply_env(envfile.sha(before), new)
    assert not res.ok and "incomplete" in res.message
    assert fake.env_file.read_text() == before
    assert not list(fake.env_file.parent.glob("blocklists.env.new.*"))


def test_two_edits_in_one_second_keep_both_backups(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    mgr = _mgr(env)  # frozen clock: both swaps in the same second
    first = fake.env_file.read_text()
    second = first + "# one\n"
    r1 = mgr.apply_env(envfile.sha(first), second)
    r2 = mgr.apply_env(envfile.sha(second), second + "# two\n")
    assert r1.ok and r2.ok and r1.backup != r2.backup
    assert Path(r1.backup).read_text() == first  # the original was not overwritten
    assert Path(r2.backup).read_text() == second


def test_edit_whose_reply_was_lost_is_still_pending(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    conn = env.conn()
    mgr = _mgr(env)
    w = manage.ManageWorker(env.cfg, conn, mgr, clock=lambda: 1_800_000_000)
    real = listmgr.ListManager.apply_env

    def swapped_then_lost(self, base, new):  # type: ignore[no-untyped-def]
        real(self, base, new)
        raise listmgr.ListMgrError("timeout: command exceeded 30s")

    monkeypatch.setattr(listmgr.ListManager, "apply_env", swapped_then_lost)
    jid = store.job_enqueue(
        conn,
        "edit",
        json.dumps({"op": "toggle", "name": "oisd_big", "enabled": False}),
        "",
        source="tui",
        now=1_800_000_000,
    )
    w.step()
    job = store.job_get(conn, jid)
    assert job is not None and job.state == "done"
    assert "# oisd_big|" in fake.env_file.read_text()
    assert store.meta_get(conn, "lm_dirty")  # shown as pending, so it gets applied


def test_update_that_outlives_the_timeout_still_refreshes(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    conn = env.conn()
    mgr = _mgr(env)
    w = manage.ManageWorker(env.cfg, conn, mgr, clock=lambda: 1_800_000_000)

    def gone(*_a, **_k):  # type: ignore[no-untyped-def]
        raise listmgr.ListMgrError("timeout: command exceeded 900s")

    monkeypatch.setattr(mgr, "run_update", gone)
    jid = store.job_enqueue(conn, "update", "{}", "", source="tui", now=1_800_000_000)
    w.step()
    job = store.job_get(conn, jid)
    assert job is not None and job.state == "failed"
    assert "may still finish on the Firewalla" in json.loads(job.result)["error"]
    assert conn.execute("SELECT COUNT(*) FROM pull_requests WHERE claimed IS NULL").fetchone()[0]
    assert store.meta_get(conn, "lm_status")  # status refreshed: shows the run as running


def test_job_result_that_could_not_be_stored_is_retried(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    conn = env.conn()
    w = manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: 1_800_000_000)
    real = store.job_finish
    state = {"locked": True}

    def locked(*a, **k):  # type: ignore[no-untyped-def]
        if state["locked"]:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(store, "job_finish", locked)
    monkeypatch.setattr(manage.time, "sleep", lambda _s: None)
    jid = store.job_enqueue(conn, "refresh", "{}", "", source="tui", now=1_800_000_000)
    w.step()
    assert store.job_get(conn, jid).state == "running"  # type: ignore[union-attr]
    state["locked"] = False
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]


# ------------------------------------------------------------------ ALLOW_FILE


def test_allow_remove_never_rewrites_the_file_in_place(fake_lists, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow_file = tmp_path / "fw" / "00-allow.conf"
    env, _ = fake_lists(ALLOW_FILE=str(allow_file))
    keep = '    local-zone: "keep.example." transparent'
    allow_file.write_text(f'server:\n{keep}\n    local-zone: "gone.example." transparent\n')
    allow_file.chmod(0o640)
    inode = allow_file.stat().st_ino
    rc, _, err = Remote(env.cfg, local_prefix()).run_rc(
        allow.remove_command(env.cfg, "gone.example") or ""
    )
    assert rc == 0, err
    assert allow_file.read_text() == f"server:\n{keep}\n"
    assert allow_file.stat().st_ino != inode  # replaced by rename, never truncated
    assert stat.S_IMODE(allow_file.stat().st_mode) == 0o640
    assert [f.name for f in allow_file.parent.iterdir() if f.name.startswith(".")] == []


def test_allow_append_after_a_line_without_newline(fake_lists, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow_file = tmp_path / "fw" / "00-allow.conf"
    env, _ = fake_lists(ALLOW_FILE=str(allow_file))
    allow_file.write_text('server:\n    local-zone: "hand.example." transparent')  # no "\n"
    rc, _, err = Remote(env.cfg, local_prefix()).run_rc(
        allow.apply_command(env.cfg, "new.example") or ""
    )
    assert rc == 0, err
    assert allow_file.read_text().splitlines() == [
        "server:",
        '    local-zone: "hand.example." transparent',
        '    local-zone: "new.example." transparent',
    ]


# ------------------------------------------------------------------ mirrors


def test_missing_mirror_is_rebuilt_before_the_firewalla_copy_goes(make_env) -> None:  # type: ignore[no-untyped-def]
    """A mirror lost in a power cut used to keep its rotated file on the Firewalla forever."""
    env = make_env(REMOTE_DELETE="false")
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "x.example"))
    original = rotated.read_bytes()
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    fs = next(s for s in store.file_states(conn) if s.name == rotated.name)
    Path(fs.mirror_path).unlink()
    assert any("mirror missing" in w for w in reconcile_mirrors(conn))
    p.cfg = dataclasses.replace(p.cfg, remote_delete=True)
    stats = p.pull()
    assert not rotated.exists()
    assert Path(fs.mirror_path).read_bytes() == original
    assert any("repaired" in w for w in stats.warnings)
    assert total(conn) == 1  # rebuilding the archive never counts twice


def test_leftover_heal_file_is_removed_at_start(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.cfg.log_dir.mkdir(parents=True, exist_ok=True)
    leftover = env.cfg.log_dir / "blocks-1797350000-42.log.heal"
    leftover.write_bytes(b"x" * 10)
    reconcile_mirrors(conn, env.cfg.log_dir)
    assert not leftover.exists()


# ------------------------------------------------------------------ round 3 (§38)


def test_env_file_with_non_utf8_bytes_can_still_be_edited(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """A Latin-1 byte (an editor on another machine) made the compare-and-swap hash differ
    from the file's, so every edit failed with "changed on the Firewalla", forever."""
    env, fake = fake_lists()
    conn = env.conn()
    w = manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: 1_800_000_000)
    raw = fake.env_file.read_bytes().replace(b"# oisd\n", b"# oisd caf\xe9 list\n")
    fake.env_file.write_bytes(raw)
    jid = store.job_enqueue(
        conn,
        "edit",
        json.dumps({"op": "toggle", "name": "oisd_big", "enabled": False}),
        "",
        source="tui",
        now=1_800_000_000,
    )
    w.step()
    job = store.job_get(conn, jid)
    assert job is not None and job.state == "done", job.result
    # Only the toggled line changed; the byte blocktop cannot decode is written back as is.
    assert fake.env_file.read_bytes() == raw.replace(b"\noisd_big|", b"\n# oisd_big|")


def test_script_json_with_non_utf8_bytes_is_still_read() -> None:
    """``json.loads`` raises on invalid UTF-8 (a Latin-1 comment reaches --list-env as a
    description); that was reported as "not JSON" and list management stopped working."""
    raw = (
        b'{"schema":1,"ok":true,"file":"x","lines":[{"line":1,"kind":"list","name":"a",'
        b'"url":"https://example.com/a","output":"a.conf","description":"caf\xe9"}]}'
    )
    (line,) = listmgr.parse_list_env(raw)
    assert line.name == "a" and line.description.startswith("caf")


def test_check_url_ends_inside_its_timeout(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The script's own limit (3 x 600 s) outlived blocktop's 180 s: the check went on
    downloading on the Firewalla, and a retry started a second one."""
    env, _ = fake_lists()
    seen: list[tuple[str, float | None]] = []
    real = Remote.run_rc

    def spy(self, cmd, data=None, timeout=None):  # type: ignore[no-untyped-def]
        seen.append((cmd, timeout))
        return real(self, cmd, data=data, timeout=timeout)

    monkeypatch.setattr(Remote, "run_rc", spy)
    assert _mgr(env).check_url("https://example.com/list.txt").ok
    cmd, timeout = seen[-1]
    per = int(cmd.split("CHECK_MAX_TIME=")[1].split()[0])
    tries = int(cmd.split("MAX_RETRIES=")[1].split()[0])
    delay = int(cmd.split("RETRY_DELAY=")[1].split()[0])
    assert timeout is not None and tries * per + (tries - 1) * delay < timeout


def test_stream_timeout_fires_while_output_keeps_coming(make_env) -> None:  # type: ignore[no-untyped-def]
    """The deadline was only checked after 0.5 s of silence: a run that kept printing was
    never stopped by LIST_UPDATE_TIMEOUT."""
    env = make_env()
    remote = Remote(env.cfg, local_prefix())
    with pytest.raises(RemoteError) as exc:
        remote.stream("for i in $(seq 1 60); do echo tick; sleep 0.1; done", 1.0, lambda *_: None)
    assert exc.value.kind == "timeout"


class RotatesWhileReadingDot1(Remote):
    """Firewalla rotates again (``.1`` → ``.2``, current → ``.1``) while ``.1`` is read."""

    def __init__(self, cfg, env) -> None:  # type: ignore[no-untyped-def]
        super().__init__(cfg, local_prefix())
        self.env, self.done = env, False

    def read_acl(self, suffix, inode, offset, length, out) -> None:  # type: ignore[no-untyped-def]
        if suffix == ".1" and not self.done:
            self.done = True
            self.env.acl_rotate()
        super().read_acl(suffix, inode, offset, length, out)


def test_acl_dot1_rotated_mid_read_is_recovered_not_skipped(make_env) -> None:  # type: ignore[no-untyped-def]
    """The poll moved its position to the current file before stopping, so the unread rest
    of ``.1`` was skipped with no gap recorded."""
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    env.clock.now = T0 + 10
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    env.acl_append(acl_line(T0 + 11, "lost.example", MAC1))
    env.acl_rotate()  # the file we read is .1 now
    env.acl_append(acl_line(T0 + 12, "b.example", MAC1))
    env.clock.now = T0 + 20
    acl.poll(conn, RotatesWhileReadingDot1(env.cfg, env), env.cfg, int(env.clock.now))
    _gzip_dot2(env, T0 + 21)  # and Firewalla compresses it
    env.acl_append(acl_line(T0 + 22, "c.example", MAC1))
    env.clock.now = T0 + 30
    stats = _acl_poll(env, conn)
    assert not stats.gap
    assert set(_acl_rows(conn)) == {"a.example", "lost.example", "b.example", "c.example"}
    assert store.meta_get(conn, "acl_gaps") is None


def test_acl_corrupt_archive_leaves_the_gap_open(make_env) -> None:  # type: ignore[no-untyped-def]
    """``zcat | head`` hid zcat's failure: a truncated or corrupt ``.N.gz`` (one logrotate
    is still writing) was taken as complete and the gap declared closed."""
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    env.clock.now = T0 + 10
    env.acl_append(acl_line(T0, "a.example", MAC1))
    _acl_poll(env, conn)
    env.acl_append(acl_line(T0 + 11, "lost.example", MAC1))
    env.acl_copytruncate()
    env.acl_append(acl_line(T0 + 12, "lost2.example", MAC1))
    env.acl_copytruncate()
    _gzip_dot2(env, T0 + 20)
    gz = env.acl.with_name(env.acl.name + ".2.gz")
    gz.write_bytes(gz.read_bytes()[:-12])  # cut short: no CRC/size trailer
    os.utime(gz, (T0 + 20, T0 + 20))
    env.clock.now = T0 + 30
    assert _acl_poll(env, conn).gap
    assert store.meta_get(conn, "acl_gaps") == "1"


def test_busy_database_does_not_crash_the_ui(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Indexing a large list holds the write lock for longer than the busy timeout; ``r``,
    follow mode or a list action then raised "database is locked" and the TUI exited."""
    env = make_env(LIST_MANAGE="on")
    conn = env.conn()
    monkeypatch.setattr(data, "WRITE_BUSY_MS", 100)
    holder = sqlite3.connect(env.cfg.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        reader = data.Reader(env.cfg)
        assert reader.queue_job("refresh", {}, "refresh") is None
        assert reader.request_pull("manual") is False
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert reader.queue_job("refresh", {}, "refresh") is not None  # fine once it is free
    conn.close()


def test_export_names_differ_in_the_repeated_dst_hour() -> None:
    """01:30:00 EDT and 01:30:00 EST (one hour apart) gave the same file name."""
    tz = ZoneInfo("America/New_York")
    first = 1_793_511_000  # 2026-11-01 01:30:00 EDT
    assert app.export_stamp(first, tz) != app.export_stamp(first + 3600, tz)


def test_leftover_list_copy_is_removed_at_start(make_env) -> None:  # type: ignore[no-untyped-def]
    """A kill mid-index left ``.list.tmp`` (up to LIST_MAX_MB) in the database volume."""
    env = make_env()
    leftover = env.cfg.db_path.parent / pull.LIST_TMP_NAME
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_bytes(b"x" * 1024)
    pull.remove_stale_temp(env.cfg)
    assert not leftover.exists()


# ------------------------------------------- edit cut off by a restart (§39)

EDIT_NOW = 1_800_000_000


def _toggle_job(conn, name: str = "oisd_big") -> int:  # type: ignore[no-untyped-def]
    jid = store.job_enqueue(
        conn,
        "edit",
        json.dumps({"op": "toggle", "name": name, "enabled": False}),
        "",
        source="tui",
        now=EDIT_NOW,
    )
    assert jid is not None
    return jid


def _killed_mid_edit(env, fake, *, landed: bool):  # type: ignore[no-untyped-def]
    """The database and file as a kill around the swap leaves them: job still running,
    ``lm_edit_inflight`` set, the new file in place (``landed``) or not."""
    conn = env.conn()
    jid = _toggle_job(conn)
    store.job_claim(conn, EDIT_NOW)
    text = fake.env_file.read_text()
    new = envfile.set_enabled(text, "oisd_big", False)
    store.meta_set(conn, lm_applied_sha=envfile.sha(text))
    if landed:
        assert _mgr(env).apply_env(envfile.sha(text), new).ok
    mark = {"job": jid, "name": "oisd_big", "sha": envfile.sha(new)}
    store.meta_set(conn, lm_edit_inflight=json.dumps(mark))
    return conn, jid


def test_edit_marker_is_held_only_while_the_swap_runs(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    conn = env.conn()
    w = manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: EDIT_NOW)
    real = listmgr.ListManager.apply_env
    seen: list[str | None] = []

    def spy(self, base, new):  # type: ignore[no-untyped-def]
        seen.append(store.meta_get(conn, "lm_edit_inflight"))
        return real(self, base, new)

    monkeypatch.setattr(listmgr.ListManager, "apply_env", spy)
    jid = _toggle_job(conn)
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]
    mark = json.loads(seen[0] or "{}")
    assert mark == {"job": jid, "name": "oisd_big", "sha": envfile.sha(fake.env_file.read_text())}
    assert store.meta_get(conn, "lm_edit_inflight") is None


def test_edit_that_landed_before_a_restart_is_done_and_pending(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """A restart between the swap and job_finish showed the edit as failed and not pending;
    retrying was a no-op, so it stayed unapplied until some later update."""
    env, fake = fake_lists()
    conn, jid = _killed_mid_edit(env, fake, landed=True)
    w = manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: EDIT_NOW + 30)
    assert store.job_get(conn, jid).state == "failed"  # type: ignore[union-attr]
    w.step()
    job = store.job_get(conn, jid)
    assert job is not None and job.state == "done"
    assert "confirmed after an interruption" in json.loads(job.result)["message"]
    assert store.meta_get(conn, "lm_dirty")
    assert json.loads(store.meta_get(conn, "lm_dirty_names") or "[]") == ["oisd_big"]
    assert store.meta_get(conn, "lm_edit_inflight") is None


def test_edit_that_never_landed_stays_failed(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    before = fake.env_file.read_text()
    conn, jid = _killed_mid_edit(env, fake, landed=False)
    manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: EDIT_NOW + 30).step()
    job = store.job_get(conn, jid)
    assert job is not None and job.state == "failed"
    assert "did not reach the Firewalla" in json.loads(job.result)["error"]
    assert store.meta_get(conn, "lm_dirty") is None
    assert fake.env_file.read_text() == before
    assert store.meta_get(conn, "lm_edit_inflight") is None


def test_edit_check_waits_for_the_firewalla(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    conn, jid = _killed_mid_edit(env, fake, landed=True)
    mgr = _mgr(env)
    clock = {"now": EDIT_NOW + 30}
    w = manage.ManageWorker(env.cfg, conn, mgr, clock=lambda: clock["now"])
    real = mgr.read_env

    def down() -> str:
        raise RemoteError("network", "no route to host")

    monkeypatch.setattr(mgr, "read_env", down)
    w.step()
    assert store.meta_get(conn, "lm_edit_inflight") is not None  # kept, not guessed
    monkeypatch.setattr(mgr, "read_env", real)
    w.step()  # not due yet
    assert store.meta_get(conn, "lm_edit_inflight") is not None
    clock["now"] += manage.INFLIGHT_RETRY
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]


def test_next_edit_settles_an_older_cut_off_edit_first(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    conn, jid = _killed_mid_edit(env, fake, landed=True)
    w = manage.ManageWorker(env.cfg, conn, _mgr(env), clock=lambda: EDIT_NOW + 30)
    w._inflight_at = None  # start-up check not reached yet
    second = _toggle_job(conn, "hagezi_pro")
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]
    assert store.job_get(conn, second).state == "done"  # type: ignore[union-attr]
    names = json.loads(store.meta_get(conn, "lm_dirty_names") or "[]")
    assert names == ["hagezi_pro", "oisd_big"]
    assert store.meta_get(conn, "lm_edit_inflight") is None


# ================================================================ round 4 (plan.md §40)

# ----------------------------------------------------------------- clocks


def test_remote_now_reads_the_real_clock(make_env) -> None:  # type: ignore[no-untyped-def]
    remote = Remote(make_env().cfg, local_prefix())
    assert abs(REAL_REMOTE_NOW(remote) - time.time()) < 5


@pytest.mark.parametrize("days", [-400, 400])
def test_wrong_local_clock_reads_and_prunes_nothing(make_env, monkeypatch, days) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="0")
    fw_now = int(env.clock.now)
    monkeypatch.setattr(Remote, "now", lambda _self: fw_now)
    env.append(block_line(fw_now, "first.example"))
    conn = env.conn()
    puller = env.puller(conn)
    puller.pull()
    env.append(block_line(fw_now, "second.example"))

    env.clock.now = fw_now + days * 86400
    d = Daemon(env.cfg, conn, puller, clock=env.clock, stop=threading.Event())
    d._maintenance(int(env.clock.now))
    assert total(conn) == 1  # the history is still there
    assert d.run_pull("scheduled") is False
    assert "clock" in str(store.meta_get(conn, "last_error"))

    env.clock.now = fw_now + 60  # NTP has set it
    assert d.run_pull("scheduled") is True
    assert store.top(conn, 0, 5) == [("first.example", 1), ("second.example", 1)]


def test_clock_set_back_does_not_stop_the_schedule(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="0", CLIENTS="on")
    conn = env.conn()
    right = env.clock.now
    env.clock.now = right + 20 * 3600  # booted with a clock that was ahead
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=threading.Event())
    d.tick()
    pulls = len(store.recent_pulls(conn))
    env.clock.now = right
    d.tick()
    assert d.next_pull <= right + env.cfg.pull_interval_minutes * 60
    assert d._acl_due() <= right + env.cfg.client_pull_minutes * 60
    env.clock.now = right + env.cfg.pull_interval_minutes * 60 + 1
    d.tick()
    assert len(store.recent_pulls(conn)) == pulls + 1


def test_wait_is_not_stretched_by_a_clock_set_back(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    waits: list[float] = []

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout or 0)
            env.clock.now += -3600 if len(waits) == 1 else timeout or 0
            if len(waits) > 20:
                self.set()
            return self.is_set()

    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=Stop())
    d._wait(6)
    assert len(waits) <= 5


def test_clock_steps_do_not_distort_the_query_count() -> None:
    day = 86400.0
    # A real restart hidden by a clock set back one hour: the counter went down.
    assert store._deltas([(10_000, 900_000, 9, day), (6_700, 50, 1, 60.0)]) == (50, 1)
    # No restart, clock set forward two hours: only the 100 new queries.
    assert store._deltas([(10_000, 900_000, 9, day), (17_500, 900_100, 9, day + 300)]) == (100, 0)


# ------------------------------------------------------------ SQLite temp files

VACUUM_PROBE = """
import os, sys
from blocktop import cli
cfg = cli._load(require_ssh=False)
from blocktop import store
conn = store.connect_rw(cfg.db_path)
conn.execute("CREATE TABLE filler AS WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1"
             " FROM n WHERE i < 60000) SELECT i, hex(randomblob(60)) AS x FROM n")
seen = set()
def look():
    for fd in os.listdir("/proc/self/fd"):
        try:
            seen.add(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            pass
    return 0
conn.set_progress_handler(look, 5000)
store.vacuum(conn)
print("\\n".join(p for p in seen if "(deleted)" in p))  # SQLite unlinks its temp files at once
"""


def test_vacuum_works_beside_the_database_not_in_tmp(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    db_dir = make_env().cfg.db_path.parent
    db_dir.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in {"SQLITE_TMPDIR", "TMPDIR"}}
    out = subprocess.run(
        [sys.executable, "-c", VACUUM_PROBE],
        env={**env, "DB_PATH": str(db_dir / "blocktop.db"), "RUN_DIR": str(tmp_path / "run")},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    temps = [p for p in out if p]
    assert temps
    assert all(p.startswith(str(db_dir)) for p in temps)


# --------------------------------------------------------------- list management


def test_edit_is_settled_later_when_the_connection_stays_down(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    conn = env.conn()
    mgr = _mgr(env)
    clock = {"now": EDIT_NOW}
    w = manage.ManageWorker(env.cfg, conn, mgr, clock=lambda: clock["now"])
    real, state = mgr.remote.run_rc, {"down": False}

    def run_rc(cmd: str, data: bytes | None = None, timeout: float | None = None):  # type: ignore[no-untyped-def]
        if state["down"]:
            raise RemoteError("network", "no route to host")
        out = real(cmd, data, timeout)
        if "mv -f" in cmd:  # the swap ran; then the connection was gone
            state["down"] = True
            raise RemoteError("network", "connection reset")
        return out

    monkeypatch.setattr(mgr.remote, "run_rc", run_rc)
    jid = _toggle_job(conn)
    w.step()
    assert "# oisd_big|" in fake.env_file.read_text()  # live on the Firewalla
    assert store.job_get(conn, jid).state == "failed"  # type: ignore[union-attr]
    assert store.meta_get(conn, "lm_edit_inflight") is not None

    state["down"] = False
    clock["now"] += manage.INFLIGHT_RETRY
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]
    assert store.meta_get(conn, "lm_dirty")  # pending, so it gets applied
    assert store.meta_get(conn, "lm_edit_inflight") is None


def test_list_manager_starts_once_the_database_is_free(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, _fake = fake_lists()
    conn = env.conn()
    stop = threading.Event()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=stop)
    monkeypatch.setattr("blocktop.daemon.MANAGE_RETRY", 0.01)
    real, calls = store.connect_rw, []

    def connect(path: Path) -> sqlite3.Connection:
        calls.append(path)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(path)

    monkeypatch.setattr("blocktop.daemon.store.connect_rw", connect)
    ran = threading.Event()
    monkeypatch.setattr(manage.ManageWorker, "run_forever", lambda _self: (ran.set(), stop.set()))
    thread = d._start_manage()
    assert ran.wait(5)
    thread.join(5)
    assert len(calls) == 2


# --------------------------------------------------------------- rotation, start-up


class RenameRefused(Remote):
    def rename_active(self, epoch: int) -> str:
        raise RemoteError("command", "exit 1: mv: Permission denied")


def test_refused_rename_is_a_warning_not_a_failed_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn = env.conn()
    puller = env.puller(conn, RenameRefused(env.cfg, local_prefix()))
    puller.pull()
    env.append(block_line(int(env.clock.now), "a.example"))
    env.clock.now += 3700
    stats = puller.pull()
    assert stats.blocks == 1
    assert any("rotation failed" in w for w in stats.warnings)
    assert store.meta_get(conn, "rotate_pending") is None
    assert str(store.meta_get(conn, "rotation_status")).startswith("disabled")  # raises the alert


def test_ui_waits_for_a_database_without_tables(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(env.cfg.db_path).close()
    env.cfg.db_path.touch()
    reader = data.Reader(env.cfg)
    assert reader.status().status == "no daemon"
    env.conn().close()
    assert reader.conn() is not None
