"""Incremental pull, exactly-once ingest, rotation lifecycle and crash recovery.

The Remote runs the exact production command strings through ``bash -c`` against
a fake Firewalla directory; ``unbound-control`` is a stub that recreates the log.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from blocktop import store
from blocktop.pull import reconcile_mirrors
from blocktop.remote import Remote, RemoteError, local_prefix
from tests.conftest import SAMPLE, T0, block_line


def total(conn) -> int:  # type: ignore[no-untyped-def]
    return store.total(conn, 0)


def test_incremental_and_idempotent(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)
    s1 = p.pull()
    assert s1.blocks == 9 and s1.duplicates == 9
    assert total(conn) == 9
    # Same file, nothing new: counts unchanged.
    assert p.pull().bytes == 0
    assert total(conn) == 9
    env.append(block_line(T0 + 30, "new.example"))
    assert p.pull().blocks == 1
    assert total(conn) == 10
    # Mirror is a byte-exact copy of the remote file.
    fs = store.file_states(conn)[0]
    assert Path(fs.mirror_path).read_bytes() == env.active.read_bytes()


def test_partial_line_waits(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    line = block_line(T0, "partial.example")
    env.append(line[:20])
    conn = env.conn()
    p = env.puller(conn)
    assert p.pull().lines == 0
    env.append(line[20:])
    assert p.pull().blocks == 1


def test_small_chunks_cross_line_boundaries(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(PULL_CHUNK_MB="1")
    lines = "".join(block_line(T0 + i % 50, f"d{i}.example") for i in range(30000))
    assert len(lines) > 1024 * 1024  # forces several chunks
    env.append(lines)
    conn = env.conn()
    stats = env.puller(conn).pull()
    assert stats.blocks == 30000 and stats.parse_errors == 0


def test_rotation_verifies_then_deletes(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)
    p.pull()  # first run: records last_rotate=now
    env.clock.now += 3601
    env.append(block_line(T0 + 3600, "late.example"))
    stats = p.pull()
    assert stats.rotated == 1
    names = sorted(f.name for f in env.fw_dir.iterdir())
    assert names == ["blocks.log"]  # rotated copy verified + deleted, fresh active exists
    assert env.active.stat().st_size == 0
    assert total(conn) == 10
    assert store.meta_get(conn, "rotation_status") == "ok"
    # Post-rotation writes land in the new file and are picked up.
    env.append(block_line(T0 + 3700, "after.example"))
    assert p.pull().blocks == 1
    assert total(conn) == 11


def test_reopen_failure_restores_active(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_ROTATE_HOURS="1")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    env.reopen_fails()
    env.clock.now += 3601
    stats = p.pull()
    assert stats.rotated == 0
    assert [f.name for f in env.fw_dir.iterdir()] == ["blocks.log"]
    assert env.active.stat().st_size > 0
    assert str(store.meta_get(conn, "rotation_status")).startswith("disabled")
    assert total(conn) == 9


def test_leftover_rotated_file_swept_on_startup(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    leftover = env.fw_dir / "blocks.log.1797350000"
    leftover.write_text(block_line(T0 - 10, "left.example"))
    conn = env.conn()
    stats = env.puller(conn).pull()
    assert stats.blocks == 1
    assert not leftover.exists()


# Longer than the file it mirrors: a real mismatch (a short or missing mirror is repaired).
LONGER = b"tampered, and longer than the Firewalla file it claims to mirror\n" * 4


def test_checksum_mismatch_keeps_remote(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_DELETE="false")
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "x.example"))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    fs = next(s for s in store.file_states(conn) if s.name == rotated.name)
    Path(fs.mirror_path).write_bytes(LONGER)
    p.cfg = dataclasses.replace(p.cfg, remote_delete=True)
    p.pull()
    assert rotated.exists()
    assert "verify failed" in str(store.meta_get(conn, "rotation_status"))


def test_mismatch_warning_reports_sizes(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_DELETE="false")
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "x.example"))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    fs = next(s for s in store.file_states(conn) if s.name == rotated.name)
    Path(fs.mirror_path).write_bytes(LONGER)
    p.cfg = dataclasses.replace(p.cfg, remote_delete=True)
    stats = p.pull()
    assert any("checksum mismatch (mirror 260 bytes, expected" in w for w in stats.warnings)


def test_verify_failed_status_clears_once_file_verifies(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(REMOTE_DELETE="false")
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "x.example"))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    fs = next(s for s in store.file_states(conn) if s.name == rotated.name)
    mirror = Path(fs.mirror_path)
    good = mirror.read_bytes()
    mirror.write_bytes(LONGER)
    p.cfg = dataclasses.replace(p.cfg, remote_delete=True)
    p.pull()
    assert "verify failed" in str(store.meta_get(conn, "rotation_status"))
    mirror.write_bytes(good)
    p.pull()
    assert not rotated.exists()
    assert store.meta_get(conn, "rotation_status") == "ok"


def test_append_after_drain_is_not_a_mismatch(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Unbound can write to a rotated file after its size was listed: keep it, read it next pull."""
    env = make_env()
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "first.example"))
    conn = env.conn()
    p = env.puller(conn)
    real_drain = type(p)._drain

    def drain_then_append(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        real_drain(self, *args, **kwargs)
        if rotated.exists() and "late.example" not in rotated.read_text():
            with rotated.open("a", encoding="utf-8") as fh:
                fh.write(block_line(T0 + 5, "late.example"))

    monkeypatch.setattr(type(p), "_drain", drain_then_append)
    stats = p.pull()
    assert rotated.exists()
    assert not any("checksum mismatch" in w for w in stats.warnings)
    assert any("kept on Firewalla, re-read next pull" in w for w in stats.warnings)
    assert not str(store.meta_get(conn, "rotation_status")).startswith("verify failed")
    monkeypatch.undo()
    stats = p.pull()
    assert not rotated.exists()
    assert total(conn) == 2


def test_truncation_restarts_from_zero(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(block_line(T0, "a.example") + block_line(T0 + 5, "b.example"))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    env.active.write_text(block_line(T0 + 10, "c.example"))  # same inode, shorter
    stats = p.pull()
    assert stats.blocks == 1
    assert any("truncated" in w for w in stats.warnings)
    assert total(conn) == 3


def test_crash_between_mirror_append_and_commit(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("kill -9")

    monkeypatch.setattr(store, "commit_chunk", boom)
    with pytest.raises(RuntimeError):
        p.pull()
    monkeypatch.undo()
    # Restart: mirror was appended but never committed.
    assert total(conn) == 0
    reconcile_mirrors(conn)
    p2 = env.puller(conn)
    assert p2.pull().blocks == 9
    assert total(conn) == 9
    fs = store.file_states(conn)[0]
    assert Path(fs.mirror_path).read_bytes() == env.active.read_bytes()


def test_backfill_disabled_skips_existing(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(BACKFILL_ON_FIRST_RUN="false")
    env.append(SAMPLE.read_text())
    conn = env.conn()
    p = env.puller(conn)
    assert p.pull().blocks == 0
    env.append(block_line(T0 + 40, "fresh.example"))
    assert p.pull().blocks == 1


def test_backfill_respects_retention(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="1")
    env.append(block_line(T0 - 3 * 86400, "ancient.example") + block_line(T0, "now.example"))
    conn = env.conn()
    stats = env.puller(conn).pull()
    assert stats.blocks == 1


def test_remote_refuses_foreign_names(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    remote = Remote(env.cfg, local_prefix())
    victim = env.fw_dir / "other.conf"
    victim.write_text("x")
    for bad in (
        "other.conf",
        "blocks.log",
        "blocks.log.1",
        "blocks.log.12345678901",
        "../blocks.log.1797350000",
        "blocks.log.1797350000;rm",
    ):
        with pytest.raises(RemoteError):
            remote.delete_rotated(bad)
    assert victim.exists()


def test_inode_reuse_detected(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append("".join(block_line(T0 + i, f"h{i}.example") for i in range(10)))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    size = env.active.stat().st_size
    with env.active.open("r+b") as fh:  # same inode, same size, different head
        fh.write(b"[1797353799]")
        fh.seek(0, os.SEEK_END)
        fh.write(block_line(T0 + 50, "grow.example").encode())
    assert env.active.stat().st_size > size
    stats = p.pull()
    assert any("inode reused" in w for w in stats.warnings)


def test_same_size_wrong_bytes_mirror_is_repaired_then_deleted(make_env) -> None:  # type: ignore[no-untyped-def]
    """Equal length, different content: re-fetch the Firewalla copy, verify, then delete it."""
    env = make_env(REMOTE_DELETE="false")
    rotated = env.fw_dir / "blocks.log.1797350000"
    rotated.write_text(block_line(T0, "x.example"))
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    fs = next(s for s in store.file_states(conn) if s.name == rotated.name)
    mirror = Path(fs.mirror_path)
    good = mirror.read_bytes()
    bad = bytearray(good)
    bad[5] ^= 0x01
    mirror.write_bytes(bytes(bad))
    p.cfg = dataclasses.replace(p.cfg, remote_delete=True)
    stats = p.pull()
    assert mirror.read_bytes() == good
    assert not rotated.exists()
    assert any("mirror repaired" in w for w in stats.warnings)
    assert not any("checksum mismatch" in w for w in stats.warnings)
    assert not str(store.meta_get(conn, "rotation_status")).startswith("verify failed")
    assert not mirror.with_name(mirror.name + ".heal").exists()
