"""Dashboard time windows: retention clamping and coverage honesty."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HOUR = 3600
DAY = 86400

_CANDIDATES: tuple[tuple[str, str, int], ...] = (
    ("1h", "Last hour", HOUR),
    ("24h", "Last 24h", DAY),
    ("7d", "Last 7d", 7 * DAY),
    ("30d", "Last 30d", 30 * DAY),
)


@dataclass(frozen=True, slots=True)
class Window:
    """One dashboard column."""

    key: str
    title: str
    since: int
    footer: str  # "" when fully covered, else e.g. "partial: 9d, since Dec 6"


def human_span(seconds: int) -> str:
    """Compact duration: ``9d``, ``5h``, ``12m``."""
    if seconds >= DAY:
        return f"{seconds // DAY}d"
    if seconds >= HOUR:
        return f"{seconds // HOUR}h"
    return f"{max(seconds // 60, 0)}m"


def _calendar_week_start(now: int, tz: ZoneInfo) -> int:
    local = datetime.fromtimestamp(now, tz)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    # Re-localise to get the correct UTC offset across DST transitions.
    return int(monday.replace(tzinfo=None).replace(tzinfo=tz).timestamp())


def windows(
    now: int, days_keep: int, tz: ZoneInfo, oldest: int | None, week_mode: str = "rolling"
) -> list[Window]:
    """Windows that fit inside retention, each with a coverage footer."""
    out: list[Window] = []
    for key, default_title, seconds in _CANDIDATES:
        if seconds > days_keep * DAY:
            continue
        since, title = now - seconds, default_title
        if key == "7d" and week_mode == "calendar":
            since, title = _calendar_week_start(now, tz), "This week"
        footer = ""
        if oldest is None:
            footer = "no data yet"
        elif oldest > since:
            started = datetime.fromtimestamp(oldest, tz)
            footer = f"partial: {human_span(now - oldest)}, since {started:%b} {started.day}"
        out.append(Window(key=key, title=title, since=since, footer=footer))
    return out
