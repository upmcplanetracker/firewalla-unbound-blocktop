"""Cron expressions for the script's schedule."""

from __future__ import annotations

import pytest

from blocktop import schedule


@pytest.mark.parametrize(
    ("expr", "text"),
    [
        ("17 4 * * *", "every day at 04:17"),
        ("5 3 * * 0", "every Sunday at 03:05"),
        ("17 */12 * * *", "every 12 hours at :17"),
        ("30 * * * *", "every hour at :30"),
        ("0 4 1 * *", "0 4 1 * *"),
    ],
)
def test_describe(expr: str, text: str) -> None:
    assert schedule.describe(expr) == text


def test_normalize_collapses_spaces() -> None:
    assert schedule.normalize("  17   4 * *  * ") == "17 4 * * *"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "17 4 * *",
        "17 4 * * * *",
        "* * * * *",  # every minute
        "*/5 * * * *",
        "1-5 4 * * *",
        "60 4 * * *",
        "17 24 * * *",
        "17 4 0 * *",
        "17 4 * 13 *",
        "17 4 * * 8",
        "17 4 * * mon",
        "17 4 * * $(id)",
        "17 */0 * * *",
        "17 3/2 * * *",  # cron refuses a step after a single number, and with it the file
        "17 5-2 * * *",
        "17 4 * * *;reboot",
    ],
)
def test_bad_expressions_rejected(bad: str) -> None:
    with pytest.raises(schedule.ScheduleError):
        schedule.normalize(bad)
