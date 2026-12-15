"""/api/summary through aiohttp's test client."""

from __future__ import annotations

import re
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from blocktop.api import add_routes
from tests.conftest import SAMPLE


async def test_summary(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="20")
    now = int(time.time())
    env.set_stats(1000, 100)
    env.clock.now = now - 7200
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    env.append(re.sub(r"^\[1797353\d{3}\]", f"[{now - 30}]", SAMPLE.read_text(), flags=re.M))
    env.set_stats(1180, 130)
    env.clock.now = now
    p.pull()

    app = web.Application()
    add_routes(app, env.cfg)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/summary?top=2")
        assert resp.status == 200
        body = await resp.json()
        assert body["blocked_1h"] == 9 and body["blocked_24h"] == 9
        assert body["block_pct_1h"] == 10.0
        assert "blocked_30d" not in body  # hidden by DAYS_KEEP_DATA=20
        assert [w["key"] for w in body["windows"]] == ["1h", "24h", "7d"]
        assert len(body["windows"][0]["top"]) == 2
        assert body["new_domains"] == 3
        assert body["query_stats"]["unbound_queries"] == 180
        assert body["windows"][0]["lists"] == [
            {"name": "(unlisted)", "file": "", "removed": False, "blocked": 9, "share_pct": 100.0}
        ]
        assert (await client.get("/api/summary?top=x")).status == 400
        assert (await client.get("/api/summary?top=999")).status == 200  # clamped to TOP_N
