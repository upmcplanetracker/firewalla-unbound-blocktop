"""Boundary hardening, round 5 (plan.md §42): each test fails on v2.4.1."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from blocktop import acl, alerts, cli, envfile, listmgr, reimport, store
from blocktop.daemon import Daemon
from blocktop.listmgr import ListManager, ListMgrError
from blocktop.manage import ManageWorker
from blocktop.pull import LOG_MISSING, pull_lock, reconcile_mirrors
from blocktop.remote import Remote, local_prefix
from blocktop.ui.app import BlocktopApp
from tests.conftest import T0, acl_line, block_line
from tests.test_log_guard import _guard


def _total(conn) -> int:  # type: ignore[no-untyped-def]
    return store.total(conn, 0)


def _mgr(env) -> ListManager:  # type: ignore[no-untyped-def]
    return ListManager(env.cfg, Remote(env.cfg, local_prefix()))


def _worker(env, conn) -> ManageWorker:  # type: ignore[no-untyped-def]
    return ManageWorker(env.cfg, conn, _mgr(env), clock=env.clock)


# ------------------------------------------------------------------ restored database


def test_restored_database_does_not_destroy_the_mirror(make_env) -> None:  # type: ignore[no-untyped-def]
    """Restoring an older database cut the mirrors back to it at start: the only copy of blocks
    already deleted on the Firewalla, and what ``reimport`` is documented to restore from."""
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn = env.conn()
    env.append(block_line(T0, "early.example"))
    env.puller(conn).pull()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    backup = env.cfg.db_path.with_suffix(".bak")
    shutil.copy(env.cfg.db_path, backup)
    env.append("".join(block_line(T0 + i, f"late{i}.example") for i in range(1, 9)))
    env.clock.now += 7200
    env.puller(conn).pull()  # rotated, verified, deleted on the Firewalla
    assert _total(conn) == 9
    conn.close()
    for ext in ("-wal", "-shm"):
        Path(f"{env.cfg.db_path}{ext}").unlink(missing_ok=True)
    shutil.copy(backup, env.cfg.db_path)

    conn = env.conn()
    reconcile_mirrors(conn, env.cfg.log_dir)
    env.clock.now += 60
    env.puller(conn).pull()
    assert reimport.run(env.cfg, conn, clock=env.clock).added == 8
    assert _total(conn) == 9
    assert reimport.run(env.cfg, conn, clock=env.clock).added == 0


# ------------------------------------------------------------------ log missing on the Firewalla


def test_file_missing_from_one_listing_is_not_counted_twice(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_DELETE="false")
    conn = env.conn()
    env.append("".join(block_line(T0 + i, "same.example") for i in range(0, 30, 3)))
    env.puller(conn).pull()
    away = env.fw_dir.parent / "away"
    env.active.rename(away)
    env.clock.now += 60
    assert any("not found" in w for w in env.puller(conn).pull().warnings)
    away.rename(env.active)
    env.append(block_line(T0 + 60, "new.example"))
    env.clock.now += 60
    stats = env.puller(conn).pull()
    assert any("is back" in w for w in stats.warnings)
    assert _total(conn) == 11


def test_new_log_on_a_reused_inode_is_read_from_the_start(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_DELETE="false")
    conn = env.conn()
    env.append(block_line(T0, "old.example"))
    env.puller(conn).pull()
    away = env.fw_dir.parent / "away"
    env.active.rename(away)
    env.puller(conn).pull()
    away.write_text(block_line(T0 + 5, "new1.example") + block_line(T0 + 6, "new2.example"))
    away.rename(env.active)  # same inode, other content
    env.puller(conn).pull()
    assert _total(conn) == 3


def test_deleted_log_is_reopened(make_env) -> None:  # type: ignore[no-untyped-def]
    """Unbound kept writing to the deleted file: pulls were "ok" without blocks for good."""
    env = make_env()
    conn = env.conn()
    env.append(block_line(T0, "a.example"))
    env.puller(conn).pull()
    env.active.unlink()
    env.clock.now += 60
    stats = env.puller(conn).pull()
    assert env.active.exists()
    assert any("opened it again" in w for w in stats.warnings)
    env.append(block_line(T0 + 61, "b.example"))
    env.puller(conn).pull()
    assert _total(conn) == 2


def test_file_unbound_still_writes_to_is_never_deleted(make_env) -> None:  # type: ignore[no-untyped-def]
    """The log guard's rename without its reopen yet, and Unbound does not answer: the part
    looks finished, but deleting it would lose what Unbound writes to it."""
    env = make_env()
    conn = env.conn()
    env.append(block_line(T0, "a.example"))
    env.puller(conn).pull()
    part = env.fw_dir / f"blocks.log.{T0 + 10}"
    env.active.rename(part)
    env.reopen_fails()
    env.clock.now += 60
    env.puller(conn).pull()
    assert part.exists()
    assert store.meta_get(conn, "rotation_status") == LOG_MISSING
    active = alerts.evaluate(env.cfg, store.meta_all(conn), int(env.clock.now), 0)
    assert "rotation" in active
    with part.open("a") as fh:
        fh.write(block_line(T0 + 61, "b.example"))
    part.rename(env.active)  # the guard undid its rename
    env.puller(conn).pull()
    assert _total(conn) == 2
    assert store.meta_get(conn, "rotation_status") == "ok"


def test_no_reopen_before_logging_was_ever_set_up(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.unlink()
    env.puller(env.conn()).pull()
    assert not env.active.exists()


def test_guard_reopens_a_deleted_log(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.unlink()
    assert _guard(env).returncode == 0
    assert env.active.exists()


# ------------------------------------------------------------------ alerts, health, status


@pytest.fixture
def redirecting() -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    """A server that answers POST with 301 (http to https) and GET with a web page."""
    seen: list[tuple[str, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(("POST", self.headers.get("Authorization")))
            self.send_response(301)
            self.send_header("Location", f"http://localhost:{srv.server_port}/secret-topic")
            self.end_headers()

        def do_GET(self) -> None:
            seen.append(("GET", self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/secret-topic", seen
    srv.shutdown()
    srv.server_close()


def test_redirected_alert_is_not_counted_as_sent(make_env, redirecting, caplog) -> None:  # type: ignore[no-untyped-def]
    url, seen = redirecting
    env = make_env(NOTIFY_URL=url, NOTIFY_TOKEN="tk_secret")  # noqa: S106
    alert = alerts.Alert("stale", "t", "m")
    assert not alerts._deliver(alerts.http_sender(env.cfg), alert, resolved=False)
    assert [m for m, _ in seen] == ["POST"]  # the token never went to the other host
    assert "NOTIFY_URL" in caplog.text and "secret-topic" not in caplog.text


def test_heartbeat_from_the_future_is_unhealthy(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    path = env.cfg.health_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    monkeypatch.setattr(cli, "_load", lambda require_ssh: env.cfg)
    assert cli._healthcheck() == 0
    ahead = time.time() + 7200
    os.utime(path, (ahead, ahead))
    assert cli._healthcheck() == 1


def test_pull_that_finds_the_lock_taken_does_not_show_pulling(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    daemon = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock)
    store.meta_set(conn, status="ok")
    with pull_lock(env.cfg.lock_path):
        assert not daemon.run_pull("manual")
    assert store.meta_get(conn, "status") == "ok"


# ------------------------------------------------------------------ list index


def test_kill_between_list_index_and_owner_rebuild(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    conf = Path(env.cfg.list_dir) / "mine.conf"
    conf.write_text('server:\n    local-zone: "a.example." always_null\n')

    class Killed(BaseException):
        pass

    def die(_conn: sqlite3.Connection) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(store, "rebuild_zone_owner", die)
        with pytest.raises(Killed):
            env.puller(conn).pull()
    env.append(block_line(T0, "a.example"))
    env.puller(conn).pull()  # the list file itself has not changed
    assert [c.name for c in store.lists_top(conn, 0)] == ["mine"]
    assert store.meta_get(conn, "zone_owner_stale") is None


# ------------------------------------------------------------------ client log


def test_acl_rotation_after_a_poll_of_an_empty_file(make_env) -> None:  # type: ignore[no-untyped-def]
    """Polled right after a rotation (current file empty), then rotated again: the lines in
    ``.1`` were skipped, and no gap was recorded."""
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.puller(conn)
    remote = Remote(env.cfg, local_prefix())

    def poll(at: int) -> acl.AclStats:
        return acl.poll(conn, remote, env.cfg, T0 + at)

    env.acl_append(acl_line(T0, "one.example"))
    poll(1)
    env.acl_append(acl_line(T0 + 2, "two.example"))
    env.acl_copytruncate()
    poll(3)
    assert not poll(4).gap  # still empty, still the same .1
    env.acl_append(acl_line(T0 + 5, "three.example"))
    env.acl_copytruncate()
    env.acl_append(acl_line(T0 + 6, "four.example"))
    poll(7)
    assert not poll(8).gap
    names = [str(d) for (d,) in conn.execute("SELECT domain FROM acl_events ORDER BY ts")]
    assert names == ["one.example", "two.example", "three.example", "four.example"]


# ------------------------------------------------------------------ list management


def test_update_and_schedule_use_the_edited_env_file(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """With LIST_ENV_FILE set, edits went there and the update ran on the script's own default
    file: the edits were never applied, and shown as applied."""
    env, fake = fake_lists()
    mgr = _mgr(env)
    mgr.run_update(lambda _e: None, lambda _l: None)
    mgr.set_schedule("1 2 * * *")
    assert [c.endswith(f" --env {fake.env_file}") for c in fake.raw_calls()] == [True, True]


TWICE = (
    "# oisd|https://old.example/a|oisd.conf\n"
    "oisd|https://new.example/a|oisd.conf\n"
    "other|https://other.example/a|other.conf\n"
)


def test_edits_change_the_active_line_not_its_commented_copy() -> None:
    old, new, other, _ = TWICE.split("\n")
    assert envfile.set_enabled(TWICE, "oisd", False) == f"{old}\n# {new}\n{other}\n"
    assert "\noisd|https://x.example/b|" in envfile.edit(TWICE, "oisd", url="https://x.example/b")
    assert envfile.delete(TWICE, "other") == f"{old}\n{new}\n"
    assert envfile.move(TWICE, "oisd", 1).index(other) < envfile.move(TWICE, "oisd", 1).index(new)
    # Only the commented copy left: that one.
    assert envfile.set_enabled(f"{old}\n", "oisd", True) == f"{old[2:]}\n"


async def test_manage_mode_with_a_commented_copy_of_a_list(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """Two rows with the same key ended the TUI."""
    env, fake = fake_lists()
    fake.env_file.write_text(TWICE)
    assert _worker(env, env.conn()).snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        assert app.lm_mode
        assert app.query_one("#lm-table").row_count == 2  # type: ignore[attr-defined]


def test_one_per_name_prefers_the_active_line() -> None:
    lines = [
        listmgr.EnvLine(1, "disabled", "a", "u1"),
        listmgr.EnvLine(2, "list", "a", "u2"),
        listmgr.EnvLine(3, "disabled", "b", "u3"),
        listmgr.EnvLine(4, "disabled", "b", "u4"),
        listmgr.EnvLine(5, "comment"),
    ]
    assert [ln.line for ln in listmgr.one_per_name(lines)] == [2, 3, 5]


def test_removing_an_allow_that_is_written_differently_is_not_a_success(
    fake_lists, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    allow = tmp_path / "allow.conf"
    text = 'server:\nlocal-zone: "x.example" always_transparent # mine\n'
    allow.write_text(text)
    env, _ = fake_lists(ALLOW_FILE=str(allow))
    with pytest.raises(ListMgrError, match="nothing removed"):
        _mgr(env).set_allowed("x.example", False)
    assert allow.read_text() == text
    _mgr(env).set_allowed("y.example", True)
    assert "removed" in _mgr(env).set_allowed("y.example", False)
    assert allow.read_text() == text


def _locked(monkeypatch, name: str, times: int, only: str = "") -> None:  # type: ignore[no-untyped-def]
    """``store.<name>`` fails as "database is locked" the first ``times`` calls (with key ``only``)."""  # noqa: E501
    real, left = getattr(store, name), [times]

    def flaky(*args: object, **kwargs: object) -> object:
        if left[0] and (not only or only in kwargs):
            left[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, name, flaky)


@pytest.mark.parametrize("times", [1, 5])
def test_saved_edit_is_pending_even_if_the_database_was_locked(  # type: ignore[no-untyped-def]
    fake_lists, monkeypatch, times
) -> None:
    """The edit was live on the Firewalla, its job "failed" and nothing said it was pending."""
    env, fake = fake_lists()
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    conn = env.conn()
    worker = _worker(env, conn)
    before = fake.env_file.read_text()
    params = json.dumps({"op": "toggle", "name": "oisd_big", "enabled": False})
    store.job_enqueue(conn, "edit", params, "toggle", source="tui", now=1)
    _locked(monkeypatch, "meta_set", times, only="lm_dirty")
    worker.step()
    env.clock.now += 120
    worker.step()
    assert fake.env_file.read_text() != before
    assert store.meta_get(conn, "lm_dirty")
    assert store.meta_get(conn, "lm_edit_inflight") is None
    assert store.job_latest(conn)[0].state == "done"


def test_finished_update_is_not_failed_by_a_locked_database(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    conn = env.conn()
    worker = _worker(env, conn)
    store.meta_set(conn, lm_dirty=1)
    store.job_enqueue(conn, "update", "{}", "update", source="tui", now=1)
    _locked(monkeypatch, "request_pull", 99)
    worker.step()
    assert store.job_latest(conn)[0].state == "done"
    assert store.meta_get(conn, "lm_dirty") is None


def test_meta_set_is_all_or_nothing(make_env) -> None:  # type: ignore[no-untyped-def]
    conn = make_env().conn()

    class Bad:
        def __str__(self) -> str:
            raise RuntimeError("killed here")

    with pytest.raises(RuntimeError):
        store.meta_set(conn, first=1, second=Bad())
    assert store.meta_get(conn, "first") is None
