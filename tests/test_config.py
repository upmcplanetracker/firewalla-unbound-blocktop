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
    assert (cfg.web_enabled, cfg.web_host, cfg.web_port) == (False, "127.0.0.1", 8080)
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
