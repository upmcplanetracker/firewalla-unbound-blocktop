"""Prometheus text exposition for ``GET /metrics``, served by ``blocktop web``.

Aggregates only: totals per window, per list (list names are the only labels), freshness and
the state of list management. No domains, clients or other per-visitor series, so the output
holds no browsing data and its cardinality is bounded by the number of lists.

With several Firewallas every sample also has a ``firewalla`` label with the name.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from typing import Any

from aiohttp import web

from blocktop import __version__
from blocktop.config import Config
from blocktop.ui.data import Reader

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
CACHE_SECONDS = 15.0
Sample = tuple[dict[str, str], float]


def _esc(value: str) -> str:
    """Label-value escaping from the exposition format."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(float(v))


class _Out:
    """Collects metric families, skipping ones with no samples. A family's samples must be in
    one block, so those of several Firewallas are put together here."""

    def __init__(self) -> None:
        self.labels: dict[str, str] = {}  # on every sample added from now on
        self._families: dict[str, tuple[str, str, list[str]]] = {}

    def add(self, name: str, kind: str, help_: str, samples: Iterable[Sample]) -> None:
        rows = []
        for labels, value in samples:
            tag = ",".join(f'{k}="{_esc(v)}"' for k, v in (labels | self.labels).items())
            rows.append(f"{name}{{{tag}}} {_num(value)}" if tag else f"{name} {_num(value)}")
        if rows:
            self._families.setdefault(name, (kind, help_, []))[2].extend(rows)

    def one(self, name: str, kind: str, help_: str, value: float | None) -> None:
        if value is not None:
            self.add(name, kind, help_, [({}, value)])

    def text(self) -> str:
        lines = []
        for name, (kind, help_, rows) in self._families.items():
            lines += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}", *rows]
        return "\n".join(lines) + "\n"


def _collect(reader: Reader, out: _Out) -> None:
    """Every metric of one Firewalla."""
    cfg, st = reader.cfg, reader.status()
    out.labels = {"firewalla": cfg.fw_name} if cfg.several else {}
    out.add("blocktop_build_info", "gauge", "blocktop version.", [({"version": __version__}, 1)])
    out.one(
        "blocktop_up", "gauge", "1 if the database could be read.", float(reader.conn() is not None)
    )

    wins = reader.windows()
    out.add(
        "blocktop_blocks",
        "gauge",
        "Blocked queries seen in the window.",
        [({"window": w.key}, reader.total(w.since)) for w in wins],
    )
    ratios: list[Sample] = []
    for w in wins:
        qs = reader.qstats(w.since)
        if qs and qs.block_pct is not None:
            ratios.append(({"window": w.key}, qs.block_pct / 100.0))
    out.add("blocktop_block_ratio", "gauge", "Blocked share of all queries in the window.", ratios)
    allq = reader.qstats(0)
    if allq is not None:
        out.one(
            "blocktop_queries_per_minute", "gauge", "Unbound queries per minute.", allq.per_minute
        )
        if allq.cache_pct is not None:
            out.one(
                "blocktop_cache_hit_ratio",
                "gauge",
                "Unbound cache hit share.",
                allq.cache_pct / 100,
            )

    if cfg.lists_enabled:
        out.add(
            "blocktop_list_blocks",
            "gauge",
            "Blocks credited to a list in the window (the first list that defines the zone).",
            [
                ({"window": w.key, "list": c.name}, c.blocks)
                for w in wins
                for c in reader.lists_top(w.since)
                if c.blocks
            ],
        )
        rows = [r for r in reader.lists_all() if r.is_list and r.removed is None]
        out.add(
            "blocktop_list_zones",
            "gauge",
            "Zones in each list file.",
            [({"list": r.name}, r.zones) for r in rows],
        )
        out.add(
            "blocktop_list_updated_timestamp_seconds",
            "gauge",
            "Modification time of each list file.",
            [({"list": r.name}, r.mtime) for r in rows],
        )
        out.one(
            "blocktop_duplicate_zones",
            "gauge",
            "Zones defined by more than one list.",
            st.list_dup_zones,
        )

    out.one(
        "blocktop_pull_stale", "gauge", "1 if the last successful pull is overdue.", float(st.stale)
    )
    out.one("blocktop_pull_failures", "gauge", "Consecutive failed pulls.", st.failures)
    out.one(
        "blocktop_pull_last_success_timestamp_seconds",
        "gauge",
        "Last successful pull.",
        st.last_success,
    )
    out.one(
        "blocktop_pull_last_attempt_timestamp_seconds",
        "gauge",
        "Last pull attempt.",
        st.last_attempt,
    )
    out.one(
        "blocktop_newest_event_timestamp_seconds",
        "gauge",
        "Newest block event in the database.",
        st.newest_event,
    )

    snap = reader.manage_snapshot()
    ls = snap.status
    if ls is not None:
        out.one(
            "blocktop_lists_last_run_timestamp_seconds",
            "gauge",
            "update_dns.sh last run.",
            ls.last_run_ts or None,
        )
        out.one(
            "blocktop_lists_last_run_ok",
            "gauge",
            "1 if update_dns.sh's last run succeeded.",
            float(ls.last_run_result == "ok"),
        )
        out.one(
            "blocktop_lists_running",
            "gauge",
            "1 while update_dns.sh is running.",
            float(ls.running),
        )
        out.one(
            "blocktop_lists_pending_install",
            "gauge",
            "1 if built lists are waiting to be installed.",
            float(ls.pending_install),
        )
        out.one(
            "blocktop_lists_rolled_back",
            "gauge",
            "1 if the last run was rolled back.",
            float(ls.rolled_back),
        )
        out.one(
            "blocktop_lists_env_errors", "gauge", "Invalid lines in blocklists.env.", ls.env_errors
        )
        out.one(
            "blocktop_lists_schedule_enabled",
            "gauge",
            "1 if update_dns.sh has a cron entry.",
            float(ls.schedule_cron is not None),
        )
    out.one(
        "blocktop_lists_edits_pending",
        "gauge",
        "1 if blocklists.env edits are not yet applied.",
        float(bool(reader.meta("lm_dirty"))),
    )


def _build(cfg: Config) -> str:
    """One scrape: fresh read-only connections in the worker thread, closed afterwards."""
    out = _Out()
    for one in cfg.firewallas:
        reader = Reader(one)
        try:
            _collect(reader, out)
        finally:
            reader.close()
    return out.text()


def add_routes(
    app: web.Application, cfg: Config, *, clock: Callable[[], float] = time.monotonic
) -> None:
    """Register ``/metrics``. The body is cached for :data:`CACHE_SECONDS`, so frequent scrapes
    (or several scrapers) cost one set of queries per interval."""
    cache: dict[str, Any] = {"at": -1e9, "body": ""}
    lock = asyncio.Lock()

    async def handle(_request: web.Request) -> web.Response:
        async with lock:
            if clock() - cache["at"] >= CACHE_SECONDS:
                cache["body"] = await asyncio.to_thread(_build, cfg)
                cache["at"] = clock()
        return web.Response(body=cache["body"].encode(), headers={"Content-Type": CONTENT_TYPE})

    app.router.add_get("/metrics", handle, name="metrics")
