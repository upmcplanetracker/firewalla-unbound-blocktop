"""Allow helper: copy-ready commands, and the guard against unsafe names from the log."""

from __future__ import annotations

import subprocess

import pytest

from blocktop import store
from blocktop.allow import allow_commands, is_safe_domain, parse_allow_file


@pytest.mark.parametrize(
    "name",
    ["id.rlcdn.com", "_dmarc.example.org", "a-b.c_d.example", "xn--bcher-kva.example"],
)
def test_safe_names(name: str) -> None:
    assert is_safe_domain(name)


@pytest.mark.parametrize(
    "name",
    ["", "a b.example", "x';rm -rf ~;'.example", "$(id).example", "a..b", "a/b", "é.example"],
)
def test_unsafe_names(name: str) -> None:
    assert not is_safe_domain(name)


def test_commands(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    assert allow_commands(env.cfg, "bad;name") is None
    cmds = allow_commands(env.cfg, "ID.rlcdn.com.")
    assert cmds is not None
    now, _persistent = cmds
    u = env.cfg.fw_unbound_dir
    assert now == (
        f"LD_LIBRARY_PATH={u} {u}/unbound-control -c {u}/unbound.conf "
        "local_zone id.rlcdn.com. transparent"
    )
    assert env.cfg.allow_file.endswith("/00-blocktop-allow.conf")


def test_persistent_command_is_idempotent(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow = tmp_path / "00-allow.conf"
    env = make_env(ALLOW_FILE=str(allow))
    for name in ("a.example", "a.example", "b.example"):
        cmds = allow_commands(env.cfg, name)
        assert cmds is not None
        subprocess.run(["bash", "-c", cmds[1]], check=True)
    assert allow.read_text() == (
        'server:\n    local-zone: "a.example." transparent\n'
        '    local-zone: "b.example." transparent\n'
    )


def test_parse_allow_file() -> None:
    text = (
        "server:\n"
        '    local-zone: "a.example." transparent\n'
        "    local-zone: B.example always_transparent  # comment\n"
        '    local-zone: "c.example." always_null\n'
        '    local-zone: "a.example." transparent\n'
        '# local-zone: "d.example." transparent\n'
    )
    assert parse_allow_file(text) == ["a.example", "b.example"]


def test_pull_reads_allow_file(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow = tmp_path / "00-allow.conf"
    env = make_env(ALLOW_FILE=str(allow))
    conn = env.conn()
    env.puller(conn).pull()
    assert store.meta_get(conn, "allow_list") == "[]"  # missing file = nothing allowed
    allow.write_text('server:\n    local-zone: "x.example." transparent\n')
    env.puller(conn).pull()
    assert store.meta_get(conn, "allow_list") == '["x.example"]'
    assert store.meta_get(conn, "allow_status") == "ok"
