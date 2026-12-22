"""Cron expressions for ``update_dns.sh --install-cron``: validation and plain-English text.

The script owns the schedule (one entry in Firewalla's ``user_crontab``); blocktop only sets
or removes that entry. Only plain numeric 5-field expressions are accepted, and the minute
must be a single number, so a typo cannot make the box update every minute.
"""

from __future__ import annotations

import re

DEFAULT = "17 4 * * *"  # the script's own default
_ITEM = r"(?:(?:\*|\d+-\d+)(?:/\d+)?|\d+)"  # cron refuses a step after a single number
_FIELD = re.compile(rf"^{_ITEM}(?:,{_ITEM})*$")
_MINUTE = re.compile(r"^\d{1,2}$")
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_NAMES = ("minute", "hour", "day of month", "month", "day of week")
_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
PRESETS = (
    ("1", "Every day at 04:17", "17 4 * * *"),
    ("2", "Every Sunday at 04:17", "17 4 * * 0"),
    ("3", "Every 12 hours at :17", "17 */12 * * *"),
)


class ScheduleError(ValueError):
    """The expression cannot be used; the message is shown to the user."""


def normalize(expr: str) -> str:
    """Return ``expr`` with single spaces, or raise :class:`ScheduleError`."""
    fields = expr.split()
    if len(fields) != 5:
        raise ScheduleError("need 5 fields: minute hour day-of-month month day-of-week")
    for i, (f, (lo, hi), name) in enumerate(zip(fields, _RANGES, _NAMES, strict=True)):
        if not _FIELD.fullmatch(f):
            raise ScheduleError(f"{name}: only numbers, * , - / are allowed")
        if i == 0 and not _MINUTE.fullmatch(f):
            raise ScheduleError("minute: use one number (0-59), not a range or *")
        for n in (int(x) for x in re.findall(r"\d+", f.split("/")[0])):
            if not lo <= n <= hi:
                raise ScheduleError(f"{name}: {n} is outside {lo}-{hi}")
        for a, b in re.findall(r"(\d+)-(\d+)", f):
            if int(a) > int(b):
                raise ScheduleError(f"{name}: {a}-{b} runs backwards")
        for step in re.findall(r"/(\d+)", f):
            if int(step) < 1:
                raise ScheduleError(f"{name}: step must be 1 or more")
    return " ".join(fields)


def describe(expr: str) -> str:
    """``17 4 * * *`` → ``every day at 04:17``; anything unusual is shown as written."""
    try:
        m, h, dom, mon, dow = normalize(expr).split()
    except ScheduleError:
        return expr
    if mon == "*" and dom == "*":
        if h.isdigit():
            at = f"{int(h):02d}:{int(m):02d}"
            if dow == "*":
                return f"every day at {at}"
            if dow.isdigit():
                return f"every {_DAYS[int(dow)]} at {at}"
        if h == "*":
            return f"every hour at :{int(m):02d}"
        if (step := re.fullmatch(r"\*/(\d+)", h)) and dow == "*":
            return f"every {int(step[1])} hours at :{int(m):02d}"
    return expr
