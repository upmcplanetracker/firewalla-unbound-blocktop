"""Parser for Unbound ``log-local-actions`` lines (``log-time-ascii: no``).

Verified format (Unbound 1.26.1 on Firewalla, see tests/fixtures)::

    [1797353713] unbound[2144510:0] info: rlcdn.com. always_null 127.0.0.1@7643 id.rlcdn.com. A IN

    fields: [epoch UTC] unbound[pid:thread] info: <zone> <action> <client>@<port>
            <qname> <qtype> <class>

Every other Unbound line (startup notices, keytag queries, warnings) shares the
``[epoch] unbound[pid:tid]`` prefix and is classified as *ignored*. Lines without
that prefix are *errors* (garbage / truncated) and are counted, never raised.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum

_PREFIX = re.compile(r"^\[(?P<ts>\d{9,11})\] unbound\[\d+:\d+\] ")
_LOCAL_ACTION = re.compile(
    r"info: (?P<zone>\S+) (?P<action>[a-z_]+) (?P<client>\S+)@\d+ "
    r"(?P<qname>\S+) (?P<qtype>[A-Za-z0-9]+) (?P<qclass>[A-Za-z0-9]+)$"
)


class Kind(Enum):
    """Classification of a single log line."""

    BLOCK = "block"
    IGNORED = "ignored"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Event:
    """One blocked query."""

    ts: int
    domain: str
    zone: str
    action: str
    client: str
    qtype: str

    @property
    def bucket(self) -> int:
        """Minute bucket (epoch seconds, floored to the minute)."""
        return self.ts - self.ts % 60


def _norm(name: str) -> str:
    """Lower-case a DNS name and drop the trailing root dot (keeps bare ``.``)."""
    name = name.lower()
    return name[:-1] if len(name) > 1 and name.endswith(".") else name


def parse_line(line: str, block_actions: frozenset[str]) -> tuple[Kind, Event | None]:
    """Classify ``line``; return an :class:`Event` only for block actions."""
    line = line.rstrip("\r\n")
    prefix = _PREFIX.match(line)
    if prefix is None:
        return Kind.ERROR, None
    body = _LOCAL_ACTION.match(line, prefix.end())
    if body is None:
        return Kind.IGNORED, None
    action = body["action"]
    if action not in block_actions:
        return Kind.IGNORED, None
    return Kind.BLOCK, Event(
        ts=int(prefix["ts"]),
        domain=_norm(body["qname"]),
        zone=_norm(body["zone"]),
        action=action,
        client=body["client"],
        qtype=body["qtype"].upper(),
    )


class Deduper:
    """Drops repeats of the same (domain, qtype, client) within ``window`` seconds.

    Firewalla's dnsmasq forwards each client query to Unbound twice, producing
    two identical log lines with different source ports in the same second.
    The window is measured from the last *counted* event, so a steady stream of
    real repeats is still counted once per window. ``window=0`` disables it.
    """

    _PRUNE_AT = 50_000

    def __init__(self, window: int) -> None:
        self.window = window
        self._last: dict[tuple[str, str, str], int] = {}
        # Previous values of keys changed since begin(); None while not journaling.
        self._journal: dict[tuple[str, str, str], int | None] | None = None
        self._newest = 0

    def begin(self) -> None:
        """Start journaling: :meth:`rollback` then undoes every :meth:`keep` until
        :meth:`commit`. Used so a chunk whose DB commit fails is not remembered as seen."""
        self._journal = {}

    def commit(self) -> None:
        """Keep the journaled changes (the chunk was stored)."""
        self._journal = None
        self._prune()

    def rollback(self) -> None:
        """Forget every change since :meth:`begin` (the chunk was not stored)."""
        for key, old in (self._journal or {}).items():
            if old is None:
                self._last.pop(key, None)
            else:
                self._last[key] = old
        self._journal = None

    def _prune(self) -> None:
        if len(self._last) > self._PRUNE_AT:
            horizon = self._newest - self.window
            self._last = {k: v for k, v in self._last.items() if v >= horizon}

    def keep(self, ev: Event) -> bool:
        """Return ``True`` if ``ev`` should be counted."""
        if self.window <= 0:
            return True
        key = (ev.domain, ev.qtype, ev.client)
        last = self._last.get(key)
        if last is not None and 0 <= ev.ts - last <= self.window:
            return False
        if self._journal is not None:
            self._journal.setdefault(key, last)
        self._last[key] = ev.ts
        self._newest = max(self._newest, ev.ts)
        if self._journal is None:
            self._prune()
        return True


@dataclass(slots=True)
class ParseResult:
    """Outcome of parsing one chunk of complete lines."""

    events: list[Event]
    lines: int = 0
    blocks: int = 0
    duplicates: int = 0
    ignored: int = 0
    too_old: int = 0
    future: int = 0  # ahead of the local clock by more than the allowed skew
    errors: int = 0
    error_samples: list[str] | None = None
    # Every in-retention block line per minute bucket, duplicates included. Unbound's
    # query counter sees dnsmasq's double-forwarding too, so raw ÷ queries is the
    # block ratio whatever the duplication factor is.
    raw_buckets: Counter[int] = field(default_factory=Counter)


def parse_chunk(
    data: bytes,
    block_actions: frozenset[str],
    deduper: Deduper,
    cutoff_ts: int,
    max_error_samples: int = 5,
    *,
    max_ts: int | None = None,
    client_of: Callable[[Event], str] | None = None,
) -> ParseResult:
    """Parse a buffer of complete ``\\n``-terminated lines.

    Events older than ``cutoff_ts`` (retention) and newer than ``max_ts`` (a Firewalla
    clock far ahead of ours) are dropped and counted in ``too_old`` / ``future``. Bytes
    that are not valid UTF-8 are replaced rather than raising. ``client_of`` replaces an
    event's client *before* deduplication, so two devices are never merged into one.
    """
    result = ParseResult(events=[], error_samples=[])
    samples = result.error_samples
    assert samples is not None  # noqa: S101 - narrowing for mypy
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if not raw:
            continue
        result.lines += 1
        kind, ev = parse_line(raw, block_actions)
        if kind is Kind.ERROR:
            result.errors += 1
            if len(samples) < max_error_samples:
                samples.append(raw[:200])
            continue
        if kind is Kind.IGNORED or ev is None:
            result.ignored += 1
            continue
        if ev.ts < cutoff_ts:
            result.too_old += 1
            continue
        if max_ts is not None and ev.ts > max_ts:
            result.future += 1
            continue
        result.raw_buckets[ev.bucket] += 1
        if client_of is not None:
            ev = replace(ev, client=client_of(ev))
        if not deduper.keep(ev):
            result.duplicates += 1
            continue
        result.blocks += 1
        result.events.append(ev)
    return result
