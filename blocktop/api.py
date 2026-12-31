"""Read-only JSON summary for dashboards (gethomepage ``customapi``), served by ``blocktop web``.

``GET /api/summary[?top=N]`` returns status, per-window totals with block % and top-N (and the
top-N clients with ``CLIENTS=on``), and flat convenience keys (``blocked_24h`` …) so a
dashboard widget needs no array paths.

With several Firewallas the summary is the first one's; ``?fw=2`` asks for another, and
``firewallas`` lists them all with their state.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web

from blocktop import __version__, clients
from blocktop.config import Config
from blocktop.ui.data import Reader

DEFAULT_TOP = 5


def _clients(reader: Reader, since: int, top: int) -> list[dict[str, Any]]:
    """Top clients for a window (``CLIENTS=on``). Names come from config, never the request."""
    names = reader.client_names()
    return [
        {"client": c, "name": clients.label(reader.cfg, c, names), "count": n}
        for c, n in reader.top_clients(since, "")[:top]
    ]


def summary(reader: Reader, top: int = DEFAULT_TOP) -> dict[str, Any]:
    """Build the summary document from the read-only database."""
    cfg, now, st = reader.cfg, reader.now(), reader.status()
    top = max(0, min(top, cfg.top_n))
    windows: list[dict[str, Any]] = []
    flat: dict[str, Any] = {}
    for w in reader.windows():
        blocked = reader.total(w.since)
        qs = reader.qstats(w.since)
        pct = round(qs.block_pct, 2) if qs and qs.block_pct is not None else None
        windows.append(
            {
                "key": w.key,
                "title": w.title,
                "since": w.since,
                "blocked": blocked,
                "block_pct": pct,
                "top": [
                    {"name": name, "count": n} for name, n in reader.top(w.since, "domain", "")
                ][:top],
                "lists": [
                    {
                        "name": c.name,
                        "file": c.file,
                        "removed": c.removed,
                        "blocked": c.blocks,
                        "share_pct": round(100.0 * c.blocks / blocked, 2) if blocked else None,
                    }
                    for c in (reader.lists_top(w.since) if cfg.lists_enabled else [])
                    if c.blocks
                ],
                **({"clients": _clients(reader, w.since, top)} if cfg.clients_enabled else {}),
            }
        )
        flat[f"blocked_{w.key}"] = blocked
        flat[f"block_pct_{w.key}"] = pct
    _since, new = reader.newly("")
    allq = reader.qstats(0)
    return {
        "version": __version__,
        **({"firewalla": cfg.fw_name} if cfg.several else {}),
        "generated": now,
        "status": st.status,
        "stale": st.stale,
        "last_success": st.last_success,
        "next_pull": st.next_pull,
        "newest_event": st.newest_event,
        "new_domains": len(new),
        "new_window_hours": cfg.new_window_hours,
        **flat,
        "windows": windows,
        "query_stats": None
        if allq is None
        else {
            "start": allq.start,
            "end": allq.end,
            "unbound_queries": allq.queries,
            "est_queries": allq.est_queries,
            "per_minute": round(allq.per_minute, 1),
            "block_pct": None if allq.block_pct is None else round(allq.block_pct, 2),
            "cache_pct": None if allq.cache_pct is None else round(allq.cache_pct, 2),
        },
    }


def _state(reader: Reader) -> dict[str, Any]:
    """One entry of ``firewallas``."""
    st = reader.status()
    return {
        "fw": reader.cfg.fw_number,
        "name": reader.cfg.fw_name,
        "status": st.status,
        "stale": st.stale,
        "last_success": st.last_success,
    }


def _build(cfg: Config, number: int, top: int) -> dict[str, Any]:
    """One request: fresh read-only connections in the worker thread, closed afterwards."""
    readers = {c.fw_number: Reader(c) for c in cfg.firewallas}
    try:
        body = summary(readers[number], top)
        if cfg.several:
            body["firewallas"] = [_state(r) for r in readers.values()]
        return body
    finally:
        for reader in readers.values():
            reader.close()


def add_routes(app: web.Application, cfg: Config) -> None:
    """Register ``/api/summary`` on ``app``; queries run off the event loop."""
    known = [str(c.fw_number) for c in cfg.firewallas]

    async def handle(request: web.Request) -> web.Response:
        raw = request.query.get("top", str(DEFAULT_TOP))
        if not raw.isdecimal() or len(raw) > 4:
            raise web.HTTPBadRequest(text="top must be a non-negative integer")
        number = request.query.get("fw", "1")
        if number not in known:
            raise web.HTTPBadRequest(text=f"fw must be one of {', '.join(known)}")
        body = await asyncio.to_thread(_build, cfg, int(number), int(raw))
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    app.router.add_get("/api/summary", handle, name="api-summary")
