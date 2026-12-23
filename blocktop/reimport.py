"""``blocktop reimport``: add blocks that the raw log mirrors hold but the database lacks.

The mirrors in ``LOG_DIR`` are byte-exact copies of the Firewalla's block log. After a lost or
restored database, or blocks an older version skipped, they still have every line. The mirrors
are parsed again and compared with the database per minute, name, zone and type; only the
difference is added. Nothing is ever lowered or removed, so what the database alone knows (the
device behind a block) stays, and running it twice adds nothing.

Limits: the device of a re-imported block is unknown (the client log is long gone), the live
view is not refilled, and ``DEDUP_SECONDS`` should be what it was when the blocks were stored.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from blocktop import store
from blocktop.config import Config
from blocktop.parse import Deduper, parse_chunk
from blocktop.pull import MAX_CLOCK_SKEW_SECONDS, PullBusyError, pull_lock

log = logging.getLogger(__name__)

CHUNK = 4 * 1024 * 1024
LOCK_WAIT = 300  # seconds to wait for a running pull
_MIRROR = re.compile(r"blocks-(?P<seen>\d{10})-(?P<inode>\d+)\.log")
_TABLES = ("re_hits", "re_raw", "re_add")

_TEMP = (
    "CREATE TEMP TABLE re_hits(bucket INTEGER, domain TEXT, zone TEXT, qtype TEXT, action TEXT,"
    " client TEXT, n INTEGER, PRIMARY KEY(bucket, domain, zone, qtype, action, client))"
    " WITHOUT ROWID",
    "CREATE TEMP TABLE re_raw(bucket INTEGER PRIMARY KEY, n INTEGER)",
)
# What the mirrors have beyond the database. The database side is summed over clients: there a
# block may carry its device, which the raw line does not. ``client`` is the row of MAX(n).
_MISSING = """
CREATE TEMP TABLE re_add AS
SELECT bucket, domain, zone, qtype, action, client, total - have AS n FROM (
    SELECT r.bucket, r.domain, r.zone, r.qtype, r.action, r.client, MAX(r.n), SUM(r.n) AS total,
        COALESCE((SELECT SUM(h.n) FROM hits h WHERE h.bucket = r.bucket AND h.domain = r.domain
            AND h.zone = r.zone AND h.qtype = r.qtype AND h.action = r.action
            AND h.source = ?), 0) AS have
    FROM re_hits r GROUP BY r.bucket, r.domain, r.zone, r.qtype, r.action
) WHERE total > have
"""


class ReimportError(Exception):
    """The re-import cannot run; the message is for the user."""


@dataclass(slots=True)
class Result:
    """What a re-import read and added."""

    files: int = 0
    duplicates: list[str] = field(default_factory=list)  # mirrors holding another one's bytes
    lines: int = 0
    errors: int = 0
    outside: int = 0  # older than DAYS_KEEP_DATA, or in the future
    added: int = 0
    domains: int = 0
    oldest: int | None = None
    newest: int | None = None


@dataclass(frozen=True, slots=True)
class Source:
    """One mirror to read."""

    path: Path
    seen: int
    inode: int
    size: int  # bytes to use
    tracked: bool


def _same_prefix(a: Path, b: Path, length: int) -> bool:
    with a.open("rb") as fa, b.open("rb") as fb:
        while length > 0:
            step = min(length, 1 << 20)
            ca, cb = fa.read(step), fb.read(step)
            if ca != cb or len(ca) < step:
                return False
            length -= step
    return True


def sources(conn: sqlite3.Connection, log_dir: Path) -> tuple[list[Source], list[str]]:
    """``(mirrors to read, oldest first; names left out as copies)``.

    A mirror of a file still on the Firewalla counts only up to its committed length: what lies
    beyond is an interrupted write that the next pull repeats. Once that file is gone nothing
    repeats it, so then all of it counts (the database is older than the mirror).

    After a lost database the same Firewalla file is mirrored a second time, so of two mirrors
    where one is the start of the other only one is read: the tracked one, else the longer.
    """
    tracked = {
        Path(fs.mirror_path).name: None if fs.closed else fs.mirror_size
        for fs in store.file_states(conn, include_closed=True)
    }
    found: list[Source] = []
    for path in log_dir.glob("blocks-*.log"):
        m = _MIRROR.fullmatch(path.name)
        if m is None:
            continue
        size = path.stat().st_size
        committed = tracked.get(path.name)
        if committed is not None:
            size = min(size, committed)
        if size:
            found.append(Source(path, int(m["seen"]), int(m["inode"]), size, path.name in tracked))
    keep: list[Source] = []
    copies: list[str] = []
    for src in sorted(found, key=lambda s: (not s.tracked, -s.size, s.seen)):
        if not src.tracked and any(
            k.inode == src.inode and _same_prefix(k.path, src.path, min(k.size, src.size))
            for k in keep
        ):
            copies.append(src.path.name)
        else:
            keep.append(src)
    return sorted(keep, key=lambda s: (s.seen, s.inode)), sorted(copies)


def _chunks(src: Source) -> Iterator[bytes]:
    """The mirror's bytes, cut at line ends."""
    left, rest = src.size, b""
    with src.path.open("rb") as fh:
        while left > 0 and (data := fh.read(min(CHUNK, left))):
            left -= len(data)
            data = rest + data
            cut = data.rfind(b"\n") + 1
            rest = data[cut:]
            if cut:
                yield data[:cut]
    if rest:
        yield rest


