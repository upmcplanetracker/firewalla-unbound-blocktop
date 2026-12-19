"""Device names from Firewalla's Redis device list: lookup, priority, refresh, safety, UI.

Field names and values mirror what a Gold Plus returned (2026-12-16); MACs are fake.
"""

from __future__ import annotations

import sqlite3
import time

import pytest
from textual.widgets import DataTable, Static

from blocktop import clients, config, store
from blocktop.remote import Remote, RemoteError, local_prefix
from blocktop.ui.app import BlocktopApp, ClientScreen, DrillScreen, LiveScreen, client_links
from tests.conftest import acl_line, block_line

NAMED = "02:00:00:00:00:01"  # renamed in the app
LANONLY = "02:00:00:00:00:02"  # not renamed: Firewalla's .lan name
DHCPONLY = "02:00:00:00:00:03"  # only a DHCP hostname
BARE = "02:00:00:00:00:04"  # nothing known
BONJOUR = "02:00:00:00:00:05"  # only a Bonjour name, and a local domain that is not a host name
HOSTS = {
    NAMED: {
        "name": "Missy Pixel 8",
        "localDomain": "pixel-8",
        "dhcpName": "Pixel-8",
        "bname": "Generic PCL Laser Printer",
    },
    LANONLY: {"localDomain": "pihole1", "dhcpName": "pihole1", "bname": "Printer"},
    DHCPONLY: {"dnsmasq.dhcp.leaseName": "Nest-Cam"},
    BONJOUR: {"localDomain": "den.tv", "bname": "Den TV", "bonjourName": "Den TV"},
}


def seed(env, macs: list[str]) -> sqlite3.Connection:  # type: ignore[no-untyped-def]
    now = int(time.time())
    env.clock.now = now
    for i, mac in enumerate(macs):
        env.acl_append(acl_line(now - 30, f"d{i}.example", mac, ip4=f"192.0.2.{10 + i}"))
        env.append(block_line(now - 30, f"d{i}.example"))
    conn = env.conn()
    env.puller(conn).pull()
    return conn


