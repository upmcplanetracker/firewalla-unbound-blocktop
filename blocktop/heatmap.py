"""Blocks per hour of the day: the grid behind the Hours view.

Pure arithmetic on quarter-hour counts, so it can be tested without a terminal. Days and hours
are local time. The hour that DST skips has no cell, and the one it repeats counts both.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from rich.text import Text

QUARTER = 900
HOURS = 24
LEVELS = 4  # shades, not counting "none"
GLYPHS = (" ", "░", "▒", "▓", "█")
# Dark to bright, readable with white text on both light and dark themes.
COLORS = ("", "#5f4a1e", "#94600f", "#bf4a17", "#d01c1c")


@dataclass(frozen=True, slots=True)
class Cell:
    """One hour. ``count`` is None if there is no data for it (yet)."""

    start: int  # epoch seconds
    end: int
    count: int | None


@dataclass(frozen=True, slots=True)
class Day:
    """One local day; a cell is None if DST skips that hour."""

    day: date
    cells: tuple[Cell | None, ...]

    @property
    def total(self) -> int:
        """Blocks of the whole day."""
        return sum(c.count or 0 for c in self.cells if c)


def first_midnight(now: int, days: int, tz: ZoneInfo) -> int:
    """Start (epoch seconds) of the oldest of ``days`` local days, today included."""
    today = datetime.fromtimestamp(now, tz).date()
    return _midnight(today - timedelta(days=days - 1), tz)


def _midnight(day: date, tz: ZoneInfo) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())


def build(
    quarters: Mapping[int, int], now: int, days: int, tz: ZoneInfo, data_from: int | None
) -> list[Day]:
    """The last ``days`` local days, newest first, without those before the history starts
    (``data_from``)."""
    today = datetime.fromtimestamp(now, tz).date()
    out = []
    for back in range(days):
        day = today - timedelta(days=back)
        slots: list[list[int]] = [[] for _ in range(HOURS)]
        for start in range(_midnight(day, tz), _midnight(day + timedelta(days=1), tz), QUARTER):
            slots[datetime.fromtimestamp(start, tz).hour].append(start)
        cells: list[Cell | None] = []
        for starts in slots:
            if not starts:
                cells.append(None)
                continue
            start, end = starts[0], starts[-1] + QUARTER
            known = data_from is not None and end > data_from and start <= now
            count = sum(quarters.get(s, 0) for s in starts) if known else None
            cells.append(Cell(start, end, count))
        if all(cell is None or cell.count is None for cell in cells):
            break
        out.append(Day(day, tuple(cells)))
    return out


def averages(days: Sequence[Day], now: int) -> list[float | None]:
    """Mean blocks per hour of the day, over finished hours that have data."""
    out: list[float | None] = []
    for hour in range(HOURS):
        counts = [
            c.count
            for day in days
            if (c := day.cells[hour]) is not None and c.count is not None and c.end <= now
        ]
        out.append(sum(counts) / len(counts) if counts else None)
    return out


def scale(days: Sequence[Day]) -> float:
    """The count that gets the brightest shade: the 95th percentile, so that one burst does not
    make every other hour look the same."""
    counts = sorted(c.count for day in days for c in day.cells if c and c.count)
    return counts[max(0, (len(counts) * 95 + 99) // 100 - 1)] if counts else 0


def level(count: float | None, top: float) -> int:
    """Shade 0 (none) to :data:`LEVELS`."""
    if not count or top <= 0:
        return 0
    return min(LEVELS, int(LEVELS * count / top - 1e-9) + 1)


def compact(count: float) -> str:
    """At most four characters: ``7``, ``950``, ``1.2k``, ``34k``, ``5M``."""
    n = round(count)
    if n < 1000:
        return str(n)
    for unit, size in (("k", 1000), ("M", 1_000_000)):
        value = n / size
        if value < 9.95:
            return f"{value:.1f}{unit}"
        if value < 999.5:
            return f"{value:.0f}{unit}"
    return ">1G"


def cell_text(count: float | None, top: float, *, numbers: bool) -> Text:
    """One cell: the number on its shade (4 wide), or only the shade (2 wide)."""
    shade = level(count, top)
    if numbers:
        label = "·" if count is None else compact(count) if count else "0"
        return Text(f"{label:>4}", style=f"white on {COLORS[shade]}" if shade else "dim")
    if count is None:
        return Text("· ", style="dim")
    return Text(GLYPHS[shade] * 2, style=COLORS[shade])


def strip(days: Sequence[Day]) -> Text:
    """The grid as plain lines, for one device: a line per day, two characters per hour."""
    top = scale(days)
    text = Text("       " + "".join(f"{h:<4}" for h in range(0, HOURS, 2)), style="dim")
    for day in days:
        text.append(f"\n{day.day:%a %d} ", style="dim")
        for cell in day.cells:
            text.append_text(cell_text(cell.count if cell else None, top, numbers=False))
        text.append(f" {day.total:,}")
    return text
