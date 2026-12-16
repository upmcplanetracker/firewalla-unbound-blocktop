"""Log timestamps follow ``TZ``."""

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from blocktop.cli import _ZoneFormatter


def test_log_time_uses_tz() -> None:
    record = logging.makeLogRecord({"msg": "x", "created": 1797416101.0})
    fmt = _ZoneFormatter("%(asctime)s %(message)s", ZoneInfo("America/New_York"))
    assert fmt.format(record) == "2026-12-16T05:15:01-05:00 x"
