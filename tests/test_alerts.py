"""Alert conditions, the fire / cooldown / resolve lifecycle, and real HTTP delivery."""

from __future__ import annotations

import dataclasses
import http.server
import json
import threading
from collections.abc import Iterator
from typing import ClassVar

import pytest

from blocktop import alerts, listmgr, store
from blocktop.alerts import Alert

H = 3600


def _run(conn, cfg, now, started, log) -> None:  # type: ignore[no-untyped-def]
    alerts.check(conn, cfg, now, started, lambda a, resolved: log.append((a.key, resolved)))


def test_evaluate_conditions(make_env) -> None:  # type: ignore[no-untyped-def]
    cfg = make_env(NOTIFY_STALE_HOURS="2").cfg
    now = 10 * H
    assert alerts.evaluate(cfg, {"last_success": str(now - H)}, now, 0) == {}
    assert set(alerts.evaluate(cfg, {}, now, now - 3 * H)) == {"stale"}  # never succeeded
    assert alerts.evaluate(cfg, {}, now, now - H) == {}  # just started
    active = alerts.evaluate(
        cfg,
        {
            "last_success": str(now - 5 * H),
            "breaker_until": str(now + 600),
            "rotation_status": "verify failed: blocks.log.1797353713",
            "status": "disk-low",
        },
        now,
        0,
    )
    assert set(active) == {"stale", "breaker", "rotation", "disk"}
    assert "5 h" in active["stale"].message


