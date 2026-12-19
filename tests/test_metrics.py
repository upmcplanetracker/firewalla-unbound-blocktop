"""/metrics: Prometheus text, aggregates only, cached."""

from __future__ import annotations

import re
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from blocktop import metrics, store
from tests.conftest import block_line
from tests.test_lists import _install

LINE = re.compile(
    r'^(#.*|[a-z_]+(\{[a-z_]+="[^"\\\n]*(\\.[^"\\\n]*)*"(,[a-z_]+="[^"]*")*\})? \S+)$'
)


def _seed(env) -> None:  # type: ignore[no-untyped-def]
    _install(env, "dedupe")
    now = int(time.time())
    env.set_stats(1000, 100)
    env.clock.now = now - 7200
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    env.append(
        block_line(now - 30, "x.ads.example", zone="ads.example")
        + block_line(now - 20, "sub.tracker.example", zone="tracker.example")
        + block_line(now - 10, "own.unlisted.example", zone="unlisted.example")
    )
    env.set_stats(1180, 130)
    env.clock.now = now
    p.pull()
    store.meta_set(conn, lm_dirty=int(now), last_success=now, last_attempt=now)


async def _get(env, **kw):  # type: ignore[no-untyped-def]
    app = web.Application()
    metrics.add_routes(app, env.cfg, **kw)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/metrics")
        return resp.status, resp.headers["Content-Type"], await resp.text()


async def test_exposition(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _seed(env)
    status, ctype, body = await _get(env)
    assert status == 200 and ctype.startswith("text/plain; version=0.0.4")
    assert all(LINE.match(line) for line in body.splitlines()), body
    assert 'blocktop_blocks{window="1h"} 3' in body
    assert f'blocktop_block_ratio{{window="1h"}} {3 / 180!r}' in body  # 3 blocks, 180 queries
    assert 'blocktop_list_blocks{window="24h",list="hagezi_pro"} 2' in body
    assert 'blocktop_list_blocks{window="24h",list="(unlisted)"} 1' in body
    assert 'blocktop_list_zones{list="oisd_big"} 2' in body
    assert (
        "blocktop_pull_stale 0" in body and "blocktop_pull_last_success_timestamp_seconds" in body
    )
    assert "blocktop_lists_edits_pending 1" in body
    assert 'blocktop_build_info{version="' in body
    assert body.count("# TYPE blocktop_blocks ") == 1


async def test_no_domains_or_clients_in_the_output(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    _seed(env)
    _, _, body = await _get(env)
    for leak in ("x.ads.example", "sub.tracker", "unlisted.example", "192.168", "client"):
        assert leak not in body


async def test_cached_for_fifteen_seconds(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _seed(env)
    t = [1000.0]
    app = web.Application()
    metrics.add_routes(app, env.cfg, clock=lambda: t[0])
    async with TestClient(TestServer(app)) as client:
        first = await (await client.get("/metrics")).text()
        store.meta_set(env.conn(), lm_dirty=None)
        t[0] += 5
        assert await (await client.get("/metrics")).text() == first  # still cached
        t[0] += 11
        assert "blocktop_lists_edits_pending 0" in await (await client.get("/metrics")).text()


async def test_works_before_the_first_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    status, _, body = await _get(env)
    assert status == 200 and "blocktop_build_info" in body


def test_label_escaping() -> None:
    out = metrics._Out()
    out.add("m", "gauge", "h", [({"list": 'a"b\\c\nd'}, 1.5)])
    assert out.text().splitlines()[2] == 'm{list="a\\"b\\\\c\\nd"} 1.5'


@pytest.mark.parametrize(
    ("env_vars", "expected"),
    [
        ({}, True),
        ({"API_ENABLED": "false"}, False),
        ({"API_ENABLED": "false", "METRICS_ENABLED": "true"}, True),
        ({"METRICS_ENABLED": "false"}, False),
    ],
)
def test_enabled_follows_the_api_setting_by_default(make_env, env_vars, expected) -> None:  # type: ignore[no-untyped-def]
    assert make_env(**env_vars).cfg.metrics_enabled is expected
