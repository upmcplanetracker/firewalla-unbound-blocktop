"""``blocktop reimport``: only what the database lacks is added, exactly once."""

from __future__ import annotations

import pytest

from blocktop import cli, reimport, store
from blocktop.pull import pull_lock
from tests.conftest import T0, acl_line, block_line

DATA = ("hits", "hits_daily", "raw_blocks", "domains")


def _dump(conn) -> dict[str, list[tuple[object, ...]]]:  # type: ignore[no-untyped-def]
    return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall()) for t in DATA}  # noqa: S608


def _run(env, conn, **kw) -> reimport.Result:  # type: ignore[no-untyped-def]
    return reimport.run(env.cfg, conn, clock=env.clock, lock_wait=0, **kw)


def _pulled(env):  # type: ignore[no-untyped-def]
    """Two pulls with a rotation between them: two mirrors, one closed."""
    conn = env.conn()
    puller = env.puller(conn)
    puller.pull()
    env.append("".join(block_line(T0 + i, f"a{i % 7}.example", port=i) for i in range(60)))
    env.clock.now += 3700
    puller.pull()
    env.append(
        "".join(block_line(T0 + 3000 + i, f"b{i % 5}.example", port=i) for i in range(40))
        + block_line(T0 + 3000, "b0.example", port=999)  # dnsmasq's second copy
    )
    env.clock.now += 60
    puller.pull()
    return conn


def test_a_complete_database_is_left_alone(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn = _pulled(env)
    assert len(list(env.cfg.log_dir.glob("blocks-*.log"))) == 2
    before = _dump(conn)
    res = _run(env, conn)
    assert (res.files, res.added, res.oldest) == (2, 0, None)
    assert _dump(conn) == before


def test_missing_blocks_come_back_exactly_once(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn = _pulled(env)
    before = _dump(conn)
    for table in ("hits", "hits_daily", "domains"):  # everything of the first file …
        conn.execute(f"DELETE FROM {table} WHERE domain LIKE 'a%'")  # noqa: S608
    conn.execute("DELETE FROM raw_blocks")
    # … and part of the second
    conn.execute("UPDATE hits SET n = n - 1 WHERE domain = 'b1.example' AND n > 1")
    conn.execute("UPDATE hits_daily SET n = (SELECT SUM(h.n) FROM hits h"
                 " WHERE h.domain = hits_daily.domain)")  # fmt: skip
    damaged = _dump(conn)

    dry = _run(env, conn, dry_run=True)
    assert dry.added > 60 - 1 and _dump(conn) == damaged
    assert _run(env, conn).added == dry.added
    after = _dump(conn)
    assert {k: after[k] for k in ("hits", "hits_daily", "raw_blocks")} == {
        k: before[k] for k in ("hits", "hits_daily", "raw_blocks")
    }
    assert [d[0] for d in after["domains"]] == [d[0] for d in before["domains"]]
    assert _run(env, conn).added == 0  # again: nothing more
    assert _dump(conn) == after


def test_lost_database_with_the_log_still_on_the_firewalla(make_env) -> None:  # type: ignore[no-untyped-def]
    """The new daemon mirrors the same file a second time: it must not count twice."""
    env = make_env(REMOTE_ROTATE_HOURS="1")
    conn = _pulled(env)
    wanted = {t: _dump(conn)[t] for t in ("hits", "hits_daily", "raw_blocks")}
    conn.close()
    for f in env.cfg.db_path.parent.glob("blocktop.db*"):
        f.unlink()
    conn = env.conn()
    with pytest.raises(reimport.ReimportError, match="no pull"):
        _run(env, conn)
    env.clock.now += 60
    env.puller(conn).pull()
    res = _run(env, conn)
    assert len(res.duplicates) == 1
    assert {t: _dump(conn)[t] for t in wanted} == wanted


def test_uncommitted_mirror_tail_is_not_counted(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.append(block_line(T0, "a.example"))
    env.puller(conn).pull()
    mirror = next(env.cfg.log_dir.glob("blocks-*.log"))
    tail = block_line(T0 + 5, "tail.example")
    with mirror.open("a") as fh:  # killed between the append and the commit
        fh.write(tail)
    assert _run(env, conn).added == 0
    env.append(tail)
    env.puller(conn).pull()
    assert store.top(conn, 0, 5) == [("a.example", 1), ("tail.example", 1)]


def test_known_devices_are_kept(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    env.acl_append(acl_line(T0, "a.example") + acl_line(T0 + 9, "a.example"))
    env.append(block_line(T0, "a.example") + block_line(T0 + 9, "a.example"))
    env.puller(conn).pull()
    device = store.top_clients(conn, 0, 5)
    assert device == [("02:00:00:00:00:01", 2)]
    assert _run(env, conn).added == 0
    conn.execute("UPDATE hits SET n = 1")
    assert _run(env, conn).added == 1
    assert store.top_clients(conn, 0, 5) == [("02:00:00:00:00:01", 1), (store.CLIENT_UNKNOWN, 1)]


def test_waits_for_a_running_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    env.puller(conn).pull()
    with (
        pull_lock(env.cfg.lock_path),
        pytest.raises(reimport.ReimportError, match="still running"),
    ):
        _run(env, conn)


def test_a_mistyped_option_does_not_write(capsys) -> None:  # type: ignore[no-untyped-def]
    assert cli.main(["reimport", "--dryrun"]) == 2
    assert "usage" in capsys.readouterr().err