def test_lifecycle_fire_cooldown_resolve(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(NOTIFY_STALE_HOURS="1", NOTIFY_COOLDOWN_HOURS="6")
    conn, cfg, log = env.conn(), env.cfg, []
    t = 100 * H
    store.meta_set(conn, last_success=t - 2 * H)
    _run(conn, cfg, t, 0, log)
    assert log == [("stale", False)]
    _run(conn, cfg, t + H, 0, log)  # still active, inside cooldown: nothing
    assert len(log) == 1
    _run(conn, cfg, t + 6 * H, 0, log)  # cooldown over: reminder
    assert log[-1] == ("stale", False) and len(log) == 2
    store.meta_set(conn, last_success=t + 6 * H)
    _run(conn, cfg, t + 6 * H + 60, 0, log)
    assert log[-1] == ("stale", True)
    assert conn.execute("SELECT COUNT(*) FROM alerts_sent").fetchone()[0] == 0


def test_failed_send_is_retried(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(NOTIFY_STALE_HOURS="1")
    conn, calls = env.conn(), []

    def flaky(alert: Alert, resolved: bool) -> None:
        calls.append(alert.key)
        if len(calls) == 1:
            raise OSError("connection refused")

    store.meta_set(conn, last_success=1)
    alerts.check(conn, env.cfg, 10 * H, 0, flaky)
    alerts.check(conn, env.cfg, 10 * H + 60, 0, flaky)
    assert calls == ["stale", "stale"]
    assert conn.execute("SELECT key FROM alerts_sent").fetchall() == [("stale",)]


class _Capture(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[dict[str, str], bytes]]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Capture.seen.append((dict(self.headers), body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def capture() -> Iterator[str]:
    _Capture.seen = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Capture)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/blocktop"
    srv.shutdown()


def test_ntfy_delivery(make_env, capture) -> None:  # type: ignore[no-untyped-def]
    cfg = make_env(NOTIFY_URL=capture, NOTIFY_TOKEN="tk_abc").cfg  # noqa: S106 - test value
    alerts.http_sender(cfg)(Alert("stale", "blocktop: no pull", "msg body"), False)
    headers, body = _Capture.seen[0]
    assert body == b"msg body"
    assert headers["Title"] == "blocktop: no pull" and headers["Priority"] == "high"
    assert headers["Authorization"] == "Bearer tk_abc"


def test_webhook_delivery(make_env, capture) -> None:  # type: ignore[no-untyped-def]
    cfg = make_env(NOTIFY_URL=capture, NOTIFY_KIND="webhook").cfg
    alerts.http_sender(cfg)(Alert("disk", "t", "m"), True)
    headers, body = _Capture.seen[0]
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {
        "key": "disk",
        "title": "t",
        "message": "m",
        "state": "resolved",
        "source": "firewalla",
    }
    assert "Authorization" not in headers


def test_token_masked_in_summary(make_env) -> None:  # type: ignore[no-untyped-def]
    cfg = make_env(NOTIFY_TOKEN="secret123").cfg  # noqa: S106 - test value
    assert ("NOTIFY_TOKEN", "***", "set") in cfg.settings


def test_notify_url_path_is_not_logged(make_env) -> None:
    """Anyone who knows an ntfy topic or a webhook's path can read or post there."""
    cfg = make_env(NOTIFY_URL="https://ntfy.example:8443/secret-topic").cfg
    assert ("NOTIFY_URL", "https://ntfy.example:8443/***", "set") in cfg.settings
    assert cfg.notify_url.endswith("/secret-topic")


# ------------------------------------------------------------------ blocklists


def _lists_meta(at: int, *, error: str | None = None, **over: object) -> dict[str, str]:
    row = listmgr.ListRow("oisd_big", "https://e.example/x", "o.conf", True, 1, 9, 0, False, "ok")
    if over.pop("stale", False):
        row = dataclasses.replace(row, stale=True, age_days=12)
    st = listmgr.ListsStatus(
        version="3.2.7", env_file="", env_errors=0, unbound_running=True, last_run_ts=at,
        last_run_result="ok", pending_install=False, rolled_back=False, running=False,
        schedule_cron="17 4 * * *", schedule_live=True, stale_days=8, lists=(row,),
    )  # fmt: skip
    st = dataclasses.replace(st, **over)  # type: ignore[arg-type]
    meta = {"last_success": str(at), "lm_status": json.dumps({"at": at, **dataclasses.asdict(st)})}
    return meta | ({"lm_error": error} if error else {})


@pytest.mark.parametrize(
    ("over", "keys"),
    [
        ({}, set()),
        ({"last_run_result": "partial: 1 problem(s)"}, set()),  # turns stale if it goes on
        ({"stale": True}, {"lists_stale"}),
        ({"last_run_result": "config test failed"}, {"lists_update"}),
        ({"last_run_result": "rolled back", "rolled_back": True}, {"lists_update"}),
        ({"pending_install": True}, {"lists_update"}),
        ({"pending_install": True, "running": True}, set()),  # an install in progress
        ({"env_errors": 2}, {"lists_env"}),
        ({"error": "network: down"}, set()),  # just now
    ],
)
def test_list_conditions(make_env, over, keys) -> None:  # type: ignore[no-untyped-def]
    cfg = make_env(LIST_MANAGE="on").cfg
    now = 1000 * H
    assert set(alerts.evaluate(cfg, _lists_meta(now, **over), now, 0)) == keys


def test_list_alert_text_and_switches(make_env) -> None:  # type: ignore[no-untyped-def]
    now = 1000 * H
    cfg = make_env(LIST_MANAGE="on").cfg
    active = alerts.evaluate(cfg, _lists_meta(now, stale=True, schedule_cron=None), now, 0)
    assert "oisd_big (12 d)" in active["lists_stale"].message
    assert "No automatic update is scheduled" in active["lists_stale"].message
    meta = _lists_meta(now - 5 * H, error="network: down") | {"last_success": str(now)}
    assert set(alerts.evaluate(cfg, meta, now, 0)) == {"lists_status"}
    assert alerts.evaluate(cfg, {"last_success": str(now), "lm_status": "{}"}, now, 0) == {}
    off = dataclasses.replace(cfg, notify_lists=False)
    assert alerts.evaluate(off, _lists_meta(now, stale=True), now, 0) == {}
    assert (
        alerts.evaluate(
            dataclasses.replace(cfg, list_manage=False), _lists_meta(now, stale=True), now, 0
        )
        == {}
    )
