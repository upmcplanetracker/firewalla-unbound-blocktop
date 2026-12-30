"""UI-side data access: read-only queries plus pull-request inserts."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar
from zoneinfo import ZoneInfo

from rich.text import Text

from blocktop import heatmap, listmgr, store
from blocktop.config import Config
from blocktop.windows import Window, human_span, windows

# Busy timeout of the UI's short write connections (queueing a job, requesting a pull). The
# daemon can hold the write lock for longer (indexing a large list): the write is then not
# made, and the caller tells the user, instead of the exception ending the TUI.
WRITE_BUSY_MS = 5000
HEAT_DAYS = 31  # rows of the Hours view
_W = TypeVar("_W")

STATUS_STYLE = {
    "ok": "green",
    "pulling": "yellow",
    "retrying": "yellow",
    "starting": "yellow",
    "failed": "red",
    "disk-low": "red",
    "breaker-open": "bold red",
}


class Cooldown:
    """Rate-limits a key: :meth:`ready` is true at most once per ``seconds`` (monotonic)."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self.clock = clock
        self._last: float | None = None

    def ready(self) -> bool:
        """Return ``True`` and start the cooldown if it has elapsed, else ``False``."""
        now = self.clock()
        if self._last is not None and now - self._last < self.seconds:
            return False
        self._last = now
        return True


TREND_UP = 1.25  # ▲ when at least +25% vs the previous period
TREND_DOWN = 0.8  # ▼ when at most -20%


def trend(n: int, prev: int | None) -> tuple[str, str]:
    """``(symbol, style)`` comparing ``n`` with the previous period (``None`` = unknown)."""
    if prev is None:
        return "", ""
    if prev == 0:
        return "★", "cyan" if n else ""
    if n >= prev * TREND_UP:
        return "▲", "red"
    if n <= prev * TREND_DOWN:
        return "▼", "green"
    return "", ""


def count_cell(n: int, prev: int | None) -> Text:
    """Count with an optional trend symbol (``prev=None`` shows none)."""
    symbol, style = trend(n, prev)
    cell = Text(f"{n:,}")
    if symbol:
        cell.append(f" {symbol}", style=style)
    return cell


def fmt_next(ts: int | None, now: int, tz: ZoneInfo) -> str:
    """``14:00 (12 m)``; ``tomorrow 00:15 (52 m)`` or ``Dec 19 04:00 (1 h 5 m)`` on another
    local day; ``(due)`` once the time has passed. ``—`` if unknown."""
    if not ts:
        return "—"
    when = datetime.fromtimestamp(ts, tz)
    days = (when.date() - datetime.fromtimestamp(now, tz).date()).days
    clock = f"{when:%H:%M}"
    if days == 1:
        clock = f"tomorrow {clock}"
    elif days:
        clock = f"{when:%b} {when.day} {clock}"
    left = ts - now
    if left <= 0:
        return f"{clock} (due)"
    minutes = (left + 59) // 60  # never "0 m" while time is still left
    eta = f"{minutes} m" if minutes < 60 else f"{minutes // 60} h {minutes % 60} m"
    return f"{clock} ({eta})"


def fmt_local(ts: int | None, tz: ZoneInfo, pattern: str = "%Y-%m-%d %H:%M %Z") -> str:
    """Format epoch seconds in the display time zone."""
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, tz).strftime(pattern)


def ago(ts: int | None, now: int) -> str:
    """``23m ago`` style relative time."""
    if not ts:
        return "never"
    delta = now - ts
    return "just now" if delta < 5 else f"{human_span(delta) if delta >= 60 else f'{delta}s'} ago"


def bar(n: int, peak: int, width: int = 12) -> str:
    """Unicode bar scaled to ``peak`` with 1/8 resolution."""
    if peak <= 0 or n <= 0:
        return ""
    eighths = max(1, round(n / peak * width * 8))
    full, rem = divmod(eighths, 8)
    return "█" * full + ("▏▎▍▌▋▊▉"[rem - 1] if rem else "")


