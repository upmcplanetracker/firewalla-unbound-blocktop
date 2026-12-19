"""State of one list-update run, built from the script's ``##PROGRESS`` events.

Pure data, no UI: the run screen renders it and the tests drive it with recorded events.

Event shape (update_dns.sh v3.2.0): every event has ``phase`` and, except the last, ``state``
(``start`` | ``done`` | ``failed`` | ``skipped`` | ``item``). Fetch events for one list also
carry ``list``, ``i``, ``n`` and, when finished, ``domains`` and ``prev``. The final
``{"phase": "done", "exit": N, "outcome": …, "changed": N}`` closes the run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PHASES = ("lock", "recover", "fetch", "build", "plan", "test", "install", "restart", "verify")
LABELS = {
    "lock": "Lock",
    "recover": "Recover",
    "fetch": "Download",
    "build": "Convert",
    "plan": "Plan",
    "test": "Test",
    "install": "Install",
    "restart": "Restart",
    "verify": "Verify",
    "rollback": "Rollback",
}
# Share of the progress bar per phase (fetch is split by lists done). Sums to 100.
WEIGHTS = {
    "lock": 1, "recover": 1, "fetch": 55, "build": 12, "plan": 3,
    "test": 10, "install": 8, "restart": 6, "verify": 4,
}  # fmt: skip
STALL_NOTICE = 20  # seconds without any event before saying so
STALL_WARN = 60
# Outcomes that mean the new lists are live (or nothing needed changing).
GOOD_OUTCOMES = frozenset({"updated", "unchanged", "dry_run", "ok"})


def _int(v: object, default: int = 0) -> int:
    """``v`` as an int; anything else (null, text, a newer script's odd value) is ``default``."""
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    try:
        return int(str(v))
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class Preview:
    """What a finished run (usually a dry run) would change, from its progress events."""

    grew: int
    shrank: int
    same: int
    failed: int
    net: int
    installs: int
    removes: int
    big: tuple[tuple[str, int, int], ...]  # (list, before, after), moves of 10% or more


BIG_MOVE = 0.10


@dataclass(slots=True)
class PhaseRun:
    """One phase of the run."""

    state: str = "pending"  # pending | active | done | failed | skipped
    started: int | None = None
    ended: int | None = None

    def elapsed(self, now: int) -> int | None:
        """Seconds spent in the phase so far (or in total once it ended)."""
        if self.started is None:
            return None
        return max(0, (self.ended if self.ended is not None else now) - self.started)


@dataclass(slots=True)
class ListRun:
    """One list's download."""

    name: str
    i: int = 0
    state: str = "waiting"  # waiting | start | ok | kept | failed | skipped
    domains: int | None = None
    prev: int | None = None
    started: int | None = None
    ended: int | None = None

    @property
    def delta(self) -> int | None:
        """Domains gained (+) or lost (-) against the previous run."""
        if self.domains is None or self.prev is None:
            return None
        return self.domains - self.prev


@dataclass(slots=True)
class RunModel:
    """Fold progress events into what the run screen shows."""

    phases: dict[str, PhaseRun] = field(
        default_factory=lambda: {p: PhaseRun() for p in (*PHASES, "rollback")}
    )
    lists: dict[str, ListRun] = field(default_factory=dict)
    items: list[tuple[str, str]] = field(default_factory=list)  # (action, file)
    changes: int = 0
    removes: int = 0
    legacy: int = 0
    n_lists: int = 0
    exit: int | None = None
    outcome: str = ""
    changed: int = 0
    started: int | None = None
    last_event: int | None = None
    ended: int | None = None

    def expect(self, names: list[str]) -> None:
        """Pre-fill the list rows (in file order) so the table is complete from the start."""
        for i, name in enumerate(names, 1):
            self.lists.setdefault(name, ListRun(name, i))
        self.n_lists = max(self.n_lists, len(names))

    @property
    def finished(self) -> bool:
        """The final ``done`` event has arrived."""
        return self.exit is not None

    @property
    def current(self) -> str | None:
        """The phase that is running now."""
        return next((p for p, r in self.phases.items() if r.state == "active"), None)

    @property
    def ok(self) -> bool:
        """Finished, and the outcome is one of the good ones."""
        return self.finished and self.outcome in GOOD_OUTCOMES

    def feed(self, ts: int, ev: dict[str, Any]) -> None:
        """Apply one event."""
        self.started = self.started if self.started is not None else ts
        self.last_event = ts
        phase, state = str(ev.get("phase", "")), str(ev.get("state", ""))
        if phase == "done":
            self.exit = _int(ev.get("exit"))
            self.outcome = str(ev.get("outcome", ""))
            self.changed = _int(ev.get("changed"))
            self.ended = ts
            return
        run = self.phases.get(phase)
        if run is None:
            return
        if phase == "fetch" and "list" in ev:
            self._fetch_list(ts, ev, state)
            return
        if phase == "fetch" and "n" in ev:
            self.n_lists = max(self.n_lists, _int(ev["n"]))
        if phase == "plan" and state == "item":
            self.items.append((str(ev.get("action", "")), str(ev.get("file", ""))))
            return
        if phase == "plan" and state == "done":
            self.changes = _int(ev.get("changes"))
            self.removes = _int(ev.get("removes"))
            self.legacy = _int(ev.get("legacy"))
        self._set_phase(run, ts, state)

    @staticmethod
    def _set_phase(run: PhaseRun, ts: int, state: str) -> None:
        if state == "start":
            run.state, run.started = "active", run.started if run.started is not None else ts
        elif state in ("done", "failed", "skipped"):
            run.state, run.ended = state, ts
            if run.started is None:
                run.started = ts

    def _fetch_list(self, ts: int, ev: dict[str, Any], state: str) -> None:
        name = str(ev["list"])
        row = self.lists.setdefault(name, ListRun(name, _int(ev.get("i"), len(self.lists) + 1)))
        row.i = _int(ev.get("i"), row.i)
        self.n_lists = max(self.n_lists, _int(ev.get("n")))
        fetch = self.phases["fetch"]
        if fetch.state == "pending":
            self._set_phase(fetch, ts, "start")
        row.state = state
        if state == "start":
            row.started = ts
        else:
            row.ended = ts
            row.domains = ev["domains"] if isinstance(ev.get("domains"), int) else row.domains
            row.prev = ev["prev"] if isinstance(ev.get("prev"), int) else row.prev

    # ------------------------------------------------------------ derived

    @property
    def lists_done(self) -> int:
        """Lists whose download has ended (any way)."""
        return sum(1 for r in self.lists.values() if r.state not in ("waiting", "start"))

    def fraction(self) -> float:
        """0..1 progress for the overall bar."""
        if self.finished:
            return 1.0
        total = float(sum(WEIGHTS.values()))
        got = 0.0
        for phase, weight in WEIGHTS.items():
            run = self.phases[phase]
            if run.state in ("done", "skipped"):
                got += weight
            elif phase == "fetch" and run.state == "active" and self.n_lists:
                got += weight * min(1.0, self.lists_done / self.n_lists)
        return min(0.99, got / total)

    def preview(self) -> Preview:
        """Summarise per-list zone changes and the planned file changes."""
        grew = shrank = same = failed = net = 0
        big: list[tuple[str, int, int]] = []
        for r in self.lists.values():
            if r.state in ("failed", "kept"):
                failed += 1
                continue
            d = r.delta
            if d is None:
                continue
            net += d
            if d > 0:
                grew += 1
            elif d < 0:
                shrank += 1
            else:
                same += 1
            if r.prev and abs(d) / r.prev >= BIG_MOVE and r.domains is not None:
                big.append((r.name, r.prev, r.domains))
        big.sort(key=lambda t: -abs(t[2] - t[1]))
        installs = sum(1 for a, _f in self.items if a in ("add", "update"))
        removes = sum(1 for a, _f in self.items if a == "remove")
        return Preview(grew, shrank, same, failed, net, installs, removes, tuple(big[:5]))

    def stalled_for(self, now: int) -> int:
        """Seconds since the last event while the run is still going (0 once finished)."""
        if self.finished or self.last_event is None:
            return 0
        return max(0, now - self.last_event)

    def impact(self) -> str:
        """A banner for the phases that touch live DNS, else empty."""
        cur = self.current
        if cur == "restart":
            return "Unbound is restarting: DNS may pause for a few seconds"
        if cur == "verify":
            return "Verifying Unbound answers: the script rolls back if it does not"
        if cur == "rollback" or self.phases["rollback"].state in ("active", "done"):
            return "Rolling back to the previous lists"
        if cur == "install":
            return "Installing new list files"
        return ""
