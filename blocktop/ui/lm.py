"""Blocklist management screens: status line, config table, add/edit dialog, run screen.

Everything here talks to the database only (:class:`blocktop.ui.data.Reader`): edits and runs
are queued as jobs for the daemon, whose worker owns SSH (see :mod:`blocktop.manage`).
"""

from __future__ import annotations

import json
import time
from typing import ClassVar
from zoneinfo import ZoneInfo

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Input, RichLog, Static

from blocktop import envfile, listmgr, schedule
from blocktop.runmodel import LABELS, PHASES, STALL_NOTICE, STALL_WARN, RunModel
from blocktop.store import Job
from blocktop.ui.data import ManageSnapshot, Reader, ago, fmt_local

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
NARROW_FULL = 100  # below this the URL and output columns go
NARROW_MIN = 70  # below this the result column goes too
MAX_SHOWN_ERR = 60


def spin() -> str:
    """Current spinner frame."""
    return SPINNER[int(time.monotonic() * 8) % len(SPINNER)]


def human_secs(n: float) -> str:
    """``45s`` / ``3m05s`` / ``1h02m``."""
    n = int(n)
    if n < 60:
        return f"{n}s"
    if n < 3600:
        return f"{n // 60}m{n % 60:02d}s"
    return f"{n // 3600}h{n % 3600 // 60:02d}m"


# ------------------------------------------------------------------ Lists view


def _last_run(st: listmgr.ListsStatus, now: int, tz: ZoneInfo) -> Text:
    t = Text()
    if st.last_run_ts:
        t.append(f"  │ last run {ago(st.last_run_ts, now)} ({fmt_local(st.last_run_ts, tz)})")
        if st.last_run_result:
            bad = any(w in st.last_run_result.lower() for w in ("fail", "roll"))
            t.append(f" {st.last_run_result}", style="red" if bad else "green")
    else:
        t.append("  │ never run", style="yellow")
    if st.schedule_cron:
        t.append(f"  │ schedule {st.schedule_cron}", style="" if st.schedule_live else "yellow")
        if not st.schedule_live:
            t.append(" (not live)", style="yellow")
    else:
        t.append("  │ no schedule", style="dim")
    return t


def _health_bits(st: listmgr.ListsStatus) -> Text:
    t = Text()
    if not st.unbound_running:
        t.append("  │ Unbound not running", style="bold red")
    stale = sum(1 for r in st.lists if r.stale and r.enabled)
    t.append(f"  │ {sum(1 for r in st.lists if r.enabled)} enabled")
    if stale:
        t.append(f", {stale} stale", style="yellow")
    if st.env_errors:
        t.append(f"  │ {st.env_errors} invalid line(s) in blocklists.env", style="bold red")
    if st.rolled_back:
        t.append("  │ last run was rolled back", style="bold red")
    elif st.pending_install:
        t.append("  │ install pending", style="bold red")
    return t


def status_line(
    snap: ManageSnapshot,
    now: int,
    tz: ZoneInfo,
    *,
    dirty: bool,
    job: Job | None,
    phase: str,
) -> Text:
    """One or two lines under the Lists header: what ``update_dns.sh`` reports."""
    st = snap.status
    if st is None:
        msg = snap.error or "waiting for the daemon's first look at the Firewalla…"
        return Text.assemble((" list manager: ", "bold"), (msg, "yellow" if snap.error else "dim"))
    t = Text(f" update_dns.sh v{st.version}", style="bold")
    t.append_text(_last_run(st, now, tz))
    t.append_text(_health_bits(st))
    if snap.at:
        t.append(f"  │ checked {ago(snap.at, now)}", style="dim")
    if job is not None and job.kind == "update":
        label = LABELS.get(phase, phase) or "queued"
        t.append(f"\n ⟳ list update: {label} (u to watch)", style="bold cyan")
    elif dirty:
        msg = "\n ⚠ edits saved but not applied: press u to update all lists (s: one list)"
        t.append(msg, style="bold yellow")
    if snap.error:
        t.append(f"\n {snap.error}", style="yellow")
    return t


