"""Blocklist attribution against real firewalla-huge-blocklists (update_dns.sh) output."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from blocktop import store
from blocktop.lists import parse_list
from blocktop.remote import Remote, local_prefix
from tests.conftest import T0, block_line

LISTS = Path(__file__).parent / "fixtures" / "lists"
ACTIONS = frozenset({"always_null", "always_nxdomain", "always_refuse"})
DAY = 86400


def _install(env, variant: str) -> Path:  # type: ignore[no-untyped-def]
    d = Path(env.cfg.list_dir)
    for f in (LISTS / variant).glob("*.conf"):
        shutil.copy(f, d / f.name)
    (d / "p1-caddy.conf").write_text(
        'server:\n  local-zone: "p1.rickinmarks.com." redirect\n'
        '  local-data: "p1.rickinmarks.com. A 192.168.1.39"\n'
    )
    (d / "blocktop-logging.conf").write_text('server:\n    logfile: "/log/blocktop/blocks.log"\n')
    (d / "00-blocktop-allow.conf").write_text('server:\n    local-zone: "a.example." transparent\n')
    (d / ".hagezi_pro.conf.tmp.123").write_text('    local-zone: "tmp.example." always_null\n')
    return d


def _blocks(env) -> None:  # type: ignore[no-untyped-def]
    env.append(
        block_line(T0, "x.ads.example", zone="ads.example")
        + block_line(T0 + 1, "ads.example", port=2)
        + block_line(T0 + 2, "sub.tracker.example", zone="tracker.example")
        + block_line(T0 + 3, "mal.example")
        + block_line(T0 + 4, "shared.example")
        + block_line(T0 + 5, "own.unlisted.example", zone="unlisted.example")
    )


def test_parse_update_dns_output() -> None:
    lines = (LISTS / "dedupe" / "hagezi_pro.conf").read_text().splitlines()
    parsed = parse_list(lines, "hagezi_pro.conf", ACTIONS)
    assert parsed.name == "hagezi_pro" and parsed.generated and parsed.entries == 3
    assert parsed.source == "https://example.invalid/pro.txt"
    assert parsed.zones == {"ads.example", "tracker.example", "shared.example"}
    caddy = parse_list(['  local-zone: "p1.x." redirect'], "p1-caddy.conf", ACTIONS)
    assert not caddy.is_list
    plain = parse_list(['local-zone: "Bad.Example" always_nxdomain'], "mine.conf", ACTIONS)
    assert plain.is_list and plain.name == "mine" and plain.zones == {"bad.example"}


def test_attribution_dedupe(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _install(env, "dedupe")
    _blocks(env)
    conn = env.conn()
    env.puller(conn).pull()
    assert store.meta_get(conn, "lists_status") == "ok"
    names = [(r.name, r.zones) for r in store.lists_all(conn)]
    assert names == [("hagezi_pro", 3), ("oisd_big", 2)]  # caddy/logging/allow/tmp ignored
    top = {c.name: (c.blocks, c.domains, c.overlap) for c in store.lists_top(conn, 0)}
    assert top == {
        "hagezi_pro": (4, 4, 0),  # x.ads + ads + sub.tracker + shared
        "oisd_big": (1, 1, 0),
        store.UNLISTED: (1, 1, 0),
    }
    assert store.meta_get(conn, "list_dup_zones") == "0"
    assert store.zone_lists(conn, ["tracker.example", "nope.example"]) == {
        "tracker.example": [("hagezi_pro", True, False)],
        "nope.example": [],
    }
    assert store.owner_names(conn, ["mal.example", "own.unlisted.example"]) == {
        "mal.example": "oisd_big"
    }


def test_attribution_without_dedupe(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _install(env, "nodedupe")
    _blocks(env)
    conn = env.conn()
    env.puller(conn).pull()
    assert store.meta_get(conn, "list_dup_zones") == "1"  # shared.example
    top = {c.name: (c.blocks, c.overlap) for c in store.lists_top(conn, 0)}
    assert top["hagezi_pro"] == (3, 1)  # shared.example only as overlap …
    assert top["oisd_big"] == (2, 0)  # … oisd_big.conf sorts last: Unbound uses it
    assert store.zone_lists(conn, ["shared.example"])["shared.example"] == [
        ("oisd_big", True, False),
        ("hagezi_pro", False, False),
    ]


def test_upgrade_corrects_the_owner(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _install(env, "nodedupe")
    _blocks(env)
    conn = env.conn()
    env.puller(conn).pull()
    conn.execute("UPDATE zone_owner SET file='hagezi_pro.conf' WHERE zone='shared.example'")
    store.meta_set(conn, schema_version=8)
    conn.close()
    conn = env.conn()
    assert store.owner_names(conn, ["shared.example"]) == {"shared.example": "oisd_big"}


def test_history_attributed_once_indexed(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(LISTS_ENABLED="false")
    _install(env, "dedupe")
    _blocks(env)
    conn = env.conn()
    env.puller(conn).pull()
    assert store.lists_all(conn) == []
    env2 = type(env)(
        cfg=type(env.cfg)(**{**env.cfg.__dict__, "lists_enabled": True}),
        fw_dir=env.fw_dir,
        unbound_dir=env.unbound_dir,
        clock=env.clock,
    )
    env2.puller(conn).pull()
    assert {c.name: c.blocks for c in store.lists_top(conn, 0)}["hagezi_pro"] == 4


def test_unchanged_files_not_reread(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d = _install(env, "dedupe")
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    reads: list[str] = []
    orig = Remote.read_blocklist_file

    def spy(self: Remote, name: str, out) -> None:  # type: ignore[no-untyped-def]
        reads.append(name)
        orig(self, name, out)

    monkeypatch.setattr(Remote, "read_blocklist_file", spy)
    p.pull()
    assert reads == []
    (d / "oisd_big.conf").write_text(
        (d / "oisd_big.conf").read_text() + '    local-zone: "new.example." always_null\n'
    )
    p.pull()
    assert reads == ["oisd_big.conf"]
    assert {r.name: r.zones for r in store.lists_all(conn)}["oisd_big"] == 3


def test_removed_list_keeps_history_then_ages_out(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d = _install(env, "dedupe")
    _blocks(env)
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    (d / "oisd_big.conf").unlink()  # list disabled in blocklists.env
    env.clock.now = T0 + 120
    p.pull()
    by = {c.name: c for c in store.lists_top(conn, 0)}
    assert by["oisd_big"].removed and by["oisd_big"].blocks == 1
    assert [r.name for r in store.lists_all(conn) if r.removed] == ["oisd_big"]
    deleted = store.prune(conn, T0 + 121, T0 + 121)
    assert deleted["lists"] == 1 and deleted["list_zones"] == 2
    assert store.UNLISTED in {c.name for c in store.lists_top(conn, 0)}


def test_reappearing_file_is_current_again(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d = _install(env, "dedupe")
    conn = env.conn()
    p = env.puller(conn)
    p.pull()
    saved = (d / "oisd_big.conf").read_text()
    (d / "oisd_big.conf").unlink()
    p.pull()
    (d / "oisd_big.conf").write_text(saved)
    p.pull()
    assert all(r.removed is None for r in store.lists_all(conn))


def test_too_big_and_changed_mid_read(make_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env = make_env(LIST_MAX_MB="1")
    d = _install(env, "dedupe")
    (d / "huge.conf").write_bytes(b"#" * (1024 * 1024 + 1))
    orig = Remote.read_blocklist_file

    def short(self: Remote, name: str, out) -> None:  # type: ignore[no-untyped-def]
        orig(self, name, out)
        if name == "oisd_big.conf":
            out.truncate(10)  # file replaced while reading

    monkeypatch.setattr(Remote, "read_blocklist_file", short)
    conn = env.conn()
    env.puller(conn).pull()
    status = str(store.meta_get(conn, "lists_status"))
    assert "huge.conf" in status and "oisd_big.conf (changed while reading)" in status
    assert [r.name for r in store.lists_all(conn)] == ["hagezi_pro"]


def test_unsafe_names_from_find_are_ignored(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    d = _install(env, "dedupe")
    (d / "bad name.conf").write_text('local-zone: "x.example." always_null\n')
    (d / "$(id).conf").write_text('local-zone: "y.example." always_null\n')
    names = [f.name for f in Remote(env.cfg, local_prefix()).list_blocklist_files()]
    assert "bad name.conf" not in names and "$(id).conf" not in names
    assert ".hagezi_pro.conf.tmp.123" not in names


def test_v2_database_gets_domain_zones(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    _blocks(env)
    conn = env.conn()
    env.puller(conn).pull()
    conn.execute("UPDATE domains SET zone=''")
    conn.execute("UPDATE meta SET v='2' WHERE k='schema_version'")
    conn.close()
    conn = store.connect_rw(env.cfg.db_path)
    zone = conn.execute("SELECT zone FROM domains WHERE domain='x.ads.example'").fetchone()[0]
    assert zone == "ads.example"


@pytest.mark.parametrize("variant", ["dedupe", "nodedupe"])
def test_fixture_entries_header_matches(variant: str) -> None:
    for f in (LISTS / variant).glob("*.conf"):
        parsed = parse_list(f.read_text().splitlines(), f.name, ACTIONS)
        assert parsed.entries == len(parsed.zones)


def test_zone_changes_follow_newest_block(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.append(block_line(T0, "a.b.example", zone="b.example"))
    env.append(block_line(T0 + DAY, "a.b.example", zone="a.b.example"))
    env.clock.now = T0 + DAY + 60
    conn = env.conn()
    env.puller(conn).pull()
    assert conn.execute("SELECT zone FROM domains").fetchone()[0] == "a.b.example"


def test_list_log_says_added_then_updated(make_env, caplog) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    path = Path(env.cfg.list_dir) / "demo.conf"
    path.write_text('local-zone: "a.example." always_null\n')
    conn = env.conn()
    caplog.set_level("INFO", logger="blocktop.lists")
    env.puller(conn).pull()
    assert "new list added: demo (demo.conf): 1 zones" in caplog.text
    path.write_text('local-zone: "a.example." always_null\nlocal-zone: "b.example." always_null\n')
    env.puller(conn).pull()
    assert "list updated: demo (demo.conf): 2 zones (+1)" in caplog.text
