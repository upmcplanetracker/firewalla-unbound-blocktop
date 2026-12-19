"""RunModel folds real-shape progress events into screen state."""

from __future__ import annotations

from blocktop.runmodel import RunModel


def feed(m: RunModel, *events: tuple[int, dict]) -> None:  # type: ignore[type-arg]
    for ts, ev in events:
        m.feed(ts, ev)


FULL = [
    (100, {"phase": "lock", "state": "start"}),
    (100, {"phase": "lock", "state": "done"}),
    (101, {"phase": "recover", "state": "start"}),
    (101, {"phase": "recover", "state": "done"}),
    (102, {"phase": "fetch", "state": "start", "n": 2}),
    (102, {"phase": "fetch", "list": "a", "i": 1, "n": 2, "state": "start"}),
    (110, {"phase": "fetch", "list": "a", "i": 1, "n": 2, "state": "ok", "domains": 120, "prev": 100}),  # noqa: E501
    (110, {"phase": "fetch", "list": "b", "i": 2, "n": 2, "state": "start"}),
    (115, {"phase": "fetch", "list": "b", "i": 2, "n": 2, "state": "kept", "domains": 50, "prev": 50}),  # noqa: E501
    (115, {"phase": "fetch", "state": "done"}),
    (116, {"phase": "build", "state": "start"}),
    (120, {"phase": "build", "state": "done"}),
    (120, {"phase": "plan", "state": "done", "changes": 2, "removes": 1, "legacy": 0}),
    (120, {"phase": "plan", "state": "item", "action": "update", "file": "a.conf"}),
    (120, {"phase": "plan", "state": "item", "action": "remove", "file": "old.conf"}),
    (121, {"phase": "test", "state": "start"}),
    (130, {"phase": "test", "state": "done"}),
    (130, {"phase": "install", "state": "start"}),
    (131, {"phase": "install", "state": "done"}),
    (131, {"phase": "restart", "state": "start"}),
    (140, {"phase": "restart", "state": "done"}),
    (140, {"phase": "verify", "state": "start"}),
    (142, {"phase": "verify", "state": "done"}),
    (142, {"phase": "done", "exit": 0, "outcome": "updated", "changed": 2}),
]  # fmt: skip


def test_full_run() -> None:
    m = RunModel()
    m.expect(["a", "b"])
    feed(m, *FULL)
    assert m.finished and m.ok and m.outcome == "updated" and m.changed == 2
    assert [(r.name, r.state, r.delta) for r in m.lists.values()] == [
        ("a", "ok", 20),
        ("b", "kept", 0),
    ]
    assert (m.changes, m.removes) == (2, 1) and m.items[1] == ("remove", "old.conf")
    assert m.phases["fetch"].elapsed(999) == 13 and m.fraction() == 1.0
    assert m.current is None and m.impact() == ""


def test_progress_fraction_moves_with_lists() -> None:
    m = RunModel()
    m.expect(["a", "b"])
    feed(m, *FULL[:6])
    early = m.fraction()
    feed(m, FULL[6])
    assert m.fraction() > early and m.current == "fetch"
    feed(m, *FULL[7:11])
    assert m.fraction() > 0.5 and m.fraction() < 1.0


def test_impact_banners_and_stall() -> None:
    m = RunModel()
    feed(m, (100, {"phase": "restart", "state": "start"}))
    assert "restarting" in m.impact()
    assert m.stalled_for(130) == 30
    feed(
        m,
        (131, {"phase": "restart", "state": "done"}),
        (131, {"phase": "verify", "state": "start"}),
    )
    assert "Verifying" in m.impact()
    feed(
        m,
        (140, {"phase": "verify", "state": "failed"}),
        (140, {"phase": "rollback", "state": "start"}),
    )
    assert "Rolling back" in m.impact()
    feed(m, (150, {"phase": "done", "exit": 1, "outcome": "rolled_back", "changed": 0}))
    assert m.finished and not m.ok and m.stalled_for(999) == 0


def test_partial_failure_and_skipped_restart() -> None:
    m = RunModel()
    feed(
        m,
        (
            1,
            {
                "phase": "fetch",
                "list": "x",
                "i": 1,
                "n": 1,
                "state": "failed",
                "reason": "http 404",
            },
        ),
        (2, {"phase": "restart", "state": "skipped"}),
        (3, {"phase": "done", "exit": 2, "outcome": "partial", "changed": 0}),
    )
    assert m.lists["x"].state == "failed" and m.phases["restart"].state == "skipped"
    assert m.exit == 2 and not m.ok


def test_unknown_events_are_ignored() -> None:
    m = RunModel()
    feed(m, (1, {"phase": "from-the-future", "state": "start"}), (1, {}))
    assert m.current is None and not m.finished


def test_preview_summarises_a_dry_run() -> None:
    m = RunModel()
    ev = [
        {
            "phase": "fetch",
            "list": "a",
            "i": 1,
            "n": 4,
            "state": "ok",
            "domains": 1200,
            "prev": 1000,
        },
        {
            "phase": "fetch",
            "list": "b",
            "i": 2,
            "n": 4,
            "state": "ok",
            "domains": 990,
            "prev": 1000,
        },
        {"phase": "fetch", "list": "c", "i": 3, "n": 4, "state": "ok", "domains": 500, "prev": 500},
        {"phase": "fetch", "list": "d", "i": 4, "n": 4, "state": "failed"},
        {"phase": "plan", "state": "item", "action": "update", "file": "a.conf"},
        {"phase": "plan", "state": "item", "action": "remove", "file": "old.conf"},
    ]
    for i, e in enumerate(ev):
        m.feed(100 + i, e)
    p = m.preview()
    assert (p.grew, p.shrank, p.same, p.failed, p.net) == (1, 1, 1, 1, 190)
    assert (p.installs, p.removes) == (1, 1)
    assert p.big == (("a", 1000, 1200),)


def test_newer_script_shapes_do_not_break_the_run() -> None:
    """Extra fields, unknown phases/states and odd values from a newer script are tolerated."""
    m = RunModel()
    feed(
        m,
        (1, {"phase": "lock", "state": "start", "new_field": {"a": 1}}),
        (1, {"phase": "lock", "state": "someday"}),
        (2, {"phase": "fetch", "state": "start", "n": None}),
        (2, {"phase": "fetch", "list": "a", "i": "one", "n": "x", "state": "ok", "domains": None}),
        (3, {"phase": "plan", "state": "done", "changes": "?", "removes": None}),
        (4, {"phase": "telemetry", "state": "item", "x": 1}),
        (5, {"phase": "done", "exit": None, "outcome": "updated", "changed": "n/a", "extra": 1}),
    )
    assert m.finished and m.exit == 0 and m.outcome == "updated" and m.changes == 0
    assert m.lists["a"].state == "ok"
