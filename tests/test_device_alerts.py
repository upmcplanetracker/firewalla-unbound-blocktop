"""Alerts per device (NOTIFY_CLIENTS=on)."""

from __future__ import annotations

import logging

import pytest

from blocktop import alerts, config, store
from blocktop.alerts import DeviceWatch
from blocktop.ui.app import device_alert_line
from blocktop.ui.data import Reader
from tests.conftest import T0

H = 3600
TV = "02:00:00:00:00:01"
LAPTOP = "02:00:00:00:00:02"
END = T0 - T0 % 60 + 60


def hit(conn, ago: float, client: str, n: int, domain: str = "ads.example") -> None:  # type: ignore[no-untyped-def]
    """``n`` blocks, ``ago`` hours before the end of the newest hour."""
    bucket = END - 60 - int(ago * H) // 60 * 60
    conn.execute(
        "INSERT INTO hits(bucket, domain, zone, qtype, client, list, action, source, n)"
        " VALUES(?, ?, ?, 'A', ?, '', 'always_nxdomain', 'firewalla', ?)",
        (bucket, domain, domain, client, n),
    )


@pytest.fixture
def world(make_env):  # type: ignore[no-untyped-def]
    def make(**env: str):  # type: ignore[no-untyped-def]
        bundle = make_env(
            CLIENTS="on",
            NOTIFY_CLIENTS="on",
            NOTIFY_URL="https://ntfy.sh/t",
            CLIENT_NAMES=f"{TV}=living room tv",
            **env,
        )
        conn = bundle.conn()
        store.meta_set(conn, last_success=T0)
        return bundle.cfg, conn

    return make


def found(cfg, conn) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {a.key: a.message for a in DeviceWatch(cfg).alerts(conn, store.meta_all(conn))}


