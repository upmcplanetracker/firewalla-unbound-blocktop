"""Clients from Firewalla's dnsmasq ACL log (``ACL_LOG``, default ``/alog/dnsmasq-acl.log``).

Unbound only ever sees dnsmasq (``127.0.0.1``). Firewalla's patched dnsmasq logs every query
it forwards, with the real client (verified on a Gold Plus, 2026-12-16)::

    Dec 16 14:10:44 localhost dnsmasq[2897729]: [ACL][Allowed]ts=1797448244
        mac=88:ae:dd:70:73:e0 sh=192.168.1.220 sh6= dn=0-0-2day.vercel.app pid=0

``ts`` is the same epoch second as the Unbound block line for that query, so a block is
joined to its client by (domain, ts ± 1). rsyslog may fold repeats into
``message repeated N times: [ … ]``; one row is enough for the join. ``[ACL][Blocked]`` lines
are Firewalla's own rules (never reach Unbound) and are ignored.

The file belongs to Firewalla: blocktop only stats and reads it. Firewalla rotates it by
size (about 270 KB: every 15 to 30 minutes normally, much faster in a burst of queries; ``.1``
plain, older ones gzip), so it is polled every ``CLIENT_PULL_MINUTES`` and right before every
Unbound pull. The read position is (inode, offset) in ``meta``; if the tracked file is no
longer the current file or ``.1``, the lines in between were rotated into ``.N.gz``. Those are
read back (``zcat``) when they reach back to the last read; only when they do not is it a
*gap*: counted, logged and shown in Health.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from blocktop import store
from blocktop.config import PLACEHOLDER_MACS, Config, normalise_mac
from blocktop.remote import Remote, RemoteError, RemoteFile
from blocktop.store import AclRow

log = logging.getLogger(__name__)

_ACL = re.compile(
    r"\[ACL\]\[(?P<verdict>[A-Za-z]+)\]ts=(?P<ts>\d{9,11}) mac=(?P<mac>\S*) "
    r"sh=(?P<sh>\S*) sh6=(?P<sh6>\S*) dn=(?P<dn>[^\s\]]+)(?: pid=\S*?)?\]?$"
)
_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_T = TypeVar("_T")
ARCHIVE_MARGIN = 120  # seconds before the last read still taken from an archive
MAX_ARCHIVES = 12  # gzipped rotations read to close one gap
HEAD_BYTES = 256  # start of the tracked file, hashed to notice it was emptied in place


@dataclass(slots=True)
class AclStats:
    """Counters for one ACL poll."""

    bytes: int = 0
    rows: int = 0
    ignored: int = 0
    errors: int = 0
    gap: bool = False
    recovered: int = 0  # rows read back from the gzipped rotations after a gap
    first_ts: int | None = None  # oldest row read (sets ``acl_since`` on the first poll)


def parse_line(line: str) -> AclRow | Literal[False] | None:
    """``AclRow`` for an allowed query, ``None`` for a line to ignore, ``False`` for garbage."""
    m = _ACL.search(line.rstrip())
    if m is None:
        return False if "[ACL]" in line else None
    if m["verdict"] != "Allowed":
        return None
    mac = normalise_mac(m["mac"])
    if mac in PLACEHOLDER_MACS:
        mac = ""  # dnsmasq doesn't know it: resolved from the IP (see NoMacResolver)
    domain = m["dn"].lower()
    domain = domain[:-1] if domain.endswith(".") and len(domain) > 1 else domain
    if mac is None or len(domain) > 253 or not _NAME.fullmatch(domain):
        return False
    try:
        ip4 = str(ipaddress.IPv4Address(m["sh"])) if m["sh"] else ""
        ip6 = str(ipaddress.IPv6Address(m["sh6"])) if m["sh6"] else ""
    except ValueError:
        return False
    if not mac and not (ip4 or ip6):
        return False  # no MAC and no address: nothing to join on
    return AclRow(int(m["ts"]), domain, mac, ip4, ip6)


class NoMacResolver:
    """Gives ACL rows logged without a MAC (``ff:ff:ff:ff:ff:ff``) a client.

    Firewalla's dnsmasq logs that placeholder for its own lookups and for addresses it has
    not tied to a device yet (typically a phone's temporary IPv6 address). In order:

    1. an address of the Firewalla itself → :data:`store.CLIENT_FIREWALLA`;
    2. the device Firewalla's Redis has for that address (``CLIENT_NAMES_FIREWALLA=on``);
    3. the address itself.

    One instance per poll: the Firewalla's addresses and Redis answers are cached.
    Connectivity failures propagate; any other lookup failure falls back to the address.
    """

    def __init__(self, remote: Remote, cfg: Config) -> None:
        self.remote = remote
        self.cfg = cfg
        self._own: set[str] | None = None
        self._macs: dict[str, str | None] = {}

    def _call(self, fn: Callable[[], _T], default: _T) -> _T:
        try:
            return fn()
        except RemoteError as exc:
            if exc.kind in {"hostkey", "auth", "network", "timeout", "exec"}:
                raise
            log.debug("client lookup unavailable: %s", exc)
            return default

    def resolve(self, rows: list[AclRow]) -> list[AclRow]:
        """``rows`` with every empty ``mac`` replaced by a client value."""
        pending = [r for r in rows if not r.mac]
        if not pending:
            return rows
        if self._own is None:
            empty: set[str] = set()
            self._own = self._call(self.remote.own_addresses, empty)
        own = self._own
        if self.cfg.client_names_firewalla:
            ask = sorted(
                {ip for r in pending for ip in (r.ip6, r.ip4) if ip and ip not in own}
                - self._macs.keys()
            )
            if ask:
                none: dict[str, str] = {}
                answer = self._call(lambda: self.remote.firewalla_ip_macs(ask), none)
                self._macs.update({ip: answer.get(ip) for ip in ask})
        out = []
        for r in rows:
            if r.mac:
                out.append(r)
                continue
            ips = [ip for ip in (r.ip6, r.ip4) if ip]
            if any(ip in own for ip in ips):
                client = store.CLIENT_FIREWALLA
            else:
                client = next((m for ip in ips if (m := self._macs.get(ip))), ips[0])
            out.append(r._replace(mac=client))
        return out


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


def _decode_head(value: str | None) -> tuple[int, str]:
    length, _, digest = (value or "").partition(":")
    return (int(length) if length.isdigit() else 0), digest


def _plan_truncated(
    remote: Remote, cur: RemoteFile, old: RemoteFile | None, offset: int, head: str | None
) -> tuple[list[tuple[RemoteFile, int, bool]], bool] | None:
    """The plan when the tracked file is still ``cur``'s inode but was emptied in place
    (Firewalla rotates the ACL log with logrotate ``copytruncate``), else ``None``.

    The old content, up to the rotation, is then the copy in ``.1``: finish it from
    ``offset`` before reading ``cur`` from the start. Without this the lines between the
    last read and the rotation were never read (their blocks showed as unknown client),
    and once ``cur`` had regrown past ``offset`` its first lines were skipped unnoticed.
    """
    head_len, digest = _decode_head(head)
    if not head_len:
        return None
    cur_head, old_head = remote.acl_heads(head_len)
    if cur_head == digest and cur.size >= offset:
        return None  # same content, just grown
    if old is not None and old_head == digest and old.size >= offset:
        return [(old, offset, True), (cur, 0, False)], False
    # The file we were reading is in ``.2.gz`` or older, so ``.1`` is all new to us.
    return ([(old, 0, True)] if old else []) + [(cur, 0, False)], True


def _dot1_is_new(conn: sqlite3.Connection, remote: Remote, old: RemoteFile | None) -> bool:
    """Is ``.1`` another file than the one read to its end last (``acl_done``)?"""
    head_len, digest = _decode_head(store.meta_get(conn, "acl_done"))
    return bool(head_len) and old is not None and remote.acl_heads(head_len)[1] != digest


def poll(conn: sqlite3.Connection, remote: Remote, cfg: Config, now: int) -> AclStats:
    """Read new ACL lines into ``acl_events`` / ``clients``. Raises :class:`RemoteError`."""
    stats = AclStats()
    cur, old = remote.acl_files()
    if cur is None:
        raise RemoteError("acl", f"{cfg.acl_log} not found")
    inode = int(store.meta_get(conn, "acl_inode", "0") or 0)
    offset = int(store.meta_get(conn, "acl_offset", "0") or 0)
    truncated = (
        _plan_truncated(remote, cur, old, offset, store.meta_get(conn, "acl_head"))
        if inode and inode == cur.inode
        else None
    )
    plan, stats.gap = truncated or _plan(cur, old, inode, offset)
    if stats.gap is False and inode == cur.inode and not offset and _dot1_is_new(conn, remote, old):
        # Nothing was read of the current file yet, so there is no hash to notice that it was
        # rotated since: its lines are in ``.1`` and were skipped without a gap.
        plan, stats.gap = _plan(cur, old, -1, 0)
    resolver = NoMacResolver(remote, cfg)
    if stats.gap:
        since = int(store.meta_get(conn, "acl_read_ts", "0") or 0)
        if (
            inode
            and since
            and _recover(conn, remote, cfg, resolver=resolver, stats=stats, now=now, since=since)
        ):
            stats.gap = False
            log.info(
                "client log: lines were rotated past .1 between reads; recovered %d from the "
                "gzipped rotations",
                stats.recovered,
            )
        else:
            gaps = int(store.meta_get(conn, "acl_gaps", "0") or 0) + 1
            store.meta_set(conn, acl_gaps=gaps, acl_last_gap=now)
            log.warning(
                "client log: lines were rotated away before they could be read "
                "(CLIENT_PULL_MINUTES too long, or blocktop was down) and the gzipped "
                "rotations do not cover them; blocks then show client '?'"
            )
    complete = True
    for f, start, final in plan:
        pos = _read(
            conn, remote, cfg, f=f, pos=start, final=final, stats=stats, now=now, resolver=resolver
        )
        if pos is None:
            # Rotated mid-read: keep the position _read committed for its inode. The next
            # poll resumes it from .1, or (if it already moved on to .2.gz) sees a gap and
            # reads the rest back from the archive. Moving on to the current file here
            # skipped the rest of .1 with no gap recorded.
            complete = False
            break
        if final:
            # Done with the rotated file: continue from the current file. ``acl_done`` is what
            # this ``.1`` begins with (see _dot1_is_new).
            done = store.meta_get(conn, "acl_head")
            store.meta_set(conn, acl_inode=cur.inode, acl_offset=0, acl_head=None, acl_done=done)
    if complete:
        # Gap recovery reaches back to this time, so only a poll that read everything it
        # planned may move it.
        store.meta_set(conn, acl_read_ts=now)
    if store.meta_get(conn, "acl_since") is None:
        # Blocks older than this keep dnsmasq's 127.0.0.1 ("before client tracking").
        store.meta_set(conn, acl_since=stats.first_ts or now)
    return stats


def _recover(
    conn: sqlite3.Connection,
    remote: Remote,
    cfg: Config,
    *,
    resolver: NoMacResolver,
    stats: AclStats,
    now: int,
    since: int,
) -> bool:
    """Load the lines that rotated into ``.N.gz`` since the last read (``since``).

    Only rows from just before ``since`` on are stored. Returns ``True`` when the oldest
    file read still has lines from before ``since``: then nothing in between is missing.
    Any failure other than losing the connection just leaves the gap in place.
    """
    try:
        wanted = sorted(
            (n for n, mtime in remote.acl_archives() if mtime >= since - ARCHIVE_MARGIN)
        )[:MAX_ARCHIVES]
        oldest: int | None = None
        for n in reversed(wanted):  # oldest rotation first
            with tempfile.TemporaryFile(dir=cfg.run_dir) as fh:
                remote.read_acl_archive(n, fh)
                fh.seek(0)
                data = fh.read()
            rows = parse_chunk(data, AclStats())
            if rows:
                low = min(r.ts for r in rows)
                oldest = low if oldest is None else min(oldest, low)
            rows = [r for r in rows if r.ts >= since - ARCHIVE_MARGIN]
            store.acl_commit(conn, resolver.resolve(rows), now)
            stats.recovered += len(rows)
            stats.bytes += len(data)
    except RemoteError as exc:
        if exc.kind in {"hostkey", "auth", "network", "timeout", "exec"}:
            raise
        log.warning("client log: could not read the gzipped rotations: %s", exc)
        return False
    return oldest is not None and oldest <= since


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
    resolver: NoMacResolver,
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
        rows = resolver.resolve(parse_chunk(data, stats))
        head: dict[str, object] = {}
        if pos == 0:  # start of the file: remember what it begins with
            first = data[:HEAD_BYTES]
            head["acl_head"] = f"{len(first)}:{hashlib.sha256(first).hexdigest()}"
        pos += len(data)
        stats.bytes += len(data)
        store.acl_commit(conn, rows, now, acl_inode=f.inode, acl_offset=pos, **head)
        if end:
            break
    return pos
