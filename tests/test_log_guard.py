"""firewalla/blocktop-log-guard.sh: bounds the log while blocktop is away, loses nothing else."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from blocktop import store
from tests.conftest import block_line

SCRIPT = Path(__file__).parent.parent / "firewalla" / "blocktop-log-guard.sh"
MB = 1 << 20


def _guard(env, **extra: str) -> subprocess.CompletedProcess[str]:  # type: ignore[no-untyped-def]
    return subprocess.run(
        [str(SCRIPT)],
        env={
            **os.environ,
            "LOG_GUARD_DIR": str(env.fw_dir),
            "LOG_GUARD_UNBOUND_DIR": str(env.unbound_dir),
            "LOG_GUARD_MAX_MB": "4",
            **extra,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def _log(size: int, ts: int) -> bytes:
    line = block_line(ts, "a.example").encode()
    return line * (size // len(line) + 1)


def _parts(env) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(p.name for p in env.fw_dir.iterdir() if p.name.startswith("blocks.log."))


@pytest.mark.parametrize(
    ("size", "age_h", "moved"),
    [
        (MB // 2, 400, False),  # small: left alone however old
        (3 * MB // 2, 1, False),  # over a quarter but recent: blocktop is running
        (3 * MB // 2, 72, True),  # … not fetched for days
        (5 * MB // 2, 1, True),  # over half
    ],
)
def test_rotates_only_when_blocktop_is_away(make_env, size, age_h, moved) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.write_bytes(_log(size, int(time.time()) - age_h * 3600))
    assert _guard(env).returncode == 0
    assert bool(_parts(env)) is moved
    assert env.active.exists()
    assert (env.active.stat().st_size == 0) is moved


def test_deletes_the_oldest_parts_over_the_limit(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    for stamp in ("1797000003", "1797000001", "1797000002"):
        (env.fw_dir / f"blocks.log.{stamp}").write_bytes(b"x" * (2 * MB))
    other = env.fw_dir / "blocks.log.backup"
    other.write_bytes(b"x" * (8 * MB))
    assert _guard(env).returncode == 0
    assert _parts(env) == ["blocks.log.1797000002", "blocks.log.1797000003", "blocks.log.backup"]
    assert " blocks.log.1797000001 2097152" in (env.fw_dir / "dropped.log").read_text()


def test_failed_reopen_puts_the_log_back(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.write_bytes(_log(3 * MB, int(time.time())))
    env.reopen_fails()
    assert _guard(env).returncode == 1
    assert _parts(env) == [] and env.active.stat().st_size >= 3 * MB


def test_interrupted_rotation_is_reopened(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.rename(env.fw_dir / "blocks.log.1797000001")
    assert _guard(env).returncode == 0
    assert env.active.exists()


@pytest.mark.parametrize("bad", ["0", "abc", "-1", "4M"])
def test_bad_limit_changes_nothing(make_env, bad) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.active.write_bytes(_log(5 * MB, 1))
    assert _guard(env, LOG_GUARD_MAX_MB=bad).returncode == 2
    assert _parts(env) == []


def test_blocktop_imports_the_parts_when_it_is_back(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    now = int(time.time())
    env.clock.now = now
    conn = env.conn()
    env.append(block_line(now - 100, "before.example"))
    env.puller(conn).pull()
    env.append("# padding\n" * (3 * MB // 10) + block_line(now - 50, "away.example"))
    assert _guard(env).returncode == 0
    assert len(_parts(env)) == 1
    env.append(block_line(now, "after.example"))
    env.puller(conn).pull()
    assert {d for d, _ in store.top(conn, 0, 9)} == {
        "before.example",
        "away.example",
        "after.example",
    }
    assert store.total(conn, 0) == 3
    assert _parts(env) == []
