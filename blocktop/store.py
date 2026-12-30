"""SQLite storage: schema, exactly-once ingest, and read queries.

The daemon is the only writer of data tables. UI processes open the database
read-only, plus a separate short-lived writable connection used solely to
insert ``pull_requests`` rows.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from blocktop.attribute import Attributor
from blocktop.parse import Event
from blocktop.sites import site_of

SCHEMA_VERSION = 9
# Two samples whose Unbound start time (sample time - uptime) differs by more than this are
# either side of a restart. Covers sampling latency; the Firewalla/host clock offset cancels.
RESTART_SLACK = 60
LIVE_KEEP_SECONDS = 24 * 3600
ACL_KEEP_SECONDS = 3 * 3600  # raw dnsmasq ACL rows: only needed until the blocks are joined
ACL_MAX_KEEP_SECONDS = 2 * 86400  # … but never longer, even if Unbound pulls keep failing
ACL_MATCH_SECONDS = 1  # an ACL line and its Unbound block line share the epoch second
# Client values that are not a device: dnsmasq itself (before client tracking or with it off),
# several devices in the same second, and no ACL line found.
CLIENT_SEVERAL = "*"
CLIENT_UNKNOWN = "?"
CLIENT_FIREWALLA = "fw"  # the Firewalla's own lookups (logged without a MAC)
LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1"})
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
-- Every block line per minute incl. dnsmasq duplicates (numerator of the block ratio).
CREATE TABLE IF NOT EXISTS raw_blocks(
    bucket  INTEGER PRIMARY KEY,
    n       INTEGER NOT NULL
) WITHOUT ROWID;
-- unbound-control stats_noreset samples, one per pull (monotonic until Unbound restarts).
CREATE TABLE IF NOT EXISTS qstats(
    source    TEXT    NOT NULL,
    ts        INTEGER NOT NULL,
    queries   INTEGER NOT NULL,
    cachehits INTEGER NOT NULL,
    up        REAL,                     -- Unbound's time.up at the sample (v8; NULL before)
    PRIMARY KEY(source, ts)
) WITHOUT ROWID;
-- First/last block per domain within retention (Newly blocked view).
CREATE TABLE IF NOT EXISTS domains(
    domain     TEXT    PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    zone       TEXT    NOT NULL DEFAULT ''  -- local-zone of the newest block (v3)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS domains_first ON domains(first_seen);
-- Blocklist files on the Firewalla (v3). is_list=0: a .conf without block zones.
CREATE TABLE IF NOT EXISTS lists(
    file      TEXT    PRIMARY KEY,
    name      TEXT    NOT NULL,
    source    TEXT    NOT NULL DEFAULT '',
    entries   INTEGER,                      -- "# Entries:" header, if any
    zones     INTEGER NOT NULL,
    mtime     INTEGER NOT NULL,
    size      INTEGER NOT NULL,
    indexed   INTEGER NOT NULL,
    removed   INTEGER,                      -- epoch the file disappeared; NULL = current
    is_list   INTEGER NOT NULL,
    generated INTEGER NOT NULL DEFAULT 0    -- written by update_dns.sh
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS list_zones(
    zone TEXT NOT NULL,
    file TEXT NOT NULL,
    PRIMARY KEY(zone, file)
) WITHOUT ROWID;
-- The list Unbound actually uses for each zone (last current file by name).
CREATE TABLE IF NOT EXISTS zone_owner(
    zone TEXT PRIMARY KEY,
    file TEXT NOT NULL
) WITHOUT ROWID;
-- dnsmasq ACL log rows (v4), kept until joined (see acl_floor); joined to blocks by (domain, ts).
CREATE TABLE IF NOT EXISTS acl_events(
    ts     INTEGER NOT NULL,
    domain TEXT    NOT NULL,
    mac    TEXT    NOT NULL,
    ip     TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS acl_events_domain_ts ON acl_events(domain, ts);
CREATE INDEX IF NOT EXISTS acl_events_ts ON acl_events(ts);
-- Every client MAC seen in the ACL log (v4), with its newest addresses.
CREATE TABLE IF NOT EXISTS clients(
    mac        TEXT    PRIMARY KEY,
    ip4        TEXT    NOT NULL DEFAULT '',
    ip6        TEXT    NOT NULL DEFAULT '',
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    fw_name    TEXT    NOT NULL DEFAULT '',  -- name set in the Firewalla app (v5)
    lan_name   TEXT    NOT NULL DEFAULT '',  -- Firewalla's <host>.<suffix> name (v5)
    dhcp_name  TEXT    NOT NULL DEFAULT ''   -- hostname the device sent over DHCP (v5)
) WITHOUT ROWID;
-- v2 notifications hook: unused in v1
CREATE TABLE IF NOT EXISTS alerts_sent(key TEXT PRIMARY KEY, last_sent_utc INTEGER NOT NULL);
-- Blocklist management (v2): the UI queues a job, the daemon runs it over SSH and records
-- progress, so the UI stays database-only and a run survives the UI closing.
CREATE TABLE IF NOT EXISTS manage_jobs(
    id        INTEGER PRIMARY KEY,
    kind      TEXT    NOT NULL,         -- refresh | check_url | edit | update
    params    TEXT    NOT NULL DEFAULT '{}',    -- wiped once the job ends (may hold a URL)
    detail    TEXT    NOT NULL DEFAULT '',      -- masked one-line summary: the audit trail
    source    TEXT    NOT NULL DEFAULT 'tui',   -- tui | web
    state     TEXT    NOT NULL DEFAULT 'queued',  -- queued | running | done | failed
    requested INTEGER NOT NULL,
    started   INTEGER,
    finished  INTEGER,
    result    TEXT    NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS manage_events(
    id   INTEGER PRIMARY KEY,
    job  INTEGER NOT NULL,
    ts   INTEGER NOT NULL,
    kind TEXT    NOT NULL,              -- progress | log
    data TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS manage_events_job ON manage_events(job, id);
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
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to :data:`SCHEMA_VERSION` (new DBs just get stamped).

    v2 adds ``raw_blocks``, ``qstats`` and ``domains`` (created by the schema script);
    ``domains`` is backfilled once from ``hits`` so the Newly blocked view has a baseline.
    v3 adds ``domains.zone`` (backfilled from ``hits``) and the blocklist tables.
    v4 adds ``acl_events`` and ``clients`` (created by the schema script, nothing to backfill).
    v5 adds the Firewalla name columns to ``clients`` (filled by the next ACL poll).
    v6 drops placeholder MACs (``ff:ff:…``) from ``clients``: they were never one device.
    v7 adds ``manage_jobs`` and ``manage_events`` (created by the schema script).
    v8 adds ``qstats.up`` (Unbound's uptime per sample; old rows keep NULL).
    v9 rebuilds ``zone_owner``: the last file that defines a zone owns it, not the first.
    """
    row = conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
    version = int(row[0]) if row else 0
    if version >= SCHEMA_VERSION:
        return
    with transaction(conn):
        if version and version < 2:
            conn.execute(
                "INSERT OR IGNORE INTO domains(domain, first_seen, last_seen)"
                " SELECT domain, MIN(bucket), MAX(bucket) FROM hits GROUP BY domain"
            )
        if version and version < 5:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(clients)")}
            for col in ("fw_name", "lan_name", "dhcp_name"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE clients ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        if version and version < 3:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(domains)")}
            if "zone" not in cols:
                conn.execute("ALTER TABLE domains ADD COLUMN zone TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE domains SET zone = COALESCE((SELECT h.zone FROM hits h"
                " WHERE h.domain = domains.domain ORDER BY h.bucket DESC LIMIT 1), '')"
            )
        if version and version < 8:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(qstats)")}
            if "up" not in cols:
                conn.execute("ALTER TABLE qstats ADD COLUMN up REAL")
        if version and version < 6:
            conn.execute(
                "DELETE FROM clients WHERE mac IN ('ff:ff:ff:ff:ff:ff', '00:00:00:00:00:00')"
            )
        if version and version < 9:
            rebuild_zone_owner(conn)
        meta_set(conn, schema_version=SCHEMA_VERSION)


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open the database read-only (UI)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=5.0)
    _configure(conn)
    return conn