def wrap(text: str, width: int, indent: str = "") -> str:
    """Wrap a long name onto several lines so none of it is hidden.

    Breaks after ``.``, ``-`` or a space where possible, and inside a label only when the
    label alone is wider than a line. Continuation lines start with ``indent``.
    """
    lines, line = [], ""
    for part in re.findall(r"[^. -]*[. -]|[^. -]+", text):
        if len(line) + len(part.rstrip()) > width and line.strip() not in ("", "▸", "▾"):
            lines.append(line.rstrip())
            line = indent
        line += part
        while len(line.rstrip()) > width:
            lines.append(line[:width])
            line = indent + line[width:]
    lines.append(line.rstrip())
    return "\n".join(lines)


def collapse(
    rows: list[tuple[int, str, str, str, str]],
) -> list[tuple[int, str, str, str, int, str]]:
    """Collapse consecutive identical (domain, qtype, client) events into
    ``(ts, domain, zone, qtype, count, client)``.

    Input is newest-first; the kept timestamp is the newest of each run.
    """
    out: list[tuple[int, str, str, str, int, str]] = []
    for ts, domain, zone, qtype, client in rows:
        if out and out[-1][1] == domain and out[-1][3] == qtype and out[-1][5] == client:
            last = out[-1]
            out[-1] = (last[0], last[1], last[2], last[3], last[4] + 1, client)
        else:
            out.append((ts, domain, zone, qtype, 1, client))
    return out


@dataclass(frozen=True, slots=True)
class ManageSnapshot:
    """What the worker last saw on the Firewalla (``at`` is when, epoch seconds)."""

    at: int | None
    status: listmgr.ListsStatus | None
    lines: list[listmgr.EnvLine]
    error: str | None


@dataclass(frozen=True, slots=True)
class Status:
    """Header status snapshot."""

    status: str
    last_attempt: int | None
    last_success: int | None
    next_pull: int | None
    last_error: str | None
    failures: int
    newest_event: int | None
    rotation: str | None
    warnings: str | None
    stale: bool
    qstats: str | None = None  # last query-stats sampling outcome ("ok" / "error: …")
    allow: str | None = None  # last ALLOW_FILE read outcome
    lists: str | None = None  # last blocklist indexing outcome
    lists_checked: int | None = None
    list_dup_zones: int = 0  # zones defined by more than one current list
    acl: str | None = None  # last client-log poll outcome
    acl_last: int | None = None  # last successful client-log poll
    acl_gaps: int = 0
    acl_last_gap: int | None = None
    names: str | None = None  # last Firewalla device-name lookup outcome
    names_checked: int | None = None


