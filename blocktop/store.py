"""SQLite storage: schema, exactly-once ingest, and read queries.

The daemon is the only writer of data tables. UI processes open the database
read-only, plus a separate short-lived writable connection used solely to
insert ``pull_requests`` rows.
"""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from blocktop.attribute import Attributor
from blocktop.parse import Event
from blocktop.sites import site_of

SCHEMA_VERSION = 1
LIVE_KEEP_SECONDS = 24 * 3600
DAY = 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hits(
    bucket  INTEGER NOT NULL,           -- minute epoch (UTC)
    domain  TEXT    NOT NULL,
    zone    TEXT    NOT NULL,           -- matching Unbound local-zone
    qtype   TEXT    NOT NULL,
    client  TEXT    NOT NULL,
    list    TEXT    NOT NULL DEFAULT '',-- '' = unattributed (v1)
    action  TEXT    NOT NULL,
    source  TEXT    NOT NULL,
    n       INTEGER NOT NULL,
    PRIMARY KEY(bucket, domain, zone, qtype, client, list, action, source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS hits_domain ON hits(domain);
-- Daily rollup (UTC days) so 7d/30d top-N stays fast at real volumes.
CREATE TABLE IF NOT EXISTS hits_daily(
    day     INTEGER NOT NULL,
    domain  TEXT    NOT NULL,
    n       INTEGER NOT NULL,
    PRIMARY KEY(day, domain)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_events(
    ts      INTEGER NOT NULL,
    domain  TEXT    NOT NULL,
    zone    TEXT    NOT NULL,
    qtype   TEXT    NOT NULL,
    client  TEXT    NOT NULL,
    list    TEXT    NOT NULL DEFAULT '',
    source  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS live_events_ts ON live_events(ts);
CREATE TABLE IF NOT EXISTS files(
    inode        INTEGER PRIMARY KEY,
    name         TEXT    NOT NULL,
    size         INTEGER NOT NULL,
    offset       INTEGER NOT NULL,
    head_sha     TEXT    NOT NULL,
    mirror_path  TEXT    NOT NULL,
    mirror_start INTEGER NOT NULL,      -- remote byte offset where the mirror begins
    mirror_size  INTEGER NOT NULL,      -- committed mirror length
    first_seen   INTEGER NOT NULL,
    last_seen    INTEGER NOT NULL,
    closed       INTEGER NOT NULL DEFAULT 0  -- 1 once deleted on the Firewalla
);
CREATE TABLE IF NOT EXISTS pulls(
    id            INTEGER PRIMARY KEY,
    kind          TEXT    NOT NULL,
    started       INTEGER NOT NULL,
    finished      INTEGER,
    ok            INTEGER,
    err           TEXT,
    bytes         INTEGER NOT NULL DEFAULT 0,
    lines         INTEGER NOT NULL DEFAULT 0,
    blocks        INTEGER NOT NULL DEFAULT 0,
    duplicates    INTEGER NOT NULL DEFAULT 0,
    parse_errors  INTEGER NOT NULL DEFAULT 0,
    rotated       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS pulls_started ON pulls(started);
CREATE TABLE IF NOT EXISTS pull_requests(
    id        INTEGER PRIMARY KEY,
    kind      TEXT    NOT NULL,         -- manual | follow
    requested INTEGER NOT NULL,
    claimed   INTEGER
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
-- v2 notifications hook: unused in v1
CREATE TABLE IF NOT EXISTS alerts_sent(key TEXT PRIMARY KEY, last_sent_utc INTEGER NOT NULL);
"""


@dataclass(slots=True)
class FileState:
    """Ingest position for one remote log file, keyed by inode."""

    inode: int
    name: str
    size: int
    offset: int
    head_sha: str
    mirror_path: str
    mirror_start: int
    mirror_size: int
    first_seen: int
    last_seen: int
    closed: bool = False


def _configure(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")


def connect_rw(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the database for writing; mode 0600, WAL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o600)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    _configure(conn)
    conn.executescript(_SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO meta(k, v) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
    )
    return conn


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open the database read-only (UI)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=5.0)
    _configure(conn)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` … ``COMMIT``; rolls back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# --------------------------------------------------------------------- meta


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Return a meta value."""
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return str(row[0]) if row else default


def meta_all(conn: sqlite3.Connection) -> dict[str, str]:
    """Return all meta key/values."""
    return {str(k): str(v) for k, v in conn.execute("SELECT k, v FROM meta")}


def meta_set(conn: sqlite3.Connection, **values: object) -> None:
    """Upsert meta values (``None`` deletes the key)."""
    for key, value in values.items():
        if value is None:
            conn.execute("DELETE FROM meta WHERE k=?", (key,))
        else:
            conn.execute(
                "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, str(value)),
            )


# ------------------------------------------------------------------- files


def file_states(conn: sqlite3.Connection, *, include_closed: bool = False) -> list[FileState]:
    """Return tracked remote files."""
    cur = conn.execute("SELECT * FROM files WHERE closed=0 OR ?", (int(include_closed),))
    cols = [d[0] for d in cur.description]
    return [FileState(**dict(zip(cols, row, strict=True))) for row in cur]


def file_upsert(conn: sqlite3.Connection, fs: FileState) -> None:
    """Insert or replace a file state row."""
    conn.execute(
        "INSERT OR REPLACE INTO files(inode, name, size, offset, head_sha, mirror_path,"
        " mirror_start, mirror_size, first_seen, last_seen, closed)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            fs.inode,
            fs.name,
            fs.size,
            fs.offset,
            fs.head_sha,
            fs.mirror_path,
            fs.mirror_start,
            fs.mirror_size,
            fs.first_seen,
            fs.last_seen,
            int(fs.closed),
        ),
    )


# ------------------------------------------------------------------ ingest


def commit_chunk(
    conn: sqlite3.Connection,
    fs: FileState,
    *,
    events: Sequence[Event],
    attributor: Attributor,
    source: str,
    now: int,
) -> None:
    """Atomically add ``events`` and persist the advanced ``fs`` position.

    Counts, live events and the file offset commit in ONE transaction, so a
    crash at any point either applies the whole chunk or none of it.
    """
    agg: Counter[tuple[int, str, str, str, str, str, str, str]] = Counter()
    daily: Counter[tuple[int, str]] = Counter()
    live: list[tuple[int, str, str, str, str, str, str]] = []
    live_floor = now - LIVE_KEEP_SECONDS
    for ev in events:
        lst = attributor.attribute(ev)
        agg[(ev.bucket, ev.domain, ev.zone, ev.qtype, ev.client, lst, ev.action, source)] += 1
        daily[(ev.ts - ev.ts % DAY, ev.domain)] += 1
        if ev.ts >= live_floor:
            live.append((ev.ts, ev.domain, ev.zone, ev.qtype, ev.client, lst, source))
    with transaction(conn):
        conn.executemany(
            "INSERT INTO hits(bucket, domain, zone, qtype, client, list, action, source, n)"
            " VALUES(?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT DO UPDATE SET n = n + excluded.n",
            [(*k, n) for k, n in agg.items()],
        )
        conn.executemany(
            "INSERT INTO hits_daily(day, domain, n) VALUES(?,?,?)"
            " ON CONFLICT DO UPDATE SET n = n + excluded.n",
            [(*k, n) for k, n in daily.items()],
        )
        conn.executemany(
            "INSERT INTO live_events(ts, domain, zone, qtype, client, list, source)"
            " VALUES(?,?,?,?,?,?,?)",
            live,
        )
        if events:
            newest = max(ev.ts for ev in events)
            prev = int(meta_get(conn, "newest_event_ts", "0") or 0)
            if newest > prev:
                meta_set(conn, newest_event_ts=newest)
        file_upsert(conn, fs)


# ----------------------------------------------------------------- pulls


def pull_start(conn: sqlite3.Connection, kind: str, now: int) -> int:
    """Record a pull attempt; return its id."""
    cur = conn.execute("INSERT INTO pulls(kind, started) VALUES(?, ?)", (kind, now))
    return int(cur.lastrowid or 0)


def pull_finish(
    conn: sqlite3.Connection,
    pull_id: int,
    now: int,
    ok: bool,
    err: str | None,
    *,
    bytes_: int,
    lines: int,
    blocks: int,
    duplicates: int,
    parse_errors: int,
    rotated: int,
) -> None:
    """Close a pull record."""
    conn.execute(
        "UPDATE pulls SET finished=?, ok=?, err=?, bytes=?, lines=?, blocks=?, duplicates=?,"
        " parse_errors=?, rotated=? WHERE id=?",
        (now, int(ok), err, bytes_, lines, blocks, duplicates, parse_errors, rotated, pull_id),
    )


def recent_pulls(conn: sqlite3.Connection, limit: int = 50) -> list[tuple[object, ...]]:
    """Newest pull records first."""
    return list(
        conn.execute(
            "SELECT started, finished, kind, ok, err, bytes, lines, blocks, duplicates,"
            " parse_errors, rotated FROM pulls ORDER BY started DESC, id DESC LIMIT ?",
            (limit,),
        )
    )


def request_pull(conn: sqlite3.Connection, kind: str, now: int) -> None:
    """Queue an on-demand pull (UI side). Coalesces with an unclaimed request."""
    pending = conn.execute("SELECT 1 FROM pull_requests WHERE claimed IS NULL LIMIT 1").fetchone()
    if pending is None:
        conn.execute("INSERT INTO pull_requests(kind, requested) VALUES(?, ?)", (kind, now))


def claim_pull_requests(conn: sqlite3.Connection, now: int) -> str | None:
    """Claim every pending request; return the strongest kind (manual > follow)."""
    with transaction(conn):
        kinds = [
            str(r[0]) for r in conn.execute("SELECT kind FROM pull_requests WHERE claimed IS NULL")
        ]
        if not kinds:
            return None
        conn.execute("UPDATE pull_requests SET claimed=? WHERE claimed IS NULL", (now,))
    return "manual" if "manual" in kinds else "follow"


# --------------------------------------------------------------- queries


def _domain_counts(conn: sqlite3.Connection, since: int, like: str) -> sqlite3.Cursor:
    """Exact per-domain counts since ``since``.

    Minute buckets cover ``[since, next UTC midnight)``; the daily rollup covers
    the rest. Long windows therefore scan ~1440x fewer rows; short windows stay
    entirely (or almost entirely) on minute buckets.
    """
    split = since + (-since) % DAY
    return conn.execute(
        "SELECT domain, SUM(n) FROM ("
        " SELECT domain, n FROM hits WHERE bucket >= ? AND bucket < ? AND domain LIKE ?"
        " UNION ALL"
        " SELECT domain, n FROM hits_daily WHERE day >= ? AND domain LIKE ?"
        ") GROUP BY domain",
        (since, split, like, split, like),
    )


def top(
    conn: sqlite3.Connection,
    since: int,
    limit: int,
    *,
    view: str = "domain",
    substring: str = "",
) -> list[tuple[str, int]]:
    """Top ``limit`` keys by blocked count since ``since`` (epoch seconds).

    ``view`` is ``domain`` or ``tld`` (last DNS label).
    """
    like = f"%{substring.lower()}%" if substring else "%"
    counts: Counter[str] = Counter()
    for domain, n in _domain_counts(conn, since, like):
        key = str(domain) if view == "domain" else str(domain).rsplit(".", 1)[-1]
        counts[key] += int(n)
    return counts.most_common(limit)


class SiteGroup(NamedTuple):
    """One registrable site with its total and per-domain breakdown (descending)."""

    site: str
    total: int
    children: list[tuple[str, int]]


def top_sites(
    conn: sqlite3.Connection, since: int, limit: int, *, substring: str = ""
) -> list[SiteGroup]:
    """Top ``limit`` registrable sites since ``since``, each with its domains."""
    like = f"%{substring.lower()}%" if substring else "%"
    sites: dict[str, dict[str, int]] = {}
    for domain, n in _domain_counts(conn, since, like):
        name = str(domain)
        sites.setdefault(site_of(name), {})[name] = int(n)
    ranked = sorted(sites.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))[:limit]
    return [
        SiteGroup(site, sum(kids.values()), sorted(kids.items(), key=lambda kv: (-kv[1], kv[0])))
        for site, kids in ranked
    ]


def total(conn: sqlite3.Connection, since: int) -> int:
    """Total counted blocks since ``since``."""
    return sum(int(n) for _, n in _domain_counts(conn, since, "%"))


def oldest_bucket(conn: sqlite3.Connection) -> int | None:
    """Earliest minute bucket held (coverage start)."""
    row = conn.execute("SELECT MIN(bucket) FROM hits").fetchone()
    return int(row[0]) if row and row[0] is not None else None


def live(
    conn: sqlite3.Connection, since: int, substring: str = "", limit: int = 2000
) -> list[tuple[int, str, str, str, str]]:
    """Individual events since ``since``, newest first: (ts, domain, zone, qtype, client)."""
    like = f"%{substring.lower()}%" if substring else "%"
    return [
        (int(ts), str(d), str(z), str(q), str(c))
        for ts, d, z, q, c in conn.execute(
            "SELECT ts, domain, zone, qtype, client FROM live_events"
            " WHERE ts >= ? AND (domain LIKE ? OR client LIKE ?)"
            " ORDER BY ts DESC, rowid DESC LIMIT ?",
            (since, like, like, limit),
        )
    ]


@dataclass(frozen=True, slots=True)
class Drill:
    """Per-domain details for the drill-down screen."""

    domain: str
    hourly: list[int]  # oldest → newest, last 24 h
    qtypes: list[tuple[str, int]]
    zones: list[tuple[str, int]]
    first_seen: int | None
    last_seen: int | None


def drilldown(conn: sqlite3.Connection, domain: str, now: int) -> Drill:
    """Hourly counts (24 h), qtype and zone breakdown for one domain."""
    start_hour = now - now % 3600 - 23 * 3600
    hourly = [0] * 24
    for hour, n in conn.execute(
        "SELECT (bucket - ?) / 3600, SUM(n) FROM hits WHERE domain=? AND bucket >= ? GROUP BY 1",
        (start_hour, domain, start_hour),
    ):
        if 0 <= int(hour) < 24:
            hourly[int(hour)] = int(n)

    def breakdown(col: str) -> list[tuple[str, int]]:
        return [
            (str(k), int(n))
            for k, n in conn.execute(
                f"SELECT {col}, SUM(n) FROM hits WHERE domain=? GROUP BY 1 ORDER BY 2 DESC",  # noqa: S608 - col is a literal below
                (domain,),
            )
        ]

    span = conn.execute(
        "SELECT MIN(bucket), MAX(bucket) FROM hits WHERE domain=?", (domain,)
    ).fetchone()
    return Drill(
        domain=domain,
        hourly=hourly,
        qtypes=breakdown("qtype"),
        zones=breakdown("zone"),
        first_seen=int(span[0]) if span[0] is not None else None,
        last_seen=int(span[1]) if span[1] is not None else None,
    )


# -------------------------------------------------------------- retention


def prune(conn: sqlite3.Connection, cutoff: int, now: int) -> dict[str, int]:
    """Delete rows older than ``cutoff``; live events older than 24 h too."""
    live_cutoff = max(cutoff, now - LIVE_KEEP_SECONDS)
    deleted: dict[str, int] = {}
    with transaction(conn):
        for name, sql, arg in (
            ("hits", "DELETE FROM hits WHERE bucket < ?", cutoff),
            ("hits_daily", "DELETE FROM hits_daily WHERE day < ?", cutoff - cutoff % DAY),
            ("live_events", "DELETE FROM live_events WHERE ts < ?", live_cutoff),
            ("pulls", "DELETE FROM pulls WHERE started < ?", cutoff),
            ("pull_requests", "DELETE FROM pull_requests WHERE requested < ?", now - 86400),
            ("files", "DELETE FROM files WHERE closed=1 AND last_seen < ?", cutoff),
        ):
            deleted[name] = conn.execute(sql, (arg,)).rowcount
    return deleted


def vacuum(conn: sqlite3.Connection) -> None:
    """Reclaim space (weekly)."""
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def domain_total(conn: sqlite3.Connection, domain: str, since: int) -> int:
    """Blocks for one exact domain since ``since``."""
    row = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM hits WHERE domain=? AND bucket >= ?", (domain, since)
    ).fetchone()
    return int(row[0])
