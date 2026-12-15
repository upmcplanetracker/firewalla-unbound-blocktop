"""Retention: prune DB rows and local raw mirror files older than DAYS_KEEP_DATA."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from blocktop import store
from blocktop.remote import is_safe_mirror

log = logging.getLogger(__name__)


def prune_mirrors(conn: sqlite3.Connection, log_dir: Path, cutoff: int) -> int:
    """Delete mirror files last modified before ``cutoff`` that no open file uses."""
    in_use = {Path(fs.mirror_path) for fs in store.file_states(conn)}
    removed = 0
    for path in log_dir.glob("blocks-*.log"):
        if path in in_use or not is_safe_mirror(path, log_dir):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            continue
    return removed


def run(conn: sqlite3.Connection, log_dir: Path, days_keep: int, now: int) -> dict[str, int]:
    """Apply retention; returns deleted counts per table plus ``mirrors``."""
    cutoff = now - days_keep * 86400
    deleted = store.prune(conn, cutoff, now)
    deleted["mirrors"] = prune_mirrors(conn, log_dir, cutoff)
    log.info("retention: %s", deleted)
    return deleted