def _rollback(conn: sqlite3.Connection) -> None:
    """Roll back if a transaction is still open (SQLite may already have rolled it back
    itself, e.g. after ``SQLITE_FULL``); never raises over the error being handled."""
    if conn.in_transaction:
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` … ``COMMIT``; rolls back on any exception.

    A failed ``COMMIT`` (disk full, I/O error, deferred constraint) is rolled back too:
    left open, the connection would stay inside that transaction, so every later
    ``BEGIN`` failed and every autocommit write joined a transaction that never committed.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        _rollback(conn)
        raise
    try:
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise


# --------------------------------------------------------------------- meta


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Return a meta value."""
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return str(row[0]) if row else default


def meta_all(conn: sqlite3.Connection) -> dict[str, str]:
    """Return all meta key/values."""
    return {str(k): str(v) for k, v in conn.execute("SELECT k, v FROM meta")}


def meta_set(conn: sqlite3.Connection, **values: object) -> None:
    """Upsert meta values (``None`` deletes the key), all of them or none."""
    if len(values) > 1 and not conn.in_transaction:
        with transaction(conn):
            meta_set(conn, **values)
        return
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
    raw: Mapping[int, int] | None = None,
) -> None:
    """Atomically add ``events`` and persist the advanced ``fs`` position.

    Counts, live events, raw per-minute block counts (``raw``: bucket → lines incl.
    duplicates), domain first/last-seen and the file offset commit in ONE
    transaction, so a crash at any point either applies the whole chunk or none of it.
    """
    agg: Counter[tuple[int, str, str, str, str, str, str, str]] = Counter()
    daily: Counter[tuple[int, str]] = Counter()
    seen: dict[str, tuple[int, int, str]] = {}
    live: list[tuple[int, str, str, str, str, str, str]] = []
    live_floor = now - LIVE_KEEP_SECONDS
    for ev in events:
        lst = attributor.attribute(ev)
        agg[(ev.bucket, ev.domain, ev.zone, ev.qtype, ev.client, lst, ev.action, source)] += 1
        daily[(ev.ts - ev.ts % DAY, ev.domain)] += 1
        lo, hi, zone = seen.get(ev.domain, (ev.ts, ev.ts, ev.zone))
        seen[ev.domain] = (min(lo, ev.ts), max(hi, ev.ts), ev.zone if ev.ts >= hi else zone)
        if ev.ts >= live_floor:
            live.append((ev.ts, ev.domain, ev.zone, ev.qtype, ev.client, lst, source))
    with transaction(conn):
        conn.executemany(
            "INSERT INTO raw_blocks(bucket, n) VALUES(?,?)"
            " ON CONFLICT DO UPDATE SET n = n + excluded.n",
            list((raw or {}).items()),
        )
        conn.executemany(
            "INSERT INTO domains(domain, first_seen, last_seen, zone) VALUES(?,?,?,?)"
            " ON CONFLICT DO UPDATE SET first_seen = MIN(first_seen, excluded.first_seen),"
            " last_seen = MAX(last_seen, excluded.last_seen),"
            " zone = CASE WHEN excluded.last_seen >= last_seen THEN excluded.zone ELSE zone END",
            [(d, lo, hi, z) for d, (lo, hi, z) in seen.items()],
        )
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


def pulls_interrupted(conn: sqlite3.Connection, now: int) -> int:
    """At daemon start: a pull left without ``finished`` was cut off. Mark it failed."""
    return conn.execute(
        "UPDATE pulls SET finished=?, ok=0, err='interrupted by a restart' WHERE finished IS NULL",
        (now,),
    ).rowcount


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


_COUNTS_SQL = (
    "SELECT domain, SUM(n) AS n FROM ("
    " SELECT domain, n FROM hits WHERE bucket >= ? AND bucket < ? AND domain LIKE ?"
    " UNION ALL"
    " SELECT domain, n FROM hits_daily WHERE day >= ? AND domain LIKE ?"
    ") GROUP BY domain"
)


def _counts_params(since: int, like: str) -> tuple[int, int, str, int, str]:
    split = since + (-since) % DAY
    return (since, split, like, split, like)


def _domain_counts(conn: sqlite3.Connection, since: int, like: str) -> sqlite3.Cursor:
    """Exact per-domain counts since ``since``.

    Minute buckets cover ``[since, next UTC midnight)``; the daily rollup covers
    the rest. Long windows therefore scan ~1440x fewer rows; short windows stay
    entirely (or almost entirely) on minute buckets.
    """
    return conn.execute(_COUNTS_SQL, _counts_params(since, like))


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


def quarter_hours(
    conn: sqlite3.Connection, since: int, *, substring: str = "", client: str = ""
) -> dict[int, int]:
    """Blocks per quarter of an hour since ``since``: ``start (epoch seconds) → count``.

    Quarters, not hours: some time zones are 30 or 45 minutes off UTC. ``client`` limits it to
    one device.
    """
    like = f"%{substring.lower()}%" if substring else "%"
    return {
        int(start): int(n)
        for start, n in conn.execute(
            "SELECT bucket - bucket % 900, SUM(n) FROM hits"
            " WHERE bucket >= ? AND domain LIKE ? AND (? = '' OR client = ?) GROUP BY 1",
            (since, like, client, client),
        )
    }


def span_top(  # one short span: the primary key starts with the bucket
    conn: sqlite3.Connection, start: int, end: int, limit: int, *, by: str, substring: str = ""
) -> list[tuple[str, int]]:
    """Top ``limit`` domains or clients (``by``) of ``[start, end)``."""
    like = f"%{substring.lower()}%" if substring else "%"
    column = {"domain": "domain", "client": "client"}[by]
    return [
        (str(k), int(n))
        for k, n in conn.execute(
            f"SELECT {column}, SUM(n) FROM hits WHERE bucket >= ? AND bucket < ?"  # noqa: S608 - a literal above
            " AND domain LIKE ? GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT ?",
            (start, end, like, limit),
        )
    ]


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
    acl_cutoff = acl_floor(conn, now)
    deleted: dict[str, int] = {}
    with transaction(conn):
        for name, sql, arg in (
            ("hits", "DELETE FROM hits WHERE bucket < ?", cutoff),
            ("hits_daily", "DELETE FROM hits_daily WHERE day < ?", cutoff - cutoff % DAY),
            ("live_events", "DELETE FROM live_events WHERE ts < ?", live_cutoff),
            ("pulls", "DELETE FROM pulls WHERE started < ?", cutoff),
            ("pull_requests", "DELETE FROM pull_requests WHERE requested < ?", now - 86400),
            ("files", "DELETE FROM files WHERE closed=1 AND last_seen < ?", cutoff),
            ("raw_blocks", "DELETE FROM raw_blocks WHERE bucket < ?", cutoff),
            ("qstats", "DELETE FROM qstats WHERE ts < ?", cutoff),
            ("domains", "DELETE FROM domains WHERE last_seen < ?", cutoff),
            ("lists", "DELETE FROM lists WHERE removed IS NOT NULL AND removed < ?", cutoff),
            ("clients", "DELETE FROM clients WHERE last_seen < ?", cutoff),
            ("acl_events", "DELETE FROM acl_events WHERE ts < ?", acl_cutoff),
            (
                "list_zones",
                "DELETE FROM list_zones WHERE file NOT IN (SELECT file FROM lists) AND ? >= 0",
                cutoff,
            ),
        ):
            deleted[name] = conn.execute(sql, (arg,)).rowcount
        if deleted["lists"]:
            rebuild_zone_owner(conn)
        deleted["manage_jobs"] = job_prune(conn, now)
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


# ------------------------------------------------------------ query stats


def qstats_add(
    conn: sqlite3.Connection,
    source: str,
    ts: int,
    queries: int,
    cachehits: int,
    *,
    up: float | None = None,
) -> None:
    """Store one ``unbound-control stats_noreset`` sample (``up``: Unbound's ``time.up``)."""
    conn.execute(
        "INSERT OR REPLACE INTO qstats(source, ts, queries, cachehits, up) VALUES(?,?,?,?,?)",
        (source, ts, queries, cachehits, up),
    )


@dataclass(frozen=True, slots=True)
class QueryStats:
    """Unbound query totals over ``[start, end]`` aligned with the block log.

    ``queries`` / ``cachehits`` are what Unbound counted (dnsmasq double-forwards, so
    roughly 2x real). ``raw_blocks`` counts every block line in the same interval,
    duplicates included; ``counted`` is the deduplicated block count.
    """

    start: int
    end: int
    queries: int
    cachehits: int
    raw_blocks: int
    counted: int

    @property
    def span(self) -> int:
        """Seconds covered."""
        return self.end - self.start

    @property
    def block_pct(self) -> float | None:
        """Share of queries that were blocked (duplication cancels out)."""
        return 100.0 * self.raw_blocks / self.queries if self.queries else None

    @property
    def cache_pct(self) -> float | None:
        """Unbound cache-hit share."""
        return 100.0 * self.cachehits / self.queries if self.queries else None

    @property
    def est_queries(self) -> int:
        """Estimated real client queries: Unbound total scaled by counted/raw blocks."""
        if self.raw_blocks and self.counted:
            return round(self.queries * self.counted / self.raw_blocks)
        return self.queries

    @property
    def per_minute(self) -> float:
        """Estimated real queries per minute."""
        return self.est_queries * 60 / self.span if self.span > 0 else 0.0


def restarted(t0: int, up0: float | None, t1: int, up1: float | None) -> bool | None:
    """Did Unbound restart between two samples? ``None`` if either has no uptime.

    Unbound started at ``t - up``; a start time that moved forward means a new process. A
    step of this host's clock moves it too, so a new process must also be younger than the
    interval; without that a clock set forward counted every query since Unbound started
    as new.
    """
    if up0 is None or up1 is None:
        return None
    return (t1 - up1) - (t0 - up0) > RESTART_SLACK and up1 <= t1 - t0 + RESTART_SLACK


def _deltas(samples: Sequence[tuple[int, int, int, float | None]]) -> tuple[int, int]:
    """Sum counter increases between samples. After an Unbound restart the counters start
    from zero, so the later sample's value is the increase. A restart is known from the
    uptime, or (always, also for samples from before v8) from a counter that went down.
    """
    queries = hits = 0
    for (t0, q0, h0, up0), (t1, q1, h1, up1) in itertools.pairwise(samples):
        restart = restarted(t0, up0, t1, up1)
        restart = bool(restart) or q1 < q0 or h1 < h0
        queries += q1 if restart else q1 - q0
        hits += h1 if restart else h1 - h0
    return queries, hits


def query_stats(conn: sqlite3.Connection, since: int, source: str) -> QueryStats | None:
    """Query totals from the last sample before ``since`` to the newest; ``None`` if < 2."""
    before = conn.execute(
        "SELECT ts, queries, cachehits, up FROM qstats WHERE source=? AND ts < ?"
        " ORDER BY ts DESC LIMIT 1",
        (source, since),
    ).fetchall()
    inside = conn.execute(
        "SELECT ts, queries, cachehits, up FROM qstats WHERE source=? AND ts >= ? ORDER BY ts",
        (source, since),
    ).fetchall()
    samples = [
        (int(t), int(q), int(h), None if up is None else float(up))
        for t, q, h, up in [*before, *inside]
    ]
    if len(samples) < 2:
        return None
    queries, hits = _deltas(samples)
    start, end = samples[0][0], samples[-1][0]
    # Minutes (lo, hi]: the sample is taken before the drain, so the end minute's blocks
    # are already logged; excluding the start minute keeps adjacent intervals disjoint.
    lo, hi = start - start % 60, end - end % 60
    raw = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM raw_blocks WHERE bucket > ? AND bucket <= ?", (lo, hi)
    ).fetchone()[0]
    counted = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM hits WHERE bucket > ? AND bucket <= ?", (lo, hi)
    ).fetchone()[0]
    return QueryStats(start, end, queries, hits, int(raw), int(counted))


# ---------------------------------------------------------- newly blocked


def newly_blocked(
    conn: sqlite3.Connection, since: int, limit: int, *, substring: str = ""
) -> list[tuple[str, int, int, int]]:
    """Domains first blocked (within retention) at or after ``since``.

    Returns ``(domain, first_seen, last_seen, blocks since `since`)``, most-blocked first.
    """
    like = f"%{substring.lower()}%" if substring else "%"
    return [
        (str(d), int(first), int(last), int(n))
        for d, first, last, n in conn.execute(
            "SELECT d.domain, d.first_seen, d.last_seen, SUM(h.n) FROM domains d"
            " JOIN hits h ON h.domain = d.domain AND h.bucket >= ?"
            " WHERE d.first_seen >= ? AND d.domain LIKE ?"
            " GROUP BY d.domain ORDER BY 4 DESC, 1 LIMIT ?",
            (since - since % 60, since, like, limit),
        )
    ]


# ------------------------------------------------------------------ trends


def counts_between(
    conn: sqlite3.Connection, start: int, end: int, view: str = "domain"
) -> Counter[str]:
    """Blocked counts in ``[start, end)`` keyed by ``view``: ``domain``, ``site`` or ``tld``.

    Whole UTC days inside the range come from the daily rollup; the ragged ends from
    minute buckets, so long ranges stay cheap and the edges stay exact.
    """
    first_day = start + (-start) % DAY  # first midnight >= start
    last_day = end - end % DAY  # last midnight <= end
    if first_day >= last_day:
        cur = conn.execute(
            "SELECT domain, SUM(n) FROM hits WHERE bucket >= ? AND bucket < ? GROUP BY domain",
            (start, end),
        )
    else:
        cur = conn.execute(
            "SELECT domain, SUM(n) FROM ("
            " SELECT domain, n FROM hits WHERE bucket >= ? AND bucket < ?"
            " UNION ALL SELECT domain, n FROM hits_daily WHERE day >= ? AND day < ?"
            " UNION ALL SELECT domain, n FROM hits WHERE bucket >= ? AND bucket < ?"
            ") GROUP BY domain",
            (start, first_day, first_day, last_day, last_day, end),
        )
    counts: Counter[str] = Counter()
    for domain, n in cur:
        name = str(domain)
        key = (
            name
            if view == "domain"
            else site_of(name)
            if view == "site"
            else name.rsplit(".", 1)[-1]
        )
        counts[key] += int(n)
    return counts


# -------------------------------------------------------------- blocklists

UNLISTED = "(unlisted)"


@dataclass(frozen=True, slots=True)
class ListFileRow:
    """One file in ``LIST_DIR`` as indexed (``is_list`` False: no block zones)."""

    file: str
    name: str
    source: str
    entries: int | None
    zones: int
    mtime: int
    size: int
    indexed: int
    removed: int | None
    is_list: bool
    generated: bool


def _list_row(row: Sequence[object]) -> ListFileRow:
    file, name, source, entries, zones, mtime, size, indexed, removed, is_list, gen = row
    return ListFileRow(
        str(file),
        str(name),
        str(source),
        None if entries is None else int(str(entries)),
        int(str(zones)),
        int(str(mtime)),
        int(str(size)),
        int(str(indexed)),
        None if removed is None else int(str(removed)),
        bool(is_list),
        bool(gen),
    )


_LIST_COLS = "file, name, source, entries, zones, mtime, size, indexed, removed, is_list, generated"


def list_files_known(conn: sqlite3.Connection) -> dict[str, ListFileRow]:
    """Every file ever indexed (lists and non-lists, current and removed)."""
    return {
        r.file: r
        for r in map(_list_row, conn.execute(f"SELECT {_LIST_COLS} FROM lists"))  # noqa: S608 - constant
    }


def lists_all(conn: sqlite3.Connection) -> list[ListFileRow]:
    """Blocklists only, current first, then by file name (Unbound's load order)."""
    return [
        _list_row(r)
        for r in conn.execute(
            f"SELECT {_LIST_COLS} FROM lists WHERE is_list=1"  # noqa: S608 - constant
            " ORDER BY removed IS NOT NULL, file"
        )
    ]


def list_finish(conn: sqlite3.Connection, row: ListFileRow) -> None:
    """Write one file's metadata row (call inside a transaction)."""
    conn.execute(
        f"INSERT OR REPLACE INTO lists({_LIST_COLS}) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            row.file,
            row.name,
            row.source,
            row.entries,
            row.zones,
            row.mtime,
            row.size,
            row.indexed,
            row.removed,
            int(row.is_list),
            int(row.generated),
        ),
    )


def list_replace(
    conn: sqlite3.Connection, row: ListFileRow, zones: Iterable[str], *, batch: int = 50_000
) -> int:
    """Replace one file's metadata and zones (call inside a transaction).

    ``zones`` may be a generator with repeats; it is consumed in batches of ``batch``, so
    memory stays flat. Returns the number of distinct zones stored.
    """
    conn.execute("DELETE FROM list_zones WHERE file=?", (row.file,))
    list_finish(conn, row)
    stored = 0
    chunk: list[tuple[str, str]] = []
    for zone in zones:
        chunk.append((zone, row.file))
        if len(chunk) >= batch:
            stored += conn.executemany(
                "INSERT OR IGNORE INTO list_zones(zone, file) VALUES(?,?)", chunk
            ).rowcount
            chunk.clear()
    if chunk:
        stored += conn.executemany(
            "INSERT OR IGNORE INTO list_zones(zone, file) VALUES(?,?)", chunk
        ).rowcount
    return stored


def list_mark_removed(conn: sqlite3.Connection, file: str, now: int) -> None:
    """The file is gone from the Firewalla: keep its zones for history, flag it removed."""
    conn.execute("UPDATE lists SET removed=? WHERE file=? AND removed IS NULL", (now, file))


def rebuild_zone_owner(conn: sqlite3.Connection) -> None:
    """Recompute which list owns each zone and the cross-list duplicate count.

    Owner = the current file that sorts last (Unbound loads ``*.conf`` in name order and the
    last definition wins; checked on 1.26.1 and 1.19.2); removed lists only own zones no
    current list has. Clears ``zone_owner_stale``, which is set with every index change.
    """
    conn.execute("DELETE FROM zone_owner")
    conn.execute(
        "INSERT INTO zone_owner(zone, file)"
        " SELECT lz.zone, substr(MAX((CASE WHEN l.removed IS NULL THEN '1' ELSE '0' END)"
        " || lz.file), 2)"
        " FROM list_zones lz JOIN lists l ON l.file = lz.file GROUP BY lz.zone"
    )
    dups = conn.execute(
        "SELECT COUNT(*) FROM (SELECT lz.zone FROM list_zones lz JOIN lists l"
        " ON l.file = lz.file WHERE l.removed IS NULL GROUP BY lz.zone HAVING COUNT(*) > 1)"
    ).fetchone()[0]
    meta_set(conn, list_dup_zones=int(dups), zone_owner_stale=None)


@dataclass(frozen=True, slots=True)
class ListCount:
    """Blocks credited to one list in a window (``file`` empty = unlisted)."""

    file: str
    name: str
    removed: bool
    blocks: int
    domains: int
    overlap: int  # blocks of zones this list also has but another list owns


def lists_top(conn: sqlite3.Connection, since: int) -> list[ListCount]:
    """Blocks per owning list since ``since``, most first; unlisted zones grouped last-ish.

    Attribution is at query time through ``domains.zone`` → ``zone_owner``, so it covers
    all history and follows list changes.
    """
    params = _counts_params(since, "%")
    with_c = f"WITH c AS ({_COUNTS_SQL}), cz AS (SELECT c.domain, c.n, d.zone FROM c LEFT JOIN domains d ON d.domain = c.domain)"  # noqa: S608, E501 - constants
    owned = conn.execute(
        f"{with_c} SELECT COALESCE(o.file, ''), SUM(cz.n), COUNT(*) FROM cz"  # noqa: S608
        " LEFT JOIN zone_owner o ON o.zone = cz.zone GROUP BY 1",
        params,
    ).fetchall()
    overlap = dict(
        conn.execute(
            f"{with_c} SELECT lz.file, SUM(cz.n) FROM cz"  # noqa: S608
            " JOIN zone_owner o ON o.zone = cz.zone"
            " JOIN list_zones lz ON lz.zone = cz.zone AND lz.file != o.file GROUP BY lz.file",
            params,
        ).fetchall()
    )
    meta = {r.file: r for r in lists_all(conn)}
    out: list[ListCount] = []
    for file, blocks, domains in owned:
        f = str(file)
        row = meta.get(f)
        out.append(
            ListCount(
                f,
                row.name if row else UNLISTED,
                bool(row and row.removed),
                int(blocks),
                int(domains),
                int(overlap.pop(f, 0) or 0),
            )
        )
    for f, n in overlap.items():  # lists that only overlap (own nothing in the window)
        row = meta.get(str(f))
        if row:
            out.append(ListCount(row.file, row.name, row.removed is not None, 0, 0, int(n)))
    return sorted(out, key=lambda c: (c.file == "", -c.blocks, c.name))


def zone_lists(
    conn: sqlite3.Connection, zones: Iterable[str]
) -> dict[str, list[tuple[str, bool, bool]]]:
    """For each zone: ``[(list name, is_owner, removed)]``, owner first."""
    out: dict[str, list[tuple[str, bool, bool]]] = {}
    for zone in zones:
        rows = conn.execute(
            "SELECT l.name, lz.file = o.file, l.removed IS NOT NULL FROM list_zones lz"
            " JOIN lists l ON l.file = lz.file LEFT JOIN zone_owner o ON o.zone = lz.zone"
            " WHERE lz.zone = ? ORDER BY 2 DESC, l.removed IS NOT NULL, lz.file",
            (zone,),
        ).fetchall()
        out[zone] = [(str(n), bool(owner), bool(rem)) for n, owner, rem in rows]
    return out


def owner_names(conn: sqlite3.Connection, domains: Iterable[str]) -> dict[str, str]:
    """``domain → owning list name`` (domains whose zone is in no list are left out)."""
    names: dict[str, str] = {}
    for domain in domains:
        row = conn.execute(
            "SELECT l.name FROM domains d JOIN zone_owner o ON o.zone = d.zone"
            " JOIN lists l ON l.file = o.file WHERE d.domain = ?",
            (domain,),
        ).fetchone()
        if row:
            names[domain] = str(row[0])
    return names


# ----------------------------------------------------------------- clients


_MAC_VALUE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


class AclRow(NamedTuple):
    """One allowed query from Firewalla's dnsmasq ACL log.

    ``mac`` is the client value used for the join: a device MAC, :data:`CLIENT_FIREWALLA`,
    the sender's IP when its MAC is unknown, or ``""`` before that is resolved.
    """

    ts: int
    domain: str
    mac: str
    ip4: str
    ip6: str


def acl_floor(conn: sqlite3.Connection, now: int) -> int:
    """Oldest ACL row still needed: :data:`ACL_KEEP_SECONDS` before the start of the last
    successful Unbound pull (blocks after it are not joined yet), at most
    :data:`ACL_MAX_KEEP_SECONDS` back. Anchoring on *now* would drop the rows of blocks
    still waiting on the Firewalla when pulls are rare or failing."""
    raw = meta_get(conn, "ingested_through")
    ingested = int(raw) if raw and raw.isdigit() else now
    return max(min(now, ingested) - ACL_KEEP_SECONDS, now - ACL_MAX_KEEP_SECONDS)


def acl_commit(conn: sqlite3.Connection, rows: Sequence[AclRow], now: int, **meta: object) -> None:
    """Store ACL rows, refresh ``clients`` and set ``meta`` (the read position) atomically."""
    newest: dict[str, AclRow] = {}
    first: dict[str, int] = {}
    for r in rows:
        if not _MAC_VALUE.fullmatch(r.mac):
            continue  # this Firewalla or a bare IP: joinable, but not a device to list
        if r.mac not in newest or r.ts >= newest[r.mac].ts:
            newest[r.mac] = r
        first[r.mac] = min(first.get(r.mac, r.ts), r.ts)
    floor = acl_floor(conn, now)
    with transaction(conn):
        conn.executemany(
            "INSERT INTO acl_events(ts, domain, mac, ip) VALUES(?,?,?,?)",
            [(r.ts, r.domain, r.mac, r.ip4 or r.ip6) for r in rows if r.ts >= floor],
        )
        conn.executemany(
            "INSERT INTO clients(mac, ip4, ip6, first_seen, last_seen) VALUES(?,?,?,?,?)"
            " ON CONFLICT DO UPDATE SET"
            " ip4 = CASE WHEN excluded.ip4 != '' AND excluded.last_seen >= last_seen"
            "   THEN excluded.ip4 ELSE ip4 END,"
            " ip6 = CASE WHEN excluded.ip6 != '' AND excluded.last_seen >= last_seen"
            "   THEN excluded.ip6 ELSE ip6 END,"
            " first_seen = MIN(first_seen, excluded.first_seen),"
            " last_seen = MAX(last_seen, excluded.last_seen)",
            [(m, r.ip4, r.ip6, first[m], r.ts) for m, r in newest.items()],
        )
        conn.execute("DELETE FROM acl_events WHERE ts < ?", (floor,))
        meta_set(conn, **meta)


def resolve_client(conn: sqlite3.Connection, domain: str, ts: int) -> str:
    """The device behind a block: its MAC, :data:`CLIENT_SEVERAL` or :data:`CLIENT_UNKNOWN`.

    The ACL line and the Unbound line share the epoch second, so a device that asked in
    that exact second wins; ``± ACL_MATCH_SECONDS`` is only the fallback (a second boundary
    between the two logs). Before, a neighbour asking one second earlier or later made the
    block "several clients".
    """
    for lo, hi in ((ts, ts), (ts - ACL_MATCH_SECONDS, ts + ACL_MATCH_SECONDS)):
        macs = [
            str(m)
            for (m,) in conn.execute(
                "SELECT DISTINCT mac FROM acl_events WHERE domain=? AND ts BETWEEN ? AND ? LIMIT 2",
                (domain, lo, hi),
            )
        ]
        if macs:
            return macs[0] if len(macs) == 1 else CLIENT_SEVERAL
    return CLIENT_UNKNOWN


def top_clients(
    conn: sqlite3.Connection, since: int, limit: int, *, substring: str = ""
) -> list[tuple[str, int]]:
    """Blocks per client since ``since`` (``substring`` filters on the domain)."""
    like = f"%{substring.lower()}%" if substring else "%"
    return [
        (str(c), int(n))
        for c, n in conn.execute(
            "SELECT client, SUM(n) FROM hits WHERE bucket >= ? AND domain LIKE ?"
            " GROUP BY client ORDER BY 2 DESC, 1 LIMIT ?",
            (since, like, limit),
        )
    ]


def client_domains(
    conn: sqlite3.Connection, client: str, since: int, limit: int
) -> list[tuple[str, int]]:
    """Top blocked domains for one client since ``since``."""
    return [
        (str(d), int(n))
        for d, n in conn.execute(
            "SELECT domain, SUM(n) FROM hits WHERE client=? AND bucket >= ?"
            " GROUP BY domain ORDER BY 2 DESC, 1 LIMIT ?",
            (client, since, limit),
        )
    ]


def domain_clients(conn: sqlite3.Connection, domain: str, limit: int) -> list[tuple[str, int]]:
    """Clients blocked from one domain (whole retention), most blocks first."""
    return [
        (str(c), int(n))
        for c, n in conn.execute(
            "SELECT client, SUM(n) FROM hits WHERE domain=?"
            " GROUP BY client ORDER BY 2 DESC LIMIT ?",
            (domain, limit),
        )
    ]


def client_addresses(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """Newest ``(ip4, ip6)`` per MAC."""
    return {
        str(m): (str(a), str(b)) for m, a, b in conn.execute("SELECT mac, ip4, ip6 FROM clients")
    }


def forget_clients(conn: sqlite3.Connection) -> dict[str, int]:
    """Drop every stored client: blocks go back to dnsmasq's ``127.0.0.1``.

    ``hits`` rows that only differed by client are merged (summed) in the same transaction.
    """
    done: dict[str, int] = {}
    with transaction(conn):
        done["hits"] = conn.execute(
            "SELECT COUNT(*) FROM hits WHERE client != '127.0.0.1'"
        ).fetchone()[0]
        conn.execute(
            "CREATE TEMP TABLE forget_hits AS SELECT bucket, domain, zone, qtype, list, action,"
            " source, SUM(n) AS n FROM hits WHERE client != '127.0.0.1'"
            " GROUP BY bucket, domain, zone, qtype, list, action, source"
        )
        conn.execute("DELETE FROM hits WHERE client != '127.0.0.1'")
        conn.execute(
            "INSERT INTO hits(bucket, domain, zone, qtype, client, list, action, source, n)"
            " SELECT bucket, domain, zone, qtype, '127.0.0.1', list, action, source, n"
            " FROM forget_hits WHERE true ON CONFLICT DO UPDATE SET n = n + excluded.n"
        )
        conn.execute("DROP TABLE forget_hits")
        done["live_events"] = conn.execute(
            "UPDATE live_events SET client='127.0.0.1' WHERE client != '127.0.0.1'"
        ).rowcount
        done["clients"] = conn.execute("DELETE FROM clients").rowcount
        done["acl_events"] = conn.execute("DELETE FROM acl_events").rowcount
        conn.execute("DELETE FROM alerts_sent WHERE key LIKE 'client\\_%' ESCAPE '\\'")
        meta_set(conn, acl_since=None)
    return done


def client_coverage(conn: sqlite3.Connection, since: int) -> tuple[int, int, int]:
    """``(total, several, unknown)`` blocks since ``since`` (Health: how well the join works)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(n), 0),"
        " COALESCE(SUM(CASE WHEN client = ? THEN n END), 0),"
        " COALESCE(SUM(CASE WHEN client = ? THEN n END), 0)"
        " FROM hits WHERE bucket >= ?",
        (CLIENT_SEVERAL, CLIENT_UNKNOWN, since),
    ).fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def client_total(conn: sqlite3.Connection, client: str, since: int) -> int:
    """Blocks for one client since ``since``."""
    row = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM hits WHERE client=? AND bucket >= ?", (client, since)
    ).fetchone()
    return int(row[0])


def client_hours(conn: sqlite3.Connection, start: int, end: int) -> dict[str, dict[int, int]]:
    """Blocks per client and hour of ``[start, end)``: ``client → {hours before end: count}``."""
    out: dict[str, dict[int, int]] = {}
    for client, hour, n in conn.execute(
        "SELECT client, (? - 1 - bucket) / 3600, SUM(n) FROM hits"
        " WHERE bucket >= ? AND bucket < ? GROUP BY 1, 2",
        (end, start, end),
    ):
        out.setdefault(str(client), {})[int(hour)] = int(n)
    return out


def client_list_hits(
    conn: sqlite3.Connection, start: int, end: int, files: Sequence[str]
) -> list[tuple[str, str, int]]:
    """``(client, domain, count)`` of blocks in ``[start, end)`` whose zone is in one of the
    list ``files``, whether or not Unbound credits that list. Most blocks first."""
    return [
        (str(client), str(domain), int(n))
        for client, domain, n in conn.execute(
            "SELECT h.client, h.domain, SUM(h.n) FROM hits h"
            " WHERE h.bucket >= ? AND h.bucket < ? AND EXISTS ("
            " SELECT 1 FROM list_zones z WHERE z.zone = h.zone"
            " AND z.file IN (SELECT value FROM json_each(?)))"
            " GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2",
            (start, end, json.dumps(list(files))),
        )
    ]


class ClientNames(NamedTuple):
    """Names Firewalla knows for one MAC (``''`` where it has none)."""

    fw_name: str
    lan_name: str
    dhcp_name: str


def client_macs(conn: sqlite3.Connection) -> list[str]:
    """Every MAC in ``clients`` (the devices to look up names for)."""
    return [str(m) for (m,) in conn.execute("SELECT mac FROM clients ORDER BY mac")]


def set_client_names(conn: sqlite3.Connection, names: Mapping[str, ClientNames]) -> int:
    """Replace the Firewalla names of the given MACs; returns how many changed."""
    with transaction(conn):
        return sum(
            conn.execute(
                "UPDATE clients SET fw_name=?, lan_name=?, dhcp_name=? WHERE mac=?"
                " AND (fw_name, lan_name, dhcp_name) IS NOT (?, ?, ?)",
                (*n, mac, *n),
            ).rowcount
            for mac, n in names.items()
        )


def client_names(conn: sqlite3.Connection) -> dict[str, ClientNames]:
    """Firewalla names per MAC (only MACs with at least one)."""
    return {
        str(m): ClientNames(str(a), str(b), str(c))
        for m, a, b, c in conn.execute(
            "SELECT mac, fw_name, lan_name, dhcp_name FROM clients"
            " WHERE fw_name != '' OR lan_name != '' OR dhcp_name != ''"
        )
    }


# ------------------------------------------------------------ list management
# The UI queues jobs and reads progress; the daemon's worker thread runs them over SSH.

JOB_KINDS = frozenset({"refresh", "check_url", "edit", "update", "schedule", "allow"})
JOB_KEEP_SECONDS = 30 * DAY  # audit trail: the last month of who changed what


@dataclass(frozen=True, slots=True)
class Job:
    """One row of ``manage_jobs``."""

    id: int
    kind: str
    params: str
    detail: str
    source: str
    state: str  # queued | running | done | failed
    requested: int
    started: int | None
    finished: int | None
    result: str


_JOB_COLS = "id, kind, params, detail, source, state, requested, started, finished, result"


def job_enqueue(
    conn: sqlite3.Connection,
    kind: str,
    params: str,
    detail: str,
    *,
    source: str,
    now: int,
) -> int | None:
    """Queue a job; returns its id. ``update`` jobs coalesce: ``None`` while one is already
    queued or running (a second run would only wait on the script's lock)."""
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind: {kind}")
    with transaction(conn):
        if kind == "update":
            busy = conn.execute(
                "SELECT 1 FROM manage_jobs WHERE kind='update' AND state IN ('queued','running')"
            ).fetchone()
            if busy:
                return None
        cur = conn.execute(
            "INSERT INTO manage_jobs(kind, params, detail, source, requested)"
            " VALUES(?, ?, ?, ?, ?)",
            (kind, params, detail, source, now),
        )
    return cur.lastrowid


def job_claim(conn: sqlite3.Connection, now: int) -> Job | None:
    """Take the oldest queued job and mark it running."""
    with transaction(conn):
        row = conn.execute(
            f"SELECT {_JOB_COLS} FROM manage_jobs WHERE state='queued' ORDER BY id LIMIT 1"  # noqa: S608
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE manage_jobs SET state='running', started=? WHERE id=?", (now, row[0]))
    return Job(
        id=row[0], kind=row[1], params=row[2], detail=row[3], source=row[4],
        state="running", requested=row[6], started=now, finished=row[8], result=row[9],
    )  # fmt: skip


def job_finish(conn: sqlite3.Connection, job_id: int, now: int, ok: bool, result: str) -> None:
    """Close a job. The parameters are wiped: only the masked ``detail`` is kept."""
    conn.execute(
        "UPDATE manage_jobs SET state=?, finished=?, result=?, params='{}' WHERE id=?",
        ("done" if ok else "failed", now, result, job_id),
    )


def job_recover(conn: sqlite3.Connection, now: int) -> int:
    """After a restart: a job left ``running`` was cut off. Mark it failed."""
    return conn.execute(
        "UPDATE manage_jobs SET state='failed', finished=?, params='{}',"
        " result=CASE kind WHEN 'update' THEN"
        ' \'{"error": "interrupted by a restart - the update may still finish'
        " on the Firewalla\"}'"
        " ELSE '{\"error\": \"interrupted by a restart\"}' END WHERE state='running'",
        (now,),
    ).rowcount


def job_get(conn: sqlite3.Connection, job_id: int) -> Job | None:
    """One job by id."""
    row = conn.execute(
        f"SELECT {_JOB_COLS} FROM manage_jobs WHERE id=?",  # noqa: S608
        (job_id,),
    ).fetchone()
    return Job(*row) if row else None


def job_active(conn: sqlite3.Connection, kind: str | None = None) -> Job | None:
    """The newest queued or running job (of ``kind``), if any."""
    sql = f"SELECT {_JOB_COLS} FROM manage_jobs WHERE state IN ('queued','running')"  # noqa: S608
    args: tuple[str, ...] = ()
    if kind:
        sql, args = sql + " AND kind=?", (kind,)
    row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return Job(*row) if row else None


def job_latest(conn: sqlite3.Connection, kind: str | None = None, limit: int = 1) -> list[Job]:
    """Newest jobs first."""
    sql = f"SELECT {_JOB_COLS} FROM manage_jobs"  # noqa: S608
    args: tuple[object, ...] = ()
    if kind:
        sql, args = sql + " WHERE kind=?", (kind,)
    rows = conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [Job(*r) for r in rows]


def job_event(conn: sqlite3.Connection, job_id: int, ts: int, kind: str, data: str) -> None:
    """Append a progress or log event."""
    conn.execute(
        "INSERT INTO manage_events(job, ts, kind, data) VALUES(?, ?, ?, ?)",
        (job_id, ts, kind, data),
    )


def job_events(
    conn: sqlite3.Connection, job_id: int, after: int = 0, limit: int = 500
) -> list[tuple[int, int, str, str]]:
    """``(id, ts, kind, data)`` of a job's events after event id ``after``."""
    return [
        (int(a), int(b), str(c), str(d))
        for a, b, c, d in conn.execute(
            "SELECT id, ts, kind, data FROM manage_events WHERE job=? AND id>? ORDER BY id LIMIT ?",
            (job_id, after, limit),
        )
    ]


def job_prune(conn: sqlite3.Connection, now: int) -> int:
    """Drop finished jobs (and their events) older than :data:`JOB_KEEP_SECONDS`."""
    cutoff = now - JOB_KEEP_SECONDS
    ids = "SELECT id FROM manage_jobs WHERE state IN ('done','failed') AND requested < ?"
    conn.execute(f"DELETE FROM manage_events WHERE job IN ({ids})", (cutoff,))  # noqa: S608
    return conn.execute(
        "DELETE FROM manage_jobs WHERE state IN ('done','failed') AND requested < ?", (cutoff,)
    ).rowcount
