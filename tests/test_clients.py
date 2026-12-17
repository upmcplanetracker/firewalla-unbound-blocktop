"""Clients from Firewalla's dnsmasq ACL log: parsing, config, the join, rotation, gaps,
CLIENTS=off, retention, forget-clients, heartbeat, UI and API.

MACs are locally administered (02:…) and IPs are documentation ranges: never real ones.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static

from blocktop import acl, clients, config, store
from blocktop.api import summary
from blocktop.daemon import Daemon
from blocktop.remote import Remote, RemoteError, local_prefix
from blocktop.ui.app import BlocktopApp, ClientScreen, LiveScreen
from blocktop.ui.data import Reader
from tests.conftest import T0, acl_line, block_line

MAC1 = "02:00:00:00:00:01"
MAC2 = "02:00:00:00:00:02"


def clients_of(conn) -> dict[str, int]:  # type: ignore[no-untyped-def]
    return dict(store.top_clients(conn, 0, 100))


# ------------------------------------------------------------------ parse


def test_parse_allowed_line() -> None:
    row = acl.parse_line(acl_line(T0, "Ads.Example.COM.", MAC1.upper(), ip4="192.0.2.7"))
    assert row == store.AclRow(T0, "ads.example.com", MAC1, "192.0.2.7", "")


def test_parse_ipv6_only_and_repeated() -> None:
    line = acl_line(T0, "a.example", MAC2, ip4="", ip6="2001:db8::5").rstrip("\n")
    row = acl.parse_line(line)
    assert row == store.AclRow(T0, "a.example", MAC2, "", "2001:db8::5")
    repeated = "Dec 16 14:08:07 localhost dnsmasq[1]: message repeated 2 times: [ " + line + "]"
    assert acl.parse_line(repeated) == row


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (acl_line(T0, "a.example", verdict="Blocked"), None),  # Firewalla's own rule
        ("Dec 16 14:08:07 localhost dnsmasq[1]: started, version 2.80\n", None),
        (acl_line(T0, "a.example", "zz:00:00:00:00:01"), False),
        (acl_line(T0, "a.example", ip4="999.1.1.1"), False),
        (acl_line(T0, "bad name.example"), False),
        ("Dec 16 [ACL][Allowed]ts=nope\n", False),
    ],
)
def test_parse_ignored_and_garbage(line: str, expected: object) -> None:
    assert acl.parse_line(line) is expected


def test_parse_chunk_counts() -> None:
    stats = acl.AclStats()
    data = (
        acl_line(T0, "a.example")
        + acl_line(T0 + 1, "b.example", verdict="Blocked")
        + "junk [ACL]\n"
    ).encode()
    rows = acl.parse_chunk(data, stats)
    assert [r.domain for r in rows] == ["a.example"]
    assert (stats.rows, stats.ignored, stats.errors, stats.first_ts) == (1, 1, 1, T0)


# ----------------------------------------------------------------- config


def test_client_config(make_env, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    names = tmp_path / "names"
    names.write_text("# devices\n02-00-00-00-00-01=Eric's (iPad)\n02:00:00:00:00:02 = nuc, \n")
    env = make_env(
        CLIENTS="on",
        CLIENT_NAMES_FILE=str(names),
        CLIENT_NETWORKS="LAN=192.0.2.0/24,VPN=2001:db8::/32",
    )
    cfg = env.cfg
    assert cfg.clients_enabled and cfg.client_pull_minutes == 10
    assert dict(cfg.client_names) == {MAC1: "Eric's (iPad)", MAC2: "nuc"}
    assert clients.network_of(cfg, "", "2001:db8::9") == "VPN"
    assert clients.network_of(cfg, "198.51.100.1") == ""


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"CLIENT_NAMES": "02:00:00:00:00:01=ok,secret-not-a-mac=x"}, "entry 2"),
        ({"CLIENT_NAMES": "02:00:00:00:00:01=a,02:00:00:00:00:01=b"}, "listed twice"),
        ({"CLIENT_NAMES": "02:00:00:00:00:01=[bold]x"}, "name must be"),
        ({"CLIENT_PULL_MINUTES": "21"}, "CLIENT_PULL_MINUTES"),
        ({"CLIENT_NETWORKS": "LAN=192.0.2.0/33"}, "invalid network"),
    ],
)
def test_client_config_errors(make_env, env: dict[str, str], message: str) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(config.ConfigError) as exc:
        make_env(**env)
    assert message in str(exc.value)
    assert "secret-not-a-mac" not in str(exc.value)  # entries are named, values never echoed


# ------------------------------------------------------------------- join


def test_join_cases(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 120
    env.acl_append(
        acl_line(T0, "one.example", MAC1)
        + acl_line(T0, "near.example", MAC2)
        + acl_line(T0, "far.example", MAC1)
        + acl_line(T0, "two.example", MAC1)
        + acl_line(T0, "two.example", MAC2)
    )
    env.append(
        block_line(T0, "one.example", port=1)
        + block_line(T0, "one.example", port=2)  # dnsmasq's second forward: deduped
        + block_line(T0 + 1, "near.example")  # ±1 s
        + block_line(T0 + 2, "far.example")  # 2 s: no match
        + block_line(T0, "two.example")  # two devices, same second
        + block_line(T0, "direct.example", client="192.0.2.99")  # queried Unbound directly
    )
    conn = env.conn()
    env.puller(conn).pull()
    got = {
        d: c
        for c, _n in store.top_clients(conn, 0, 100)
        for d, _ in store.client_domains(conn, c, 0, 100)
    }
    assert got == {
        "one.example": MAC1,
        "near.example": MAC2,
        "far.example": store.CLIENT_UNKNOWN,
        "two.example": store.CLIENT_SEVERAL,
        "direct.example": "192.0.2.99",
    }
    assert clients_of(conn)[MAC1] == 1  # the duplicate line counted once
    assert store.client_addresses(conn)[MAC1] == ("192.0.2.10", "")


def test_blocks_before_tracking_keep_loopback(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 600
    env.append(block_line(T0, "old.example"))  # before the oldest ACL line
    env.acl_append(acl_line(T0 + 300, "new.example", MAC1))
    env.append(block_line(T0 + 300, "new.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert clients_of(conn) == {"127.0.0.1": 1, MAC1: 1}
    assert clients.label(env.cfg, "127.0.0.1") == clients.BEFORE_LABEL


def test_live_events_get_clients(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 60
    env.acl_append(acl_line(T0, "live.example", MAC2))
    env.append(block_line(T0, "live.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert [r[4] for r in store.live(conn, 0)] == [MAC2]


# --------------------------------------------------------------- rotation


def test_poll_resumes_and_follows_rotation(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 60
    conn = env.conn()
    p = env.puller(conn)
    env.acl_append(acl_line(T0, "a.example"))
    assert p.pull_acl().rows == 1  # type: ignore[union-attr]
    env.acl_append(acl_line(T0 + 1, "b.example") + "partial line without newline")
    assert p.pull_acl().rows == 1  # type: ignore[union-attr]
    with env.acl.open("a") as fh:
        fh.write(" now done\n" + acl_line(T0 + 2, "c.example"))
    env.acl_rotate()  # the rest of the old file is only in .1 now
    env.acl_append(acl_line(T0 + 3, "d.example"))
    stats = p.pull_acl()
    assert stats is not None and not stats.gap
    assert stats.rows == 2 and stats.ignored == 1  # c + d; the completed partial line is not ACL
    domains = {r[0] for r in conn.execute("SELECT domain FROM acl_events")}
    assert domains == {"a.example", "b.example", "c.example", "d.example"}
    assert store.meta_get(conn, "acl_gaps") is None


def test_gap_when_rotated_past_dot_one(make_env, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 60
    conn = env.conn()
    p = env.puller(conn)
    env.acl_append(acl_line(T0, "a.example"))
    p.pull_acl()
    env.acl_append(acl_line(T0 + 1, "lost.example"))
    env.acl_rotate()
    env.acl_append(acl_line(T0 + 2, "b.example"))
    env.acl_rotate()  # the tracked file is .2 now (gzip on a real Firewalla)
    env.acl_append(acl_line(T0 + 3, "c.example"))
    with caplog.at_level(logging.WARNING):
        stats = p.pull_acl()
    assert stats is not None and stats.gap
    assert store.meta_get(conn, "acl_gaps") == "1"
    assert "rotated away" in caplog.text
    domains = {r[0] for r in conn.execute("SELECT domain FROM acl_events")}
    assert "lost.example" not in domains and {"b.example", "c.example"} <= domains


def test_missing_acl_log_never_fails_the_pull(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.acl.unlink()
    env.append(block_line(int(env.clock.now) - 10, "x.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert store.total(conn, 0) == 1
    assert (store.meta_get(conn, "acl_status") or "").startswith("error: acl:")


class NoAclRemote(Remote):
    """Fails the test if any ACL command is issued."""

    def acl_files(self):  # type: ignore[no-untyped-def]
        raise AssertionError("ACL log read with CLIENTS=off")

    def read_acl(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("ACL log read with CLIENTS=off")


def test_clients_off_reads_nothing(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.acl_append(acl_line(T0, "a.example"))
    env.append(block_line(T0, "a.example"))
    conn = env.conn()
    env.puller(conn, NoAclRemote(env.cfg, local_prefix())).pull()
    assert clients_of(conn) == {"127.0.0.1": 1}
    assert clients.label(env.cfg, "127.0.0.1") == "127.0.0.1"


# ------------------------------------------------- retention / forget-clients


def test_prune_and_forget(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.clock.now = T0 + 60
    env.acl_append(acl_line(T0, "a.example", MAC1) + acl_line(T0 + 30, "a.example", MAC2))
    env.append(block_line(T0, "a.example") + block_line(T0 + 30, "a.example"))
    conn = env.conn()
    env.puller(conn).pull()
    assert clients_of(conn) == {MAC1: 1, MAC2: 1}

    done = store.forget_clients(conn)
    assert done["clients"] == 2
    assert clients_of(conn) == {"127.0.0.1": 2}  # same minute bucket: rows merged, sum kept
    assert store.total(conn, 0) == 2
    assert conn.execute("SELECT COUNT(*) FROM acl_events").fetchone()[0] == 0

    store.acl_commit(conn, [store.AclRow(T0, "b.example", MAC1, "", "")], T0 + 60)
    # No Unbound pull since: the row may still be needed for blocks not yet pulled.
    deleted = store.prune(conn, cutoff=T0 + 1, now=T0 + 4 * 3600)
    assert deleted["clients"] == 1 and deleted["acl_events"] == 0
    store.meta_set(conn, ingested_through=T0 + 4 * 3600)  # a pull ran after the row
    deleted = store.prune(conn, cutoff=T0 + 1, now=T0 + 4 * 3600)
    assert deleted["acl_events"] == 1


# --------------------------------------------------------------- heartbeat


def test_heartbeat_covers_both_pulls(make_env, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", HEARTBEAT_MINUTES="15", PULL_STARTUP_DELAY="0")
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=threading.Event())
    d.tick()  # scheduled pull (reads the client log too)
    env.clock.now += 15 * 60
    with caplog.at_level(logging.INFO):
        d.tick()
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("heartbeat:"))
    assert "next scheduled pull" in line
    assert "client log read" in line and "(ok)" in line and "next in" in line


def test_acl_polled_between_pulls(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", CLIENT_PULL_MINUTES="5", PULL_STARTUP_DELAY="0")
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=env.clock, stop=threading.Event())
    d.tick()
    first = store.meta_get(conn, "acl_last")
    env.acl_append(acl_line(int(env.clock.now), "between.example"))
    env.clock.now += 5 * 60
    d.tick()  # no Unbound pull due (60 min), ACL poll due (5 min)
    assert store.meta_get(conn, "acl_last") != first
    assert conn.execute("SELECT COUNT(*) FROM pulls").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM acl_events").fetchone()[0] == 1


# ------------------------------------------------------------------ UI / API


def _seed(env) -> None:  # type: ignore[no-untyped-def]
    import time  # noqa: PLC0415

    now = int(time.time())
    env.clock.now = now
    env.acl_append(
        acl_line(now - 30, "ads.example.com", MAC1) + acl_line(now - 20, "t.example", MAC2)
    )
    env.append(block_line(now - 30, "ads.example.com") + block_line(now - 20, "t.example"))
    conn = env.conn()
    env.puller(conn).pull()
    conn.close()


async def test_clients_view_and_client_screen(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(
        CLIENTS="on", CLIENT_NAMES=f"{MAC1}=Eric's (iPad)", CLIENT_NETWORKS="LAN=192.0.2.0/24"
    )
    _seed(env)
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        table = app.query_one("#t-1h", DataTable)
        cells = {str(table.get_row_at(i)[1]) for i in range(table.row_count)}
        assert "Eric's (iPad) · LAN" in {c.replace("\n", " ") for c in cells}  # names wrap
        assert f"{MAC2} · LAN" in {c.replace("\n", "") for c in cells}
        table.focus()
        table.move_cursor(row=0)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ClientScreen)
        assert app.screen.query_one("#client-domains", DataTable).row_count == 1
        await pilot.press("escape")
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, LiveScreen)
        live = app.screen.query_one("#live-table", DataTable)
        assert "Eric's (iPad)" in {str(live.get_row_at(i)[4]) for i in range(live.row_count)}


async def test_clients_view_off_message(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _seed(env)
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert "CLIENTS=off" in str(app.query_one("#clients-msg", Static).render())


def test_api_and_health_lines(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on", CLIENT_NAMES=f"{MAC1}=nuc")
    _seed(env)
    reader = Reader(env.cfg)
    doc = summary(reader)
    first = doc["windows"][0]["clients"]
    assert {"client": MAC1, "name": "nuc", "count": 1} in first
    from blocktop.ui.app import client_lines  # noqa: PLC0415

    text = "\n".join(client_lines(reader, reader.status(), reader.now()))
    assert "Client log: ok" in text and "100.0% of blocks matched" in text
    reader.close()


def test_read_acl_refuses_a_rotated_inode(make_env, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    env = make_env(CLIENTS="on")
    env.acl_append(acl_line(T0, "a.example"))
    remote = Remote(env.cfg, local_prefix())
    cur, old = remote.acl_files()
    assert cur is not None and old is None and cur.size > 0
    with (tmp_path / "out").open("wb") as fh:
        remote.read_acl("", cur.inode, 0, cur.size, fh)
        with pytest.raises(RemoteError) as exc:
            remote.read_acl("", cur.inode + 1, 0, cur.size, fh)
    assert exc.value.kind == "moved"
    assert (tmp_path / "out").read_bytes() == env.acl.read_bytes()


async def test_drilldowns_stack_once_and_show_exit(make_env) -> None:  # type: ignore[no-untyped-def]
    from textual.widgets import Footer  # noqa: PLC0415

    from blocktop.ui.app import DrillScreen, HelpScreen  # noqa: PLC0415

    env = make_env(CLIENTS="on")
    _seed(env)
    app = BlocktopApp(env.cfg)

    def exit_shown() -> bool:
        return bool(app.screen.query(Footer)) and any(
            b.binding.description == "Exit" and b.binding.key.startswith("escape")
            for b in app.active_bindings.values()
        )

    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        app.push_screen(ClientScreen(app.reader, MAC1))
        await pilot.pause()
        assert exit_shown()
        app.screen.query_one("#client-domains", DataTable).focus()
        await pilot.press("enter")  # domain → drill-down: exactly one screen on top
        await pilot.pause()
        assert [type(s).__name__ for s in app.screen_stack] == [
            "Screen",
            "ClientScreen",
            "DrillScreen",
        ]
        assert isinstance(app.screen, DrillScreen) and exit_shown()
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ClientScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen) and exit_shown()
