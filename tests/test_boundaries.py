"""External-boundary failures: interrupted runs, failed commits, odd clocks, odd replies.

Each test reproduces one way an unexpected input, partial write or interrupted run used to
lose data silently, crash the daemon or repeat work on retry (plan.md §32).
"""

from __future__ import annotations

import http.client
import logging
import os
import shutil
import sqlite3
import threading
from collections import namedtuple
from pathlib import Path

import pytest

from blocktop import acl, alerts, clients, config, lists, store
from blocktop.daemon import WATCHDOG_TIMEOUTS, Daemon, Watchdog
from blocktop.pull import MAX_CLOCK_SKEW_SECONDS, DiskLowError
from blocktop.remote import Remote, RemoteError, local_prefix
from tests.conftest import SAMPLE, T0, acl_line, block_line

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
    assert _acl_rows(conn) == ["a.example", "c.example"]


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