def config_rows(
    snap: ManageSnapshot, width: int
) -> tuple[list[str], list[tuple[str, list[object]]]]:
    """``(column labels, [(row key, cells)])`` of the manage-mode table, fitted to ``width``."""
    by_name = snap.status.by_name if snap.status else {}
    labels = ["", "List", "Entries", "Age", "Result", "Source", "Output"]
    rows: list[tuple[str, list[object]]] = []
    for ln in snap.lines:
        if ln.kind in ("list", "disabled"):
            on_ = ln.kind == "list"
            st = by_name.get(ln.name)
            if not on_:
                age: Text | str = Text("off", style="dim")
            elif st is None or not st.last_success:
                age = Text("new", style="cyan")
            else:
                days = st.age_days if st.age_days is not None else 0
                age = Text(f"{days}d", style="red" if st.stale else "")
            cells: list[object] = [
                Text("●", style="green") if on_ else Text("○", style="dim"),
                Text(ln.name, style="" if on_ else "dim"),
                f"{st.entries:,}" if st and st.entries and on_ else "-",
                age,
                (st.result[:28] if st and on_ else ""),
                listmgr.mask_url(ln.url),
                ln.output,
            ]
            rows.append((f"lm:{ln.name}", cells))
        elif ln.kind == "error":
            msg = ln.error[:MAX_SHOWN_ERR]
            rows.append(
                (
                    f"lm:err:{ln.line}",
                    [
                        Text("!", style="bold red"),
                        Text(f"line {ln.line}", style="red"),
                        "",
                        "",
                        Text(msg, style="red"),
                        "",
                        "",
                    ],
                )
            )
    drop = 0
    if width < NARROW_FULL:
        drop = 2
    if width < NARROW_MIN:
        drop = 3
    keep = len(labels) - drop
    return labels[:keep], [(k, c[:keep]) for k, c in rows]


# ------------------------------------------------------------------ dialogs


class ConfirmScreen(ModalScreen[bool]):
    """Yes/no question; ``y``/Enter yes, ``n``/Esc no."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y,enter", "yes", "Yes"),
        Binding("n,escape", "no", "No"),
    ]
    DEFAULT_CSS = """
    ConfirmScreen { align: center middle; }
    #confirm { width: 70; height: auto; border: thick $accent; padding: 1 2;
               background: $surface; }
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        """Question plus footer hints."""
        with Vertical(id="confirm"):
            yield Static(self.text)
        yield Footer()

    def action_yes(self) -> None:
        """Confirmed."""
        self.dismiss(True)

    def action_no(self) -> None:
        """Declined."""
        self.dismiss(False)


