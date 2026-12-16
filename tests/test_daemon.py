"""Daemon: retries, no-retry failures, circuit breaker, pull-now, busy lock, disk guard."""

from __future__ import annotations

import threading

import pytest

from blocktop import store
from blocktop.daemon import Daemon
from blocktop.pull import DiskLowError, PullStats, pull_lock
from blocktop.remote import Remote, RemoteError, local_prefix
from tests.conftest import SAMPLE


class FlakyRemote(Remote):
    """Raises a given RemoteError for the first ``fails`` list_files calls."""

    def __init__(self, cfg, kind: str, fails: int) -> None:  # type: ignore[no-untyped-def]
        super().__init__(cfg, local_prefix())
        self.kind, self.fails, self.calls = kind, fails, 0

    def list_files(self):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.calls <= self.fails:
            raise RemoteError(self.kind, "injected")
        return super().list_files()


def make(env, remote=None):  # type: ignore[no-untyped-def]
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn, remote), clock=env.clock, stop=threading.Event())
    return d, conn


def test_timeout_retries_then_succeeds(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="3")
    env.append(SAMPLE.read_text())
    remote = FlakyRemote(env.cfg, "timeout", fails=2)
    d, conn = make(env, remote)
    assert d.run_pull("scheduled") is True
    assert remote.calls == 3
    assert store.meta_get(conn, "status") == "ok"
    assert store.total(conn, 0) == 9


@pytest.mark.parametrize("kind", ["auth", "hostkey"])
def test_auth_and_hostkey_never_retry(make_env, kind: str) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="3")
    remote = FlakyRemote(env.cfg, kind, fails=99)
    d, conn = make(env, remote)
    assert d.run_pull("scheduled") is False
    assert remote.calls == 1
    assert kind in str(store.meta_get(conn, "last_error"))


def test_breaker_opens_after_threshold(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="0", BREAKER_THRESHOLD="3", BREAKER_COOLDOWN_MINUTES="30")
    d, conn = make(env, FlakyRemote(env.cfg, "network", fails=99))
    for _ in range(3):
        d.run_pull("scheduled")
    assert store.meta_get(conn, "status") == "breaker-open"
    assert d.breaker_until == int(env.clock.now) + 1800
    # Follow requests are ignored while open; scheduled pull waits for cooldown.
    store.request_pull(conn, "follow", int(env.clock.now))
    d.next_pull = int(env.clock.now)
    before = len(store.recent_pulls(conn))
    d.tick()
    assert len(store.recent_pulls(conn)) == before


def test_success_resets_failures(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_MAX_RETRIES="0")
    remote = FlakyRemote(env.cfg, "network", fails=2)
    d, conn = make(env, remote)
    d.run_pull("scheduled")
    d.run_pull("scheduled")
    assert d.failures == 2
    assert d.run_pull("manual") is True
    assert d.failures == 0
    assert store.meta_get(conn, "consecutive_failures") == "0"


def test_manual_request_runs_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(SAMPLE.read_text())
    d, conn = make(env)
    d.next_pull = int(env.clock.now) + 9999
    store.request_pull(conn, "manual", int(env.clock.now))
    store.request_pull(conn, "manual", int(env.clock.now))  # coalesced
    d.tick()
    pulls = store.recent_pulls(conn)
    assert len(pulls) == 1 and pulls[0][2] == "manual"
    assert store.claim_pull_requests(conn, int(env.clock.now)) is None


def test_overlapping_pull_is_refused(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d, conn = make(env)
    with pull_lock(env.cfg.lock_path):
        assert d.run_pull("manual") is False
    assert store.recent_pulls(conn)[0][4] == "busy"


def test_disk_low_is_reported(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d, conn = make(env)

    def low(self) -> PullStats:  # type: ignore[no-untyped-def]
        raise DiskLowError("1 MB free")

    monkeypatch.setattr(type(d.puller), "check_disk", low)
    assert d.run_pull("scheduled") is False
    assert store.meta_get(conn, "status") == "disk-low"


def test_schedule_advances(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_INTERVAL_MINUTES="60", PULL_STARTUP_DELAY="0")
    d, conn = make(env)
    start = d.next_pull
    d.tick()
    assert d.next_pull == start + 3600
    assert store.meta_get(conn, "next_pull") == str(start + 3600)


def test_heartbeat_logs_next_pull(make_env, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="3600")
    d, _conn = make(env)
    caplog.set_level("INFO", logger="blocktop.daemon")
    d.tick()
    assert "heartbeat" not in caplog.text
    env.clock.now += 15 * 60
    d.tick()
    d.tick()  # once per interval
    assert caplog.text.count("heartbeat:") == 1
    assert "45 min left" in caplog.text


def test_heartbeat_can_be_disabled(make_env, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="3600", HEARTBEAT_MINUTES="0")
    d, _conn = make(env)
    caplog.set_level("INFO", logger="blocktop.daemon")
    env.clock.now += 1800
    d.tick()
    assert "heartbeat" not in caplog.text


@pytest.mark.parametrize(("seconds_left", "lines"), [(30, 0), (60, 0), (61, 1)])
def test_heartbeat_skipped_near_pull(make_env, caplog, seconds_left: int, lines: int) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_STARTUP_DELAY="3600")
    d, _conn = make(env)
    caplog.set_level("INFO", logger="blocktop.daemon")
    env.clock.now = d.next_pull - seconds_left
    d.tick()
    assert caplog.text.count("heartbeat:") == lines