class Reader:
    """Lazily (re)opens the DB read-only; tolerates the daemon not having run yet."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._conn: sqlite3.Connection | None = None
        self._bt_heat: tuple[tuple[object, ...], list[heatmap.Day]] = ((), [])

    def conn(self) -> sqlite3.Connection | None:
        """Read-only connection, or ``None`` until the DB exists."""
        if self._conn is None and self.cfg.db_path.exists():
            conn = None
            try:
                conn = store.connect_ro(self.cfg.db_path)
                conn.execute("SELECT 1 FROM meta LIMIT 1")  # the daemon is still creating it?
            except sqlite3.Error:
                if conn is not None:
                    conn.close()
            else:
                self._conn = conn
        return self._conn

    def close(self) -> None:
        """Close the read-only connection, if open."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @staticmethod
    def now() -> int:
        """Current epoch seconds."""
        return int(time.time())

    def status(self) -> Status:
        """Daemon status from ``meta``."""
        conn = self.conn()
        meta = store.meta_all(conn) if conn else {}

        def num(key: str) -> int | None:
            value = meta.get(key)
            return int(value) if value and value.isdigit() else None

        last_success = num("last_success")
        stale_after = 2 * self.cfg.pull_interval_minutes * 60
        stale = last_success is None or self.now() - last_success > stale_after
        return Status(
            status=meta.get("status", "no daemon"),
            last_attempt=num("last_attempt"),
            last_success=last_success,
            next_pull=num("next_pull"),
            last_error=meta.get("last_error"),
            failures=num("consecutive_failures") or 0,
            newest_event=num("newest_event_ts"),
            rotation=meta.get("rotation_status"),
            warnings=meta.get("last_warnings"),
            stale=stale,
            qstats=meta.get("qstats_status"),
            allow=meta.get("allow_status"),
            lists=meta.get("lists_status"),
            lists_checked=num("lists_checked"),
            list_dup_zones=num("list_dup_zones") or 0,
            acl=meta.get("acl_status"),
            acl_last=num("acl_last"),
            acl_gaps=num("acl_gaps") or 0,
            acl_last_gap=num("acl_last_gap"),
            names=meta.get("names_status"),
            names_checked=num("names_checked"),
        )

    def windows(self) -> list[Window]:
        """Retention-clamped windows with coverage footers."""
        conn = self.conn()
        oldest = store.oldest_bucket(conn) if conn else None
        return windows(self.now(), self.cfg.days_keep_data, self.cfg.tz, oldest, self.cfg.week_mode)

    def top(self, since: int, view: str, substring: str) -> list[tuple[str, int]]:
        """Top-N rows for a window."""
        conn = self.conn()
        if conn is None:
            return []
        return store.top(conn, since, self.cfg.top_n, view=view, substring=substring)

    def top_sites(self, since: int, substring: str) -> list[store.SiteGroup]:
        """Top-N registrable sites (with per-domain children) for a window."""
        conn = self.conn()
        if conn is None:
            return []
        return store.top_sites(conn, since, self.cfg.top_n, substring=substring)

    def total(self, since: int) -> int:
        """Total blocks in a window."""
        conn = self.conn()
        return store.total(conn, since) if conn else 0

    def domain_total(self, domain: str, since: int) -> int:
        """Blocks for one domain in a window."""
        conn = self.conn()
        return store.domain_total(conn, domain, since) if conn else 0

    def live(self, substring: str) -> list[tuple[int, str, str, str, str]]:
        """Events within the live window."""
        conn = self.conn()
        if conn is None:
            return []
        since = self.now() - self.cfg.live_window_minutes * 60
        return store.live(conn, since, substring)

    def drill(self, domain: str) -> store.Drill | None:
        """Drill-down for one domain."""
        conn = self.conn()
        return store.drilldown(conn, domain, self.now()) if conn else None

    def qstats(self, since: int) -> store.QueryStats | None:
        """Unbound query totals aligned with the block log, from the sample before ``since``."""
        conn = self.conn()
        try:
            return store.query_stats(conn, since, self.cfg.source) if conn else None
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return None

    def counts_between(self, start: int, end: int, view: str) -> Counter[str]:
        """Previous-period counts for trend arrows (``domain``/``site``/``tld``)."""
        conn = self.conn()
        try:
            return store.counts_between(conn, start, end, view) if conn else Counter()
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return Counter()

    def allow_list(self) -> list[str]:
        """Names in ``ALLOW_FILE`` as of the last pull."""
        conn = self.conn()
        raw = store.meta_get(conn, "allow_list") if conn else None
        try:
            names = json.loads(raw) if raw else []
        except ValueError:
            return []
        return [str(n) for n in names] if isinstance(names, list) else []

    def lists_top(self, since: int) -> list[store.ListCount]:
        """Blocks per owning blocklist in a window."""
        conn = self.conn()
        try:
            return store.lists_top(conn, since) if conn else []
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return []

    def lists_all(self) -> list[store.ListFileRow]:
        """Indexed blocklists (current first)."""
        conn = self.conn()
        try:
            return store.lists_all(conn) if conn else []
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return []

    def zone_lists(self, zones: list[str]) -> dict[str, list[tuple[str, bool, bool]]]:
        """Lists containing each zone (owner first)."""
        conn = self.conn()
        try:
            return store.zone_lists(conn, zones) if conn else {}
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return {}

    def owner_names(self, domains: list[str]) -> dict[str, str]:
        """Owning list name per domain."""
        conn = self.conn()
        try:
            return store.owner_names(conn, domains) if conn else {}
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return {}

    def history_start(self) -> int | None:
        """Earliest minute bucket held (how much baseline there is)."""
        conn = self.conn()
        return store.oldest_bucket(conn) if conn else None

    def heat(self, substring: str) -> list[heatmap.Day]:
        """Blocks per hour of each day held, at most :data:`HEAT_DAYS`, newest first.

        Reads every block of those days, so it runs again only after a pull, or in a new hour.
        """
        conn, now = self.conn(), self.now()
        if conn is None:
            return []
        key = (substring, now // 3600, store.meta_get(conn, "last_success"))
        if key != self._bt_heat[0]:
            days = min(HEAT_DAYS, self.cfg.days_keep_data)
            self._bt_heat = key, self._bt_days(conn, now, days, substring=substring)
        return self._bt_heat[1]

    def client_heat(self, client: str) -> list[heatmap.Day]:
        """The same for one device, a week."""
        conn = self.conn()
        if conn is None:
            return []
        return self._bt_days(conn, self.now(), min(7, self.cfg.days_keep_data), client=client)

    def _bt_days(
        self,
        conn: sqlite3.Connection,
        now: int,
        days: int,
        *,
        substring: str = "",
        client: str = "",
    ) -> list[heatmap.Day]:
        tz = self.cfg.tz
        since = heatmap.first_midnight(now, days, tz)
        counts = store.quarter_hours(conn, since, substring=substring, client=client)
        return heatmap.build(counts, now, days, tz, store.oldest_bucket(conn))

    def span_top(self, start: int, end: int, by: str, substring: str = "") -> list[tuple[str, int]]:
        """Top domains or clients (``by``) between two times."""
        conn = self.conn()
        if conn is None:
            return []
        return store.span_top(conn, start, end, self.cfg.top_n, by=by, substring=substring)

    def newly(self, substring: str) -> tuple[int, list[tuple[str, int, int, int]]]:
        """``(since, rows)`` for the Newly blocked view."""
        since = self.now() - self.cfg.new_window_hours * 3600
        conn = self.conn()
        if conn is None:
            return since, []
        return since, store.newly_blocked(conn, since, self.cfg.top_n, substring=substring)

    def top_clients(self, since: int, substring: str) -> list[tuple[str, int]]:
        """Blocks per client in a window."""
        conn = self.conn()
        return store.top_clients(conn, since, self.cfg.top_n, substring=substring) if conn else []

    def client_domains(self, client: str, since: int) -> list[tuple[str, int]]:
        """Top domains for one client in a window."""
        conn = self.conn()
        return store.client_domains(conn, client, since, self.cfg.top_n) if conn else []

    def domain_clients(self, domain: str) -> list[tuple[str, int]]:
        """Clients blocked from one domain."""
        conn = self.conn()
        try:
            return store.domain_clients(conn, domain, 8) if conn else []
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return []

    def client_names(self) -> dict[str, store.ClientNames]:
        """Firewalla names per MAC (refreshed by the daemon on every ACL poll)."""
        conn = self.conn()
        try:
            return store.client_names(conn) if conn else {}
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return {}

    def client_addresses(self) -> dict[str, tuple[str, str]]:
        """Newest ``(ip4, ip6)`` per MAC."""
        conn = self.conn()
        try:
            return store.client_addresses(conn) if conn else {}
        except sqlite3.OperationalError:  # DB not migrated yet (daemon starting)
            return {}

    def client_total(self, client: str, since: int) -> int:
        """Blocks for one client in a window."""
        conn = self.conn()
        return store.client_total(conn, client, since) if conn else 0

    def client_coverage(self, since: int) -> tuple[int, int, int]:
        """``(total, several, unknown)`` blocks since ``since``."""
        conn = self.conn()
        return store.client_coverage(conn, since) if conn else (0, 0, 0)

    def pulls(self) -> list[tuple[object, ...]]:
        """Recent pull history."""
        conn = self.conn()
        return store.recent_pulls(conn) if conn else []

    # ------------------------------------------------------ list management

    def meta(self, key: str) -> str | None:
        """One ``meta`` value."""
        conn = self.conn()
        return store.meta_get(conn, key) if conn else None

    def manage_snapshot(self) -> ManageSnapshot:
        """The worker's last status/env snapshot (``meta``), or an error/empty one."""
        conn = self.conn()
        meta = store.meta_all(conn) if conn else {}
        status, lines, at = None, [], None
        try:
            if "lm_status" in meta:
                raw = json.loads(meta["lm_status"])
                at, status = raw.get("at"), listmgr.status_from_dict(raw)
            lines = listmgr.one_per_name(
                listmgr.EnvLine(**r) for r in json.loads(meta.get("lm_env", "[]"))
            )
        except (ValueError, TypeError):
            status, lines = None, []
        return ManageSnapshot(at, status, lines, meta.get("lm_error"))

    def _write(self, fn: Callable[[sqlite3.Connection], _W]) -> _W | None:
        """Run ``fn`` on a short-lived writable connection; ``None`` if the database does not
        exist yet or stays locked longer than :data:`WRITE_BUSY_MS`."""
        if not self.cfg.db_path.exists():
            return None
        try:
            conn = sqlite3.connect(
                self.cfg.db_path, isolation_level=None, timeout=WRITE_BUSY_MS / 1000
            )
        except sqlite3.Error:
            return None
        try:
            conn.execute(f"PRAGMA busy_timeout={int(WRITE_BUSY_MS)}")
            return fn(conn)
        except sqlite3.OperationalError:  # "database is locked" (a long daemon write)
            return None
        finally:
            conn.close()

    def queue_job(
        self, kind: str, params: dict[str, object], detail: str, source: str = "tui"
    ) -> int | None:
        """Queue a list-management job for the daemon. ``None`` if an update is already
        queued or running, or the database does not exist yet or is busy."""
        return self._write(
            lambda conn: store.job_enqueue(
                conn, kind, json.dumps(params), detail, source=source, now=self.now()
            )
        )

    def job(self, job_id: int) -> store.Job | None:
        """One job (state, result)."""
        conn = self.conn()
        return store.job_get(conn, job_id) if conn else None

    def active_job(self, kind: str | None = None) -> store.Job | None:
        """The newest queued or running job, optionally of one kind."""
        conn = self.conn()
        return store.job_active(conn, kind) if conn else None

    def recent_jobs(self, kind: str | None = None, limit: int = 5) -> list[store.Job]:
        """Newest jobs first."""
        conn = self.conn()
        return store.job_latest(conn, kind, limit) if conn else []

    def job_phase(self, job_id: int) -> str:
        """The phase a running job reported last (``""`` if none yet)."""
        conn = self.conn()
        if conn is None:
            return ""
        row = conn.execute(
            "SELECT data FROM manage_events WHERE job=? AND kind='progress'"
            " ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        try:
            return str(json.loads(row[0]).get("phase", "")) if row else ""
        except ValueError:
            return ""

    def job_events(self, job_id: int, after: int = 0) -> list[tuple[int, int, str, str]]:
        """Events of a job after event id ``after``."""
        conn = self.conn()
        return store.job_events(conn, job_id, after) if conn else []

    def request_pull(self, kind: str) -> bool:
        """Queue an on-demand pull. False if the database does not exist yet or is busy."""

        def req(conn: sqlite3.Connection) -> bool:
            store.request_pull(conn, kind, self.now())
            return True

        return bool(self._write(req))