def _load(conn: sqlite3.Connection, cfg: Config, srcs: list[Source], now: int, res: Result) -> None:
    """Parse the mirrors into the temp tables (on disk beside the database, not in memory)."""
    for sql in _TEMP:
        conn.execute(sql)
    since = int(store.meta_get(conn, "acl_since", "0") or 0) if cfg.clients_enabled else 0
    deduper = Deduper(cfg.dedup_seconds)
    for src in srcs:
        log.info("reading %s (%.1f MB)", src.path.name, src.size / 1e6)
        for chunk in _chunks(src):
            parsed = parse_chunk(
                chunk,
                cfg.block_actions,
                deduper,
                now - cfg.days_keep_data * 86400,
                max_ts=now + MAX_CLOCK_SKEW_SECONDS,
            )
            res.lines += parsed.lines
            res.errors += parsed.errors
            res.outside += parsed.too_old + parsed.future
            agg: Counter[tuple[int, str, str, str, str, str]] = Counter()
            for ev in parsed.events:
                client = ev.client
                if client in store.LOOPBACK_CLIENTS and since and ev.ts >= since:
                    client = store.CLIENT_UNKNOWN
                agg[(ev.bucket, ev.domain, ev.zone, ev.qtype, ev.action, client)] += 1
            conn.execute("BEGIN")  # temp tables only: the daemon is not locked out
            conn.executemany(
                "INSERT INTO re_hits VALUES(?,?,?,?,?,?,?)"
                " ON CONFLICT DO UPDATE SET n = n + excluded.n",
                [(*k, n) for k, n in agg.items()],
            )
            conn.executemany(
                "INSERT INTO re_raw VALUES(?,?) ON CONFLICT DO UPDATE SET n = n + excluded.n",
                list(parsed.raw_buckets.items()),
            )
            conn.execute("COMMIT")
        res.files += 1


def _store(conn: sqlite3.Connection, cfg: Config) -> None:
    """Add the difference in one transaction: all of it or nothing."""
    with store.transaction(conn):
        conn.execute(
            "INSERT INTO hits(bucket, domain, zone, qtype, client, list, action, source, n)"
            " SELECT bucket, domain, zone, qtype, client, '', action, ?, n FROM re_add WHERE true"
            " ON CONFLICT DO UPDATE SET n = n + excluded.n",
            (cfg.source,),
        )
        conn.execute(
            "INSERT INTO hits_daily(day, domain, n)"
            " SELECT bucket - bucket % 86400, domain, SUM(n) FROM re_add WHERE true GROUP BY 1, 2"
            " ON CONFLICT DO UPDATE SET n = n + excluded.n"
        )
        conn.execute(
            "INSERT INTO domains(domain, first_seen, last_seen, zone)"
            " SELECT a.domain, MIN(a.bucket), MAX(a.bucket), (SELECT z.zone FROM re_add z"
            " WHERE z.domain = a.domain ORDER BY z.bucket DESC LIMIT 1)"
            " FROM re_add a WHERE true GROUP BY a.domain"
            " ON CONFLICT DO UPDATE SET first_seen = MIN(first_seen, excluded.first_seen),"
            " zone = CASE WHEN excluded.last_seen > last_seen THEN excluded.zone ELSE zone END,"
            " last_seen = MAX(last_seen, excluded.last_seen)"
        )
        conn.execute(
            "INSERT INTO raw_blocks(bucket, n) SELECT bucket, n FROM re_raw WHERE true"
            " ON CONFLICT DO UPDATE SET n = MAX(n, excluded.n)"
        )


def run(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    clock: Callable[[], float] = time.time,
    lock_wait: float = LOCK_WAIT,
) -> Result:
    """Re-import under the pull lock (a pull meanwhile would move the mirrors' ends).

    Refuses until the database has seen one pull: only then is the log that is still on the
    Firewalla tracked, and an older mirror of it is recognised as a copy instead of being
    counted now and pulled again later.
    """
    if store.meta_get(conn, "initialized") is None:
        raise ReimportError("no pull has finished yet: start the daemon and wait for one first")
    deadline = time.monotonic() + lock_wait
    while True:
        try:
            with pull_lock(cfg.lock_path):
                return _run(cfg, conn, dry_run, int(clock()))
        except PullBusyError:
            if time.monotonic() >= deadline:
                raise ReimportError("a pull is still running: try again later") from None
            time.sleep(1)


def _run(cfg: Config, conn: sqlite3.Connection, dry_run: bool, now: int) -> Result:
    res = Result()
    srcs, res.duplicates = sources(conn, cfg.log_dir)
    try:
        _load(conn, cfg, srcs, now, res)
        conn.execute(_MISSING, (cfg.source,))
        conn.execute("CREATE INDEX temp.re_add_domain ON re_add(domain, bucket)")
        res.added, res.domains, res.oldest, res.newest = conn.execute(
            "SELECT COALESCE(SUM(n), 0), COUNT(DISTINCT domain), MIN(bucket), MAX(bucket)"
            " FROM re_add"
        ).fetchone()
        if not dry_run:
            _store(conn, cfg)
            # A scheduled pull that found the lock taken is not retried on its own.
            store.request_pull(conn, "manual", now)
    finally:
        for table in _TABLES:
            conn.execute(f"DROP TABLE IF EXISTS temp.{table}")
    return res
