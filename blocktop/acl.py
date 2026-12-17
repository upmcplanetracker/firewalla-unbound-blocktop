"""Clients from Firewalla's dnsmasq ACL log (``ACL_LOG``, default ``/alog/dnsmasq-acl.log``).

Unbound only ever sees dnsmasq (``127.0.0.1``). Firewalla's patched dnsmasq logs every query
it forwards, with the real client (verified on a Gold Plus, 2026-12-16)::

    Dec 16 14:10:44 localhost dnsmasq[2897729]: [ACL][Allowed]ts=1797448244
        mac=88:ae:dd:70:73:e0 sh=192.168.1.220 sh6= dn=0-0-2day.vercel.app pid=0

``ts`` is the same epoch second as the Unbound block line for that query, so a block is
joined to its client by (domain, ts ± 1). rsyslog may fold repeats into
``message repeated N times: [ … ]``; one row is enough for the join. ``[ACL][Blocked]`` lines
are Firewalla's own rules (never reach Unbound) and are ignored.

The file belongs to Firewalla: blocktop only stats and reads it. Firewalla rotates it about
every 10 minutes (``.1`` plain, older ones gzip), so it is polled every
``CLIENT_PULL_MINUTES`` and right before every Unbound pull. The read position is
(inode, offset) in ``meta``; if the tracked inode is no longer the current file or ``.1``,
the lines in between are gone (a *gap*): counted, logged and shown in Health.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from typing import Literal

from blocktop import store
from blocktop.config import Config, normalise_mac
from blocktop.remote import Remote, RemoteError, RemoteFile
from blocktop.store import AclRow

log = logging.getLogger(__name__)

_ACL = re.compile(
    r"\[ACL\]\[(?P<verdict>[A-Za-z]+)\]ts=(?P<ts>\d{9,11}) mac=(?P<mac>\S*) "
    r"sh=(?P<sh>\S*) sh6=(?P<sh6>\S*) dn=(?P<dn>[^\s\]]+)(?: pid=\S*?)?\]?$"
)
_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")


@dataclass(slots=True)
class AclStats:
    """Counters for one ACL poll."""

    bytes: int = 0
    rows: int = 0
    ignored: int = 0
    errors: int = 0
    gap: bool = False
    first_ts: int | None = None  # oldest row read (sets ``acl_since`` on the first poll)


def parse_line(line: str) -> AclRow | Literal[False] | None:
    """``AclRow`` for an allowed query, ``None`` for a line to ignore, ``False`` for garbage."""
    m = _ACL.search(line.rstrip())
    if m is None:
        return False if "[ACL]" in line else None
    if m["verdict"] != "Allowed":
        return None
    mac = normalise_mac(m["mac"])
    domain = m["dn"].lower()
    domain = domain[:-1] if domain.endswith(".") and len(domain) > 1 else domain
    if mac is None or len(domain) > 253 or not _NAME.fullmatch(domain):
        return False
    try:
        ip4 = str(ipaddress.IPv4Address(m["sh"])) if m["sh"] else ""
        ip6 = str(ipaddress.IPv6Address(m["sh6"])) if m["sh6"] else ""
    except ValueError:
        return False
    return AclRow(int(m["ts"]), domain, mac, ip4, ip6)


def parse_chunk(data: bytes, stats: AclStats) -> list[AclRow]:
    """Parse complete lines; counts go into ``stats``."""
    rows: list[AclRow] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if not raw:
            continue
        parsed = parse_line(raw)
        if parsed is False:
            stats.errors += 1
        elif parsed is None:
            stats.ignored += 1
        else:
            rows.append(parsed)
    stats.rows += len(rows)
    if rows:
        oldest = min(r.ts for r in rows)
        stats.first_ts = oldest if stats.first_ts is None else min(stats.first_ts, oldest)
    return rows


def _plan(
    cur: RemoteFile, old: RemoteFile | None, inode: int, offset: int
) -> tuple[list[tuple[RemoteFile, int, bool]], bool]:
    """``([(file, start, final), …], gap)``: what to read, oldest first."""
    if not inode:  # first poll: whatever Firewalla still has uncompressed
        return ([(old, 0, True)] if old else []) + [(cur, 0, False)], False
    if inode == cur.inode:
        if offset > cur.size:  # truncated in place: the missing part is gone
            return [(cur, 0, False)], True
        return [(cur, offset, False)], False
    if old is not None and inode == old.inode:
        return [(old, min(offset, old.size), True), (cur, 0, False)], False
    return ([(old, 0, True)] if old else []) + [(cur, 0, False)], True


def poll(conn: sqlite3.Connection, remote: Remote, cfg: Config, now: int) -> AclStats:
    """Read new ACL lines into ``acl_events`` / ``clients``. Raises :class:`RemoteError`."""
    stats = AclStats()
    cur, old = remote.acl_files()
    if cur is None:
        raise RemoteError("acl", f"{cfg.acl_log} not found")
    inode = int(store.meta_get(conn, "acl_inode", "0") or 0)
    offset = int(store.meta_get(conn, "acl_offset", "0") or 0)
    plan, stats.gap = _plan(cur, old, inode, offset)
    if stats.gap:
        gaps = int(store.meta_get(conn, "acl_gaps", "0") or 0) + 1
        store.meta_set(conn, acl_gaps=gaps, acl_last_gap=now)
        log.warning(
            "client log: lines were rotated away before they could be read "
            "(CLIENT_PULL_MINUTES too long, or blocktop was down); blocks then show client '?'"
        )
    for f, start, final in plan:
        pos = _read(conn, remote, cfg, f=f, pos=start, final=final, stats=stats, now=now)
        if final:
            # Done with the rotated file (or it moved on to .2.gz): continue from the
            # current file.
            store.meta_set(conn, acl_inode=cur.inode, acl_offset=0)
        if pos is None:
            # The current file was rotated mid-read: keep the position _read committed for
            # its inode, so the next poll resumes it from .1 instead of re-reading it all.
            break
    if store.meta_get(conn, "acl_since") is None:
        # Blocks older than this keep dnsmasq's 127.0.0.1 ("before client tracking").
        store.meta_set(conn, acl_since=stats.first_ts or now)
    return stats


def _read(
    conn: sqlite3.Connection,
    remote: Remote,
    cfg: Config,
    *,
    f: RemoteFile,
    pos: int,
    final: bool,
    stats: AclStats,
    now: int,
) -> int | None:
    """Read ``[pos, f.size)`` of ``f`` chunk by chunk; returns the new position (None: moved)."""
    suffix = ".1" if final else ""
    while pos < f.size:
        length = min(cfg.chunk_bytes, f.size - pos)
        with tempfile.TemporaryFile(dir=cfg.run_dir) as fh:
            try:
                remote.read_acl(suffix, f.inode, pos, length, fh)
            except RemoteError as exc:
                if exc.kind == "moved":
                    return None  # rotated between stat and read: next poll picks it up
                raise
            fh.seek(0)
            data = fh.read()
        if not data:
            break
        end = pos + len(data) >= f.size
        if not (final and end):
            cut = data.rfind(b"\n")
            if cut < 0:
                if len(data) < cfg.chunk_bytes:
                    break  # partial line dnsmasq is still writing
                cut = len(data) - 1  # absurd line longer than a chunk: drop it as garbage
            data = data[: cut + 1]
        rows = parse_chunk(data, stats)
        pos += len(data)
        stats.bytes += len(data)
        store.acl_commit(conn, rows, now, acl_inode=f.inode, acl_offset=pos)
        if end:
            break
    return pos
