"""Environment validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from blocktop.config import ConfigError, load


def base(tmp_path: Path) -> dict[str, str]:
    key = tmp_path / "k"
    key.write_text("x")
    kh = tmp_path / "kh"
    kh.write_text("x")
    return {"FW_HOST": "192.168.1.1", "FW_SSH_KEY": str(key), "FW_KNOWN_HOSTS": str(kh)}


def test_defaults(tmp_path: Path) -> None:
    cfg = load(base(tmp_path))
    assert cfg.days_keep_data == 30
    assert cfg.pull_interval_minutes == 60
    assert cfg.remote_log_path == "/log/blocktop/blocks.log"
    assert cfg.fw_unbound_dir == "/home/pi/.firewalla/run/unbound"
    assert cfg.dedup_seconds == 1
    assert (cfg.web_enabled, cfg.web_hosts, cfg.web_port) == (
        False,
        ("127.0.0.1", "::1"),
        8080,
    )
    assert cfg.live_poll_seconds == 10 and cfg.live_follow_max_minutes == 15


def test_all_errors_reported_without_values(tmp_path: Path) -> None:
    env = {
        "FW_SSH_KEY": str(tmp_path / "missing"),
        "FW_KNOWN_HOSTS": str(tmp_path / "missing2"),
        "DAYS_KEEP_DATA": "0",
        "TZ": "Mars/Olympus",
        "FW_LOG_DIR": "/log/$(reboot)",
        "LIVE_POLL_SECONDS": "1",
        "WEB_BIND": "nope",
        "WEB_ENABLED": "maybe",
    }
    with pytest.raises(ConfigError) as exc:
        load(env)
    msg = str(exc.value)
    for name in (
        "FW_HOST",
        "FW_SSH_KEY",
        "FW_KNOWN_HOSTS",
        "DAYS_KEEP_DATA",
        "TZ",
        "FW_LOG_DIR",
        "LIVE_POLL_SECONDS",
        "WEB_BIND",
        "WEB_ENABLED",
    ):
        assert name in msg
    assert "reboot" not in msg  # values never echoed


def test_file_indirection(tmp_path: Path) -> None:
    env = base(tmp_path)
    host_file = tmp_path / "host"
    host_file.write_text("fw.lan\n")
    del env["FW_HOST"]
    env["FW_HOST_FILE"] = str(host_file)
    assert load(env).fw_host == "fw.lan"


def test_ui_does_not_need_ssh_material() -> None:
    cfg = load({}, require_ssh=False)
    assert cfg.top_n == 20


@pytest.mark.parametrize(
    ("bind", "hosts", "port"),
    [
        ("*:9000", ("0.0.0.0", "::"), 9000),
        ("dual:9000", ("0.0.0.0", "::"), 9000),
        ("localhost:8081", ("127.0.0.1", "::1"), 8081),
        ("[::1]:8080", ("::1",), 8080),
        ("192.168.1.5:80", ("192.168.1.5",), 80),
    ],
)
def test_web_bind_families(tmp_path: Path, bind: str, hosts: tuple[str, ...], port: int) -> None:
    cfg = load({**base(tmp_path), "WEB_BIND": bind})
    assert (cfg.web_hosts, cfg.web_port, cfg.web_bind) == (hosts, port, bind)


@pytest.mark.parametrize("bind", ["example.com:80", "*", "*:0", "*:99999"])
def test_web_bind_rejects(tmp_path: Path, bind: str) -> None:
    with pytest.raises(ConfigError, match="WEB_BIND"):
        load({**base(tmp_path), "WEB_BIND": bind})


@pytest.mark.parametrize("word", ["on", "ON", "true", "True", "yes", "y", "1", "enable", "Enabled"])
def test_on_words(tmp_path: Path, word: str) -> None:
    cfg = load({**base(tmp_path), "WEB_ENABLED": word, "CLIENTS": word})
    assert cfg.web_enabled and cfg.clients_enabled


@pytest.mark.parametrize("word", ["off", "OFF", "false", "no", "n", "0", "disable", "Disabled"])
def test_off_words(tmp_path: Path, word: str) -> None:
    cfg = load(
        {
            **base(tmp_path),
            "LISTS_ENABLED": word,
            "REMOTE_DELETE": word,
            "LOOKUP_URL": word,
            "HEARTBEAT_MINUTES": word,
            "DEDUP_SECONDS": word,
        }
    )
    assert not cfg.lists_enabled and not cfg.remote_delete
    assert cfg.lookup_url == ""
    assert cfg.heartbeat_minutes == 0 and cfg.dedup_seconds == 0


def test_bad_on_off_lists_the_spellings(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load({**base(tmp_path), "WEB_ENABLED": "maybe", "HEARTBEAT_MINUTES": "on"})
    text = str(exc.value)
    assert "WEB_ENABLED: must be on or off (also true/false" in text
    assert "HEARTBEAT_MINUTES: must be an integer" in text  # "on" has no number to mean
    assert "maybe" not in text


def test_web_allowed_hosts(tmp_path: Path) -> None:
    cfg = load({**base(tmp_path), "WEB_ALLOWED_HOSTS": "UI.example, *.p1.example,"})
    assert cfg.web_allowed_hosts == ("ui.example", "*.p1.example")
    assert load({**base(tmp_path), "WEB_ALLOWED_HOSTS": ""}).web_allowed_hosts == ()
    assert load({**base(tmp_path), "WEB_ALLOWED_HOSTS": "*"}).web_allowed_hosts == ("*",)


@pytest.mark.parametrize(
    "value", ["http://ui.example", "ui.example:8084", "a b", "*.", "ui.example.", "a.*.b"]
)
def test_web_allowed_hosts_rejects(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="WEB_ALLOWED_HOSTS"):
        load({**base(tmp_path), "WEB_ALLOWED_HOSTS": value})


def _uncommented_example() -> dict[str, str]:
    """``.env.example`` as Podman reads it, with every commented-out setting turned on."""
    text = (Path(__file__).parents[1] / ".env.example").read_text(encoding="utf-8")
    env = {}
    for line in text.splitlines():
        name, sep, value = line.removeprefix("# ").partition("=")
        if sep and name.replace("_", "").isalnum() and name.isupper():
            env[name] = value  # no quotes, no comments removed: that is what --env-file does
    return env


def test_every_setting_in_the_example_loads_as_podman_reads_it(tmp_path: Path) -> None:
    env = {k: v for k, v in _uncommented_example().items() if not k.endswith("_FILE")}
    assert {"LIST_MANAGE_WEB", "NOTIFY_LISTS", "WEB_MAX_SESSIONS"} <= env.keys()
    cfg = load(env | base(tmp_path))
    assert (cfg.list_manage_web, cfg.notify_lists, cfg.client_names_firewalla) == (
        False,
        True,
        True,
    )


def test_a_comment_behind_a_value_is_named_in_the_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"LIST_MANAGE: .*comment after it"):
        load(base(tmp_path) | {"LIST_MANAGE": "off   # not now"})