def test_names_priority_and_bonjour_ignored(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis(HOSTS)
    env = make_env(CLIENTS="on", CLIENT_NAMES=f"{DHCPONLY}=front door cam")
    conn = seed(env, [NAMED, LANONLY, DHCPONLY, BARE])
    names = store.client_names(conn)
    label = {m: clients.label(env.cfg, m, names) for m in (NAMED, LANONLY, DHCPONLY, BARE)}
    assert label == {
        NAMED: "Missy Pixel 8",  # app name
        LANONLY: "pihole1.lan",  # Firewalla's default .lan name, never "Printer"
        DHCPONLY: "front door cam",  # CLIENT_NAMES wins over Firewalla
        BARE: BARE,
    }
    assert names[DHCPONLY].dhcp_name == "Nest-Cam"
    assert store.meta_get(conn, "names_status") == "ok"


def test_bonjour_name_is_the_last_resort_before_the_mac(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis(HOSTS)
    env = make_env(CLIENTS="on")
    conn = seed(env, [BONJOUR, BARE])
    names = store.client_names(conn)
    assert clients.label(env.cfg, BONJOUR, names) == "Den TV"
    assert clients.label(env.cfg, BARE, names) == BARE


def test_custom_lan_suffix(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis(HOSTS, suffix="home.arpa")
    env = make_env(CLIENTS="on")
    conn = seed(env, [LANONLY])
    assert store.client_names(conn)[LANONLY].lan_name == "pihole1.home.arpa"


def test_rename_in_app_shows_up_on_next_poll(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis(HOSTS)
    env = make_env(CLIENTS="on")
    conn = seed(env, [NAMED])
    fake_redis({NAMED: {**HOSTS[NAMED], "name": "Missy new phone"}})
    env.puller(conn).pull_acl()
    assert store.client_names(conn)[NAMED].fw_name == "Missy new phone"
    fake_redis({NAMED: {"dhcpName": "Pixel-8"}})  # name removed in the app
    env.puller(conn).pull_acl()
    assert clients.label(env.cfg, NAMED, store.client_names(conn)) == "Pixel-8"


def test_off_issues_no_redis_call(make_env, fake_redis, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake_redis(HOSTS)
    env = make_env(CLIENTS="on", CLIENT_NAMES_FIREWALLA="off")

    def boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("redis read with CLIENT_NAMES_FIREWALLA=off")

    monkeypatch.setattr(Remote, "firewalla_names", boom)
    conn = seed(env, [NAMED])
    assert store.client_names(conn) == {}


def test_default_on(make_env) -> None:  # type: ignore[no-untyped-def]
    assert make_env(CLIENTS="on").cfg.client_names_firewalla is True


def test_redis_failure_never_fails_the_pull(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    monkeypatch.setattr(
        Remote, "firewalla_names", lambda *_a: (_ for _ in ()).throw(RemoteError("command", "x"))
    )
    conn = seed(env, [NAMED])
    assert store.total(conn, 0) == 1
    assert (store.meta_get(conn, "names_status") or "").startswith("error:")


def test_remote_refuses_bad_mac_and_misaligned_reply(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    remote = Remote(env.cfg, local_prefix())
    with pytest.raises(RemoteError) as exc:
        remote.firewalla_names(["02:00:00:00:00:0g; rm -rf /"])
    assert exc.value.kind == "refused"
    fake_redis({NAMED: {"name": "two\nlines"}})
    with pytest.raises(RemoteError) as exc:
        remote.firewalla_names([NAMED.upper()])
    assert exc.value.kind == "names"


def test_untrusted_names_are_cleaned_and_never_markup(make_env) -> None:  # type: ignore[no-untyped-def]
    n = clients.from_firewalla(["[bold red]x\x1b[2J" + "y" * 100, "", "bad host!", "", ""], "")
    assert n.fw_name.startswith("[bold red]x[2J") and len(n.fw_name) == clients.MAX_NAME
    assert n.lan_name == ""  # not a hostname: no .lan name
    env = make_env(CLIENTS="on")
    content = client_links(env.cfg, [(NAMED, 3), ("192.0.2.9'); x('", 1)], {NAMED: n})
    assert "[bold red]x" in content.plain  # shown literally
    clickable = [s for s in content.spans if "@click" in str(s.style)]
    assert len(clickable) == 1 and NAMED in str(clickable[0].style)  # odd value: not clickable


def test_schema_v4_upgrade_adds_name_columns(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    conn = env.conn()
    conn.executescript(
        "DROP TABLE clients; CREATE TABLE clients(mac TEXT PRIMARY KEY, ip4 TEXT NOT NULL "
        "DEFAULT '', ip6 TEXT NOT NULL DEFAULT '', first_seen INTEGER NOT NULL, "
        "last_seen INTEGER NOT NULL) WITHOUT ROWID; UPDATE meta SET v='4' WHERE k='schema_version';"
    )
    conn.close()
    conn = env.conn()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(clients)")}
    assert {"fw_name", "lan_name", "dhcp_name"} <= cols
    assert store.meta_get(conn, "schema_version") == str(store.SCHEMA_VERSION)


async def test_ui_names_wrap_and_drill_to_ip_mac(make_env, fake_redis) -> None:  # type: ignore[no-untyped-def]
    long_name = "Emporia Hall Bathroom Towel Rack"
    fake_redis({NAMED: {"name": long_name}, LANONLY: HOSTS[LANONLY]})
    env = make_env(CLIENTS="on")
    seed(env, [NAMED, LANONLY]).close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        table = app.query_one("#t-1h", DataTable)
        cells = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
        assert any("\n" in c and c.replace("\n", " ") == long_name for c in cells)  # wrapped
        app.action_client(NAMED)
        await pilot.pause()
        assert isinstance(app.screen, ClientScreen)
        text = str(app.screen.query_one("#client-details", Static).render())
        assert f"MAC: {NAMED}" in text and "IPv4: 192.0.2.10" in text
        assert f"Name in the Firewalla app: {long_name}" in text
        await pilot.press("escape")
        app.push_screen(DrillScreen(app.reader, "d1.example"))
        await pilot.pause()
        assert "pihole1.lan" in str(app.screen.query_one("#drill-clients", Static).render())
        await pilot.press("escape")
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, LiveScreen)
        live = app.screen.query_one("#live-table", DataTable)
        assert any("\n" in str(live.get_row_at(i)[4]) for i in range(live.row_count))


def test_config_rejects_bad_names_flag(make_env) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(config.ConfigError):
        make_env(CLIENT_NAMES_FIREWALLA="sometimes")