def test_a_busy_device(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world()
    hit(conn, 100, TV, 150)
    hit(conn, 0.5, TV, 290)
    hit(conn, 0.2, TV, 10, "b.example")
    assert found(cfg, conn) == {
        f"client_busy:{TV}": "living room tv: 300 blocks in an hour. Its busiest hour in the 7 "
        "days before had 150. Most: ads.example (290), b.example (10)"
    }


@pytest.mark.parametrize(
    ("before", "ago", "now"),
    [
        (151, 100, 300),  # not twice its busiest hour
        (10, 100, 299),  # under NOTIFY_CLIENT_MIN
        (10, 10, 5000),  # a new device: no history to compare with
        (10, 7 * 24 + 2, 5000),  # its history is older than 7 days
    ],
)
def test_nothing_unusual(world, before: int, ago: int, now: int) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world()
    hit(conn, ago, TV, before)
    hit(conn, 0.5, TV, now)
    assert found(cfg, conn) == {}


def test_only_devices(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world()
    for client in ("*", "?", "fw", "127.0.0.1", "192.0.2.7"):
        hit(conn, 100, client, 1)
        hit(conn, 0.5, client, 5000)
    assert set(found(cfg, conn)) == {"client_busy:192.0.2.7"}


def test_rare_pulls_are_covered_whole(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world(PULL_INTERVAL_MINUTES="180")
    hit(conn, 100, TV, 10)
    hit(conn, 2.5, TV, 400)
    hit(conn, 0.5, TV, 5)
    assert "400 blocks in an hour" in found(cfg, conn)[f"client_busy:{TV}"]


def add_list(conn, name: str, file: str, zones: list[str], removed: int | None = None) -> None:  # type: ignore[no-untyped-def]
    conn.execute(
        "INSERT INTO lists(file, name, source, entries, zones, mtime, size, indexed, removed,"
        " is_list, generated) VALUES(?, ?, '', NULL, ?, 1, 1, 1, ?, 1, 1)",
        (file, name, len(zones), removed),
    )
    conn.executemany("INSERT INTO list_zones(zone, file) VALUES(?, ?)", [(z, file) for z in zones])


def test_watched_lists(world, caplog) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world(NOTIFY_CLIENT_LISTS="Threat, tif.conf, nope")
    add_list(conn, "threat", "00-threat.conf", ["bad.example", "worse.example"])
    add_list(conn, "tif_mini", "tif.conf", ["tif.example"])
    add_list(conn, "old", "nope.conf", ["ads.example"], removed=5)
    add_list(conn, "ads", "ads.conf", ["ads.example", "bad.example"])
    hit(conn, 0.5, LAPTOP, 1, "bad.example")
    hit(conn, 0.4, LAPTOP, 3, "tif.example")
    hit(conn, 0.4, LAPTOP, 900)
    hit(conn, 1.5, TV, 1, "worse.example")  # reported after the pull before
    with caplog.at_level(logging.WARNING):
        watch = DeviceWatch(cfg)
        (alert,) = watch.alerts(conn, store.meta_all(conn))
        store.meta_set(conn, last_success=T0 + 5)
        watch.alerts(conn, store.meta_all(conn))
    assert alert.key == f"client_list:{LAPTOP}"
    assert alert.message.startswith(
        f"{LAPTOP} asked for: tif.example (3), bad.example (1). Watched"
    )
    assert caplog.text.count("no blocklist called nope") == 1
    line = device_alert_line(Reader(cfg))
    assert "from 300 blocks" in line and line.endswith("⚠ no list called nope")


def test_many_domains_are_cut(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world(NOTIFY_CLIENT_LISTS="threat")
    names = [f"d{i}.example" for i in range(8)]
    add_list(conn, "threat", "threat.conf", names)
    for i, name in enumerate(names):
        hit(conn, 0.5, TV, 10 - i, name)
    assert "d4.example (6) and 3 more. Watched: threat." in found(cfg, conn)[f"client_list:{TV}"]


def test_once_per_cooldown_and_never_resolved(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world(NOTIFY_CLIENT_LISTS="threat", NOTIFY_STALE_HOURS="100")
    add_list(conn, "threat", "threat.conf", ["bad.example"])
    hit(conn, 0.5, TV, 1, "bad.example")
    watch, sent = DeviceWatch(cfg), []

    def check(now: int) -> int:
        alerts.check(
            conn, cfg, now, T0, lambda a, resolved: sent.append((a.key, resolved)), devices=watch
        )
        return len(sent)

    key = f"client_list:{TV}"
    assert check(T0) == 1 and check(T0 + 60) == 1
    store.meta_set(conn, last_success=T0 + 2 * H)  # a quiet hour
    assert check(T0 + 2 * H) == 1
    hit(conn, -2.5, TV, 1, "bad.example")
    store.meta_set(conn, last_success=T0 + 3 * H)  # again, within the cooldown
    assert check(T0 + 3 * H) == 1
    assert check(T0 + 6 * H) == 2  # over, and still there
    store.meta_set(conn, last_success=T0 + 8 * H)
    check(T0 + 13 * H)
    assert sent == [(key, False), (key, False)]
    assert not conn.execute("SELECT * FROM alerts_sent").fetchall()


def test_restart_does_not_repeat_and_forget_clients_forgets(world) -> None:  # type: ignore[no-untyped-def]
    cfg, conn = world(NOTIFY_CLIENT_LISTS="threat")
    add_list(conn, "threat", "threat.conf", ["bad.example"])
    hit(conn, 0.5, TV, 1, "bad.example")
    sent: list[str] = []
    for _ in range(2):  # a new DeviceWatch each time, as after a restart
        alerts.check(conn, cfg, T0, T0, lambda a, _r: sent.append(a.key), devices=DeviceWatch(cfg))
    assert len(sent) == 1
    conn.execute("INSERT INTO alerts_sent VALUES('stale', 1)")
    store.forget_clients(conn)
    assert conn.execute("SELECT key FROM alerts_sent").fetchall() == [("stale",)]


def test_off_by_default_and_settings(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    conn = env.conn()
    store.meta_set(conn, last_success=T0)
    hit(conn, 100, TV, 1)
    hit(conn, 0.5, TV, 5000)
    assert not env.cfg.notify_clients
    assert DeviceWatch(env.cfg).alerts(conn, store.meta_all(conn)) == []
    base = {"FW_HOST": "192.168.1.1"}
    with pytest.raises(config.ConfigError, match="needs CLIENTS=on"):
        config.load({**base, "NOTIFY_CLIENTS": "on"}, require_ssh=False)
    with pytest.raises(config.ConfigError, match="as shown in the Lists view"):
        config.load({**base, "NOTIFY_CLIENT_LISTS": "a b"}, require_ssh=False)
    cfg = config.load({**base, "CLIENTS": "on", "NOTIFY_CLIENTS": "on"}, require_ssh=False)
    assert "NOTIFY_URL is not set" in device_alert_line(Reader(cfg))