class ScheduleScreen(ModalScreen["tuple[str, str] | None"]):
    """Set or remove the script's automatic-update cron entry (the same one ``--install-cron``
    writes). Returns ``("set", cron)``, ``("remove", "")`` or ``None`` on cancel."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save"),
        Binding("ctrl+r", "remove", "Remove schedule"),
    ]
    DEFAULT_CSS = """
    ScheduleScreen { align: center middle; }
    #lm-sched { width: 80; height: auto; border: thick $accent; padding: 1 2;
                background: $surface; }
    #lm-sched Input { margin-bottom: 1; }
    #lm-sched Horizontal { height: auto; margin-bottom: 1; }
    #lm-sched Button { margin-right: 1; }
    #lm-sched-desc, #lm-sched-err { height: auto; }
    """

    def __init__(self, current: str | None, live: bool) -> None:
        super().__init__()
        self.current, self.live = current, live

    def compose(self) -> ComposeResult:
        """Form: current schedule, cron field, presets, actions."""
        now = "none: lists update only when you press u"
        if self.current:
            now = f"{schedule.describe(self.current)} ({self.current})"
            now += "" if self.live else " - saved, not in the live crontab yet"
        with Vertical(id="lm-sched"):
            yield Static(Text("Automatic updates", style="bold"))
            yield Static(f"Now: {now}")
            yield Static("Cron: minute hour day-of-month month day-of-week")
            yield Input(self.current or schedule.DEFAULT, id="lm-cron")
            yield Static(id="lm-sched-desc")
            with Horizontal():
                for key, label, _cron in schedule.PRESETS:
                    yield Button(label, id=f"lm-preset-{key}")
            yield Static(id="lm-sched-err")
            with Horizontal():
                yield Button("Save", id="lm-sched-save", variant="primary")
                yield Button("Remove schedule", id="lm-sched-remove")
                yield Button("Cancel", id="lm-sched-cancel")
        yield Footer()

    def on_mount(self) -> None:
        """Focus the cron field and describe it."""
        self.query_one("#lm-cron", Input).focus()
        self._describe()

    def _describe(self) -> None:
        raw = self.query_one("#lm-cron", Input).value
        out = self.query_one("#lm-sched-desc", Static)
        try:
            out.update(Text(f"= {schedule.describe(schedule.normalize(raw))}", style="green"))
        except schedule.ScheduleError as exc:
            out.update(Text(str(exc), style="yellow"))

    @on(Input.Changed, "#lm-cron")
    def _changed(self) -> None:
        self.query_one("#lm-sched-err", Static).update("")
        self._describe()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("lm-preset-"):
            preset = {k: c for k, _l, c in schedule.PRESETS}[bid.removeprefix("lm-preset-")]
            self.query_one("#lm-cron", Input).value = preset
        elif bid == "lm-sched-save":
            self.action_save()
        elif bid == "lm-sched-remove":
            self.action_remove()
        elif bid == "lm-sched-cancel":
            self.action_cancel()

    def action_save(self) -> None:
        """Validate and return the expression."""
        try:
            cron = schedule.normalize(self.query_one("#lm-cron", Input).value)
        except schedule.ScheduleError as exc:
            self.query_one("#lm-sched-err", Static).update(Text(str(exc), style="bold red"))
            return
        self.dismiss(("set", cron))

    def action_remove(self) -> None:
        """Ask to remove the schedule."""
        self.dismiss(("remove", ""))

    def action_cancel(self) -> None:
        """Close without changes."""
        self.dismiss(None)


class EditScreen(ModalScreen["dict[str, str] | None"]):
    """Add a list or change one's URL/output. Returns the fields, or ``None`` on cancel."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save"),
        Binding("ctrl+t", "check", "Check URL"),
    ]
    DEFAULT_CSS = """
    EditScreen { align: center middle; }
    #lm-edit { width: 90; height: auto; border: thick $accent; padding: 1 2;
               background: $surface; }
    #lm-edit Input { margin-bottom: 1; }
    #lm-edit Horizontal { height: auto; }
    #lm-edit Button { margin-right: 2; }
    #lm-check, #lm-err { height: auto; }
    """

    def __init__(
        self,
        reader: Reader,
        *,
        name: str = "",
        url: str = "",
        output: str = "",
        adding: bool = True,
    ) -> None:
        super().__init__()
        self.reader, self.adding = reader, adding
        self._init = (name, url, output)
        self._check_job: int | None = None
        self._check_started = 0.0

    def compose(self) -> ComposeResult:
        """Form."""
        name, url, output = self._init
        with Vertical(id="lm-edit"):
            yield Static(Text("Add blocklist" if self.adding else f"Edit {name}", style="bold"))
            yield Static("Name (letters, digits, . _ -)")
            yield Input(name, id="lm-name", disabled=not self.adding)
            yield Static("URL (http:// or https://)")
            yield Input(url, id="lm-url")
            yield Static("Output file (.conf is added if missing; default: <name>.conf)")
            yield Input(output, id="lm-output", placeholder="<name>.conf")
            if self.adding:
                yield Static("Description (optional, saved as a # comment)")
                yield Input("", id="lm-desc")
            yield Static(id="lm-check")
            yield Static(id="lm-err")
            with Horizontal():
                yield Button("Check URL", id="lm-btn-check")
                yield Button("Save", id="lm-btn-save", variant="primary")
                yield Button("Cancel", id="lm-btn-cancel")
        yield Footer()

    def on_mount(self) -> None:
        """Focus the first editable field and poll a running URL check."""
        self.query_one("#lm-name" if self.adding else "#lm-url", Input).focus()
        self.set_interval(0.3, self._poll_check)

    def _fields(self) -> dict[str, str]:
        out = {
            "name": self.query_one("#lm-name", Input).value.strip(),
            "url": self.query_one("#lm-url", Input).value.strip(),
            "output": envfile.with_conf(self.query_one("#lm-output", Input).value),
        }
        if self.adding:
            out["description"] = self.query_one("#lm-desc", Input).value.strip()
        return out

    def _problem(self, f: dict[str, str]) -> str | None:
        return envfile.check_fields(f["name"], f["url"], f["output"] or f"{f['name']}.conf")

    def action_cancel(self) -> None:
        """Close without saving."""
        self.dismiss(None)

    def action_save(self) -> None:
        """Validate here for instant feedback; the script's --validate has the last word."""
        f = self._fields()
        if (problem := self._problem(f)) is not None:
            self.query_one("#lm-err", Static).update(Text(problem, style="bold red"))
            return
        self.dismiss(f)

    def action_check(self) -> None:
        """Ask the daemon to download the URL and say what it is (nothing is installed)."""
        f = self._fields()
        if (problem := self._problem({**f, "name": f["name"] or "x"})) and problem.startswith(
            "url"
        ):
            self.query_one("#lm-err", Static).update(Text(problem, style="bold red"))
            return
        self.query_one("#lm-err", Static).update("")
        jid = self.reader.queue_job(
            "check_url", {"url": f["url"]}, f"check {listmgr.mask_url(f['url'])}"
        )
        if jid is None:
            self.query_one("#lm-check", Static).update(
                Text("database busy or not ready: try again", style="yellow")
            )
            return
        self._check_job, self._check_started = jid, time.monotonic()

    @on(Button.Pressed, "#lm-btn-check")
    def _check_pressed(self) -> None:
        self.action_check()

    @on(Button.Pressed, "#lm-btn-save")
    def _save_pressed(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#lm-btn-cancel")
    def _cancel_pressed(self) -> None:
        self.action_cancel()

    @on(Input.Changed, "#lm-url")
    def _url_changed(self) -> None:
        self._check_job = None  # a result for the old URL no longer applies
        self.query_one("#lm-check", Static).update("")

    def _poll_check(self) -> None:
        if self._check_job is None:
            return
        out = self.query_one("#lm-check", Static)
        job = self.reader.job(self._check_job)
        waited = time.monotonic() - self._check_started
        if job is None or job.state in ("queued", "running"):
            where = "waiting for the daemon" if job and job.state == "queued" else "downloading"
            out.update(Text(f"{spin()} {where}… {waited:.0f}s", style="cyan"))
            return
        self._check_job = None
        res = json.loads(job.result or "{}")
        if "error" in res and "domains" not in res:
            out.update(Text(f"check failed: {res['error']}", style="bold red"))
            return
        fmts = ", ".join(f"{k} {v}" for k, v in res.get("formats", {}).items()) or "?"
        t = Text()
        if res.get("ok"):
            t.append("✔ usable list: ", style="bold green")
            t.append(f"{res.get('domains', 0):,} domains ({fmts}), {res.get('size', 0):,} bytes")
            sample = ", ".join(res.get("sample", [])[:3])
            if sample:
                t.append(f"\n  e.g. {sample}", style="dim")
        else:
            t.append("✘ not usable: ", style="bold red")
            t.append(str(res.get("reason") or "unknown"))
        out.update(t)


# ------------------------------------------------------------------ run screen

STATE_GLYPH = {"pending": "·", "done": "✔", "failed": "✘", "skipped": "–"}
STATE_STYLE = {"done": "green", "failed": "bold red", "skipped": "dim", "pending": "dim",
               "active": "bold cyan"}  # fmt: skip


def steps_text(m: RunModel, now: int) -> Text:
    """The phase stepper: ``✔ Lock  ⠋ Download 12s  · Convert …``."""
    t = Text()
    shown = [p for p in (*PHASES, "rollback") if p != "rollback" or m.phases[p].state != "pending"]
    for i, phase in enumerate(shown):
        run = m.phases[phase]
        glyph = spin() if run.state == "active" else STATE_GLYPH.get(run.state, "·")
        t.append(f"{glyph} {LABELS[phase]}", style=STATE_STYLE.get(run.state, ""))
        el = run.elapsed(now)
        if el is not None and run.state in ("active", "done") and el >= 1:
            t.append(f" {human_secs(el)}", style="dim")
        if i < len(shown) - 1:
            t.append("   ")
    return t


def bar_text(m: RunModel, now: int, typical: int | None, width: int = 30) -> Text:
    """Overall bar plus elapsed (and typical) time."""
    frac = m.fraction()
    filled = round(frac * width)
    t = Text(" ")
    t.append("█" * filled, style="green" if m.ok or not m.finished else "red")
    t.append("░" * (width - filled), style="dim")
    t.append(f" {frac:>4.0%}")
    if m.started is not None:
        end = m.ended if m.ended is not None else now
        t.append(f"   elapsed {human_secs(end - m.started)}")
        if typical and not m.finished:
            t.append(f"  (typical {human_secs(typical)})", style="dim")
    return t


def list_cells(m: RunModel, now: int) -> list[tuple[str, list[object]]]:
    """Rows for the per-list table."""
    rows: list[tuple[str, list[object]]] = []
    for r in sorted(m.lists.values(), key=lambda x: x.i):
        glyph, style, label = {
            "waiting": ("·", "dim", "waiting"),
            "start": (spin(), "bold cyan", "downloading"),
            "ok": ("✔", "green", "downloaded"),
            "kept": ("!", "yellow", "failed: kept previous copy"),
            "failed": ("✘", "bold red", "failed"),
            "skipped": ("–", "dim", "cached"),
        }[r.state]
        d = r.delta
        delta = Text("")
        if d:
            delta = Text(f"{d:+,}", style="green" if d > 0 else "red")
        took = ""
        if r.started is not None:
            took = human_secs((r.ended if r.ended is not None else now) - r.started)
        rows.append(
            (
                f"r:{r.name}",
                [
                    Text(glyph, style=style),
                    r.name,
                    Text(label, style=style),
                    f"{r.domains:,}" if r.domains is not None else "",
                    delta,
                    took,
                ],
            )
        )
    return rows


RESULT_TEXT = {
    "updated": ("green", "Updated: new lists are live and Unbound answered the check"),
    "unchanged": ("green", "Nothing to change: the lists are already current"),
    "ok": ("green", "Finished"),
    "dry_run": ("cyan", "Dry run: nothing was installed"),
    "partial": ("yellow", "Finished with failures: a list that failed keeps its previous copy"),
    "rolled_back": ("bold red", "NOT applied: Unbound failed the check, previous lists restored"),
    "skipped_rolled_back": ("bold red", "NOT applied: an earlier failed install was rolled back"),
    "test_failed": ("bold red", "NOT applied: the new config failed Unbound's own test"),
    "install_failed": ("bold red", "NOT applied: installing the files failed, nothing changed"),
    "failed": ("bold red", "Failed"),
}  # fmt: skip


def preview_text(m: RunModel) -> Text:
    """The dry-run diff: what the real update would do, in a few lines."""
    p = m.preview()
    t = Text("\n Preview, nothing was installed:\n", style="bold cyan")
    t.append(
        f"  {p.grew} list(s) grow, {p.shrank} shrink, {p.same} unchanged"
        + (f", {p.failed} could not be downloaded (would keep the old copy)" if p.failed else "")
        + f"; net {p.net:+,} zones\n"
    )
    t.append(f"  files: {p.installs} to add or replace, {p.removes} to remove\n")
    for name, before, after in p.big:
        d = after - before
        t.append(
            f"  {name}: {before:,} → {after:,} ({d:+,}, {100 * d / before:+.0f}%)\n",
            style="green" if d > 0 else "red",
        )
    if p.big:
        t.append("  (large moves can mean a changed or broken source: worth a look)\n", style="dim")
    return t


class RunScreen(Screen["dict[str, object] | None"]):
    """Live progress of an update job. Esc detaches: the run continues on the Firewalla and
    the header keeps showing it. After a dry run, ``A`` starts the real update."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "detach", "Back (run continues)"),
        Binding("l", "toggle_log", "Raw log"),
        Binding("A", "apply", "Apply this update"),
    ]
    DEFAULT_CSS = """
    #run { height: 1fr; padding: 0 1; }
    #run-lists { height: 1fr; }
    #run-log { height: 12; display: none; border: round $primary; }
    #run-impact, #run-stall, #run-result, #run-preview { height: auto; }
    """

    def __init__(
        self,
        reader: Reader,
        job_id: int,
        names: list[str],
        typical: int | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        super().__init__()
        self.reader, self.job_id, self.typical = reader, job_id, typical
        self.params = params or {}
        self._apply_ready = False
        self.model = RunModel()
        self.model.expect(names)
        self._last = 0
        self._shown_log = 0

    def compose(self) -> ComposeResult:
        """Stepper, banners, per-list table, bar, optional raw log."""
        with Vertical(id="run"):
            yield Static(id="run-title")
            yield Static(id="run-steps")
            yield Static(id="run-impact")
            yield DataTable(id="run-lists", cursor_type="none", zebra_stripes=True)
            yield Static(id="run-bar")
            yield Static(id="run-stall")
            yield Static(id="run-result")
            yield Static(id="run-preview")
            yield RichLog(id="run-log", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """Columns and the poll timer."""
        table = self.query_one("#run-lists", DataTable)
        table.add_column("", width=2)
        table.add_column("List")
        table.add_column("State", width=28)
        table.add_column("Domains", width=10)
        table.add_column("Change", width=9)
        table.add_column("Took", width=7)
        self.set_interval(0.4, self._poll)
        self._poll()

    def action_detach(self) -> None:
        """Leave the screen; the run goes on."""
        self.dismiss(None)

    def _dry_done(self) -> bool:
        return bool(self.params.get("dry_run")) and self.model.finished and self.model.ok

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """``A`` exists only once a dry run has finished well."""
        if action == "apply":
            return self._dry_done()
        return True

    def action_apply(self) -> None:
        """Close and start the real update with the same lists and options."""
        if self._dry_done():
            self.dismiss({k: v for k, v in self.params.items() if k != "dry_run"})

    def action_toggle_log(self) -> None:
        """Show or hide the raw script output."""
        log = self.query_one("#run-log", RichLog)
        log.display = not log.display

    def _poll(self) -> None:
        job = self.reader.job(self.job_id)
        for eid, ts, kind, data in self.reader.job_events(self.job_id, self._last):
            self._last = eid
            if kind == "progress":
                try:
                    self.model.feed(ts, json.loads(data))
                except ValueError:
                    continue
            else:
                self.query_one("#run-log", RichLog).write(data)
        now = self.reader.now()
        m = self.model
        title = Text(" Updating blocklists ", style="bold reverse")
        if job is not None:
            title.append(f"  {job.detail or 'all lists'}")
        self.query_one("#run-title", Static).update(title)
        self.query_one("#run-steps", Static).update(steps_text(m, now))
        impact = m.impact() if not m.finished else ""
        self.query_one("#run-impact", Static).update(
            Text(f" ⚠ {impact}", style="bold yellow") if impact else ""
        )
        self._fill_lists(now)
        self.query_one("#run-bar", Static).update(bar_text(m, now, self.typical))
        stall = m.stalled_for(now) if job and job.state == "running" else 0
        self.query_one("#run-stall", Static).update(self._stall_text(stall, job))
        self.query_one("#run-result", Static).update(self._result_text(job))
        self.query_one("#run-preview", Static).update(preview_text(m) if self._dry_done() else "")
        if (apply_ready := self._dry_done()) != self._apply_ready:
            # Only when it changes: a footer rebuild drops the lit toggles (Group, Pause)
            # until the next header tick, so doing it on every poll made them flash.
            self._apply_ready = apply_ready
            self.refresh_bindings()

    def _fill_lists(self, now: int) -> None:
        table = self.query_one("#run-lists", DataTable)
        rows = list_cells(self.model, now)
        if table.row_count != len(rows):
            table.clear()
            for key, cells in rows:
                table.add_row(*cells, key=key)
            return
        for key, cells in rows:
            for col, cell in zip(table.ordered_columns, cells, strict=False):
                table.update_cell(key, col.key, cell)

    @staticmethod
    def _stall_text(stall: int, job: Job | None) -> Text:
        if job is not None and job.state == "queued":
            return Text(f" {spin()} waiting for the daemon to pick the job up…", style="cyan")
        if stall >= STALL_WARN:
            return Text(
                f" ⚠ no news from the Firewalla for {stall}s: a slow download or a busy box. "
                "Still waiting; the script has its own timeouts.",
                style="bold yellow",
            )
        if stall >= STALL_NOTICE:
            return Text(f" no news from the Firewalla for {stall}s (still running)", style="yellow")
        return Text("")

    def _result_text(self, job: Job | None) -> Text:
        m = self.model
        if m.finished:
            style, msg = RESULT_TEXT.get(m.outcome, ("yellow", f"Finished: {m.outcome}"))
            t = Text(f" {msg}", style=style)
            if m.changed:
                t.append(f"  ({m.changed} file(s) changed)")
            t.append("   A applies this update" if self._dry_done() else "", style="bold")
            t.append("   Esc to close", style="dim")
            return t
        if job is not None and job.state == "failed":
            err = json.loads(job.result or "{}").get("error", "failed")
            return Text(f" ✘ {err}   Esc to close", style="bold red")
        return Text("")


def health_lines(reader: Reader, now: int, tz: ZoneInfo) -> list[str]:
    """Health-view block: the list manager's status and the audit trail (masked)."""
    snap = reader.manage_snapshot()
    st = snap.status
    if st is None:
        return [f"List manager: {snap.error or 'waiting for the daemon'}"]
    last = f"{ago(st.last_run_ts, now)} {st.last_run_result}" if st.last_run_ts else "never"
    lines = [
        f"List manager: update_dns.sh v{st.version}, {sum(r.enabled for r in st.lists)} enabled, "
        f"last run {last}, checked {ago(snap.at, now)}"
    ]
    for j in reader.recent_jobs(None, 8):
        if j.kind in ("edit", "update", "schedule", "allow"):
            mark = {"done": "✔", "failed": "✘"}.get(j.state, "…")
            when = fmt_local(j.requested, tz, "%m-%d %H:%M")
            lines.append(f"  {when} {mark} {j.detail} ({j.source})")
    return lines
