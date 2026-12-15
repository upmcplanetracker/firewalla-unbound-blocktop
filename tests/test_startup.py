"""Startup summary and web-bind planning."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from blocktop import startup
from blocktop.config import load
from tests.test_config import base


def test_summary_lists_every_variable_with_source(tmp_path: Path) -> None:
    cfg = load({**base(tmp_path), "TOP_N": "30", "WEB_ENABLED": "false"})
    text = "\n".join(startup.summary_lines(cfg))
    assert "  * TOP_N=30" in text
    assert "    DAYS_KEEP_DATA=30" in text  # default: no star
    assert "arch=" in text
    assert "web: disabled" in text


def test_summary_web_enabled_shows_binds(tmp_path: Path) -> None:
    cfg = load({**base(tmp_path), "WEB_ENABLED": "true", "WEB_BIND": "*:8080"})
    plan = [startup.Bind("0.0.0.0", True), startup.Bind("::", False, "no ipv6")]
    text = "\n".join(startup.summary_lines(cfg, plan))
    assert "WEB_BIND=*:8080 -> port 8080" in text
    assert "IPv4: http://0.0.0.0:8080 listening" in text
    assert "IPv6: http://[::]:8080 SKIPPED (no ipv6)" in text


def test_secret_like_values_are_masked_and_file_values_hidden(tmp_path: Path) -> None:
    secret = tmp_path / "s"
    secret.write_text("hunter2")
    cfg = load({**base(tmp_path), "FW_HOST_FILE": str(secret), "SOURCE_NAME": "x"})
    text = "\n".join(startup.summary_lines(cfg))
    assert "hunter2" not in text
    assert "  f FW_HOST=(read from file)" in text


def test_report_fails_fast_when_single_address_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load({**base(tmp_path), "WEB_ENABLED": "true", "WEB_BIND": "[::1]:8080"})
    monkeypatch.setattr(startup, "_probe", lambda h: startup.Bind(h, False, "nope"))
    assert startup.report(cfg, logging.getLogger("t")) == 2


def test_report_dual_stack_tolerates_missing_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load({**base(tmp_path), "WEB_ENABLED": "true", "WEB_BIND": "*:8080"})
    monkeypatch.setattr(startup, "_probe", lambda h: startup.Bind(h, ":" not in h, "no v6"))
    assert startup.report(cfg, logging.getLogger("t")) is None
    assert startup.usable_hosts(cfg)[0] == ["0.0.0.0"]
