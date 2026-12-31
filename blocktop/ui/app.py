"""Textual dashboard: htop-style top-N columns, health, drill-down, live window."""

from __future__ import annotations

import contextlib
import csv
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import ClassVar, cast
from zoneinfo import ZoneInfo

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.actions import ActionParseResult
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding, BindingType
from textual.containers import Grid, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.dom import DOMNode
from textual.geometry import Region, Size
from textual.layout import ArrangeResult, Layout
from textual.layouts.horizontal import HorizontalLayout
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ContentSwitcher, DataTable, Footer, Input, Sparkline, Static
from textual.widgets._footer import FooterKey  # not re-exported by textual.widgets

from blocktop import alerts, clients, heatmap, listmgr, manage
from blocktop.allow import allow_commands
from blocktop.config import Config
from blocktop.lookup import lookup_chain, lookup_url
from blocktop.runmodel import LABELS as PHASE_LABELS
from blocktop.store import UNLISTED, ListCount, ListFileRow, QueryStats
from blocktop.ui import lm
from blocktop.ui.data import (
    STATUS_STYLE,
    Cooldown,
    ManageSnapshot,
    Reader,
    Status,
    ago,
    bar,
    collapse,
    count_cell,
    fmt_local,
    fmt_next,
    wrap,
)
from blocktop.windows import human_span

KEY_FLASH_SECONDS = 0.6  # how long a pressed key's footer entry stays lit

PULL_WAIT_SECONDS = 60  # how long `r` waits for the daemon before giving up
PULL_KEY_COOLDOWN = 5.0  # `r` presses within this many seconds are ignored (daemon gap is 5 s)
EXPORT_KEY_COOLDOWN = 2.0  # `e` presses within this many seconds are ignored
MAX_CHILDREN = 15  # subdomain rows shown per expanded site
VIEWS = {
    "domains": "1 Domains",
    "clients": "2 Clients",
    "tlds": "3 TLDs",
    "health": "4 Health",
    "new": "5 New",
    "lists": "6 Lists",
    "hours": "7 Hours",
}
NARROW = 120
HEAT_NUMBERS_WIDTH = 164  # the Hours view shows counts from this width on, else only shades
BAR_MIN_WIDTH = 90  # narrower terminals drop the Domains / TLDs bar to fit names
PCT_MIN_COVERAGE = 0.9  # show a window's block % only if stats cover this much of it


MAX_ALLOW_SHOWN = 12
LIVE_CLIENT_WIDTH = 24  # client names wrap onto more lines in the Live table
SAFE_CLIENT = re.compile(r"[0-9A-Fa-f:.]{2,45}")  # MAC or IP: safe inside a click action
GITHUB_URL = "https://github.com/upmcplanetracker"
GITHUB_LABEL = "upmcplanetracker github"


def add_github_link(views: Text, width: int) -> None:
    """Right-align the GitHub link on the view bar, only if it fits on the same line."""
    pad = width - views.cell_len - cell_len(GITHUB_LABEL) - 1
    if pad >= 2:  # narrower screens still have the link in the help (?)
        views.append(" " * pad)
        views.append(GITHUB_LABEL, style=Style(underline=True, meta={"@click": "app.github"}))


def lookup_links(template: str, domain: str) -> Content:
    """Clickable ``Look up:`` links for the domain and each parent up to its site."""
    parts = ["Look up (click, or o for the first): "]
    for i, name in enumerate(lookup_chain(domain)):
        if lookup_url(template, name) is None:
            continue
        parts.append(" · " if i else "")
        parts.append(f"[@click=app.lookup({name!r})][u]{name}[/u][/]")
    return Content.from_markup("".join(parts))


def client_links(cfg: Config, found: list[tuple[str, int]], names: clients.Names) -> Content:
    """``Clients:`` line for the domain drill-down; device names open the client screen.

    Names are passed as markup *variables* (escaped); only validated MACs/IPs go into the
    click action itself.
    """
    if not found:
        return Content("Clients: none")
    parts, variables = ["Clients (click for IP / MAC): "], {}
    for i, (client, n) in enumerate(found):
        variables[f"n{i}"] = clients.label(cfg, client, names)
        sep = ", " if i else ""
        if clients.is_device(client) and SAFE_CLIENT.fullmatch(client):
            parts.append(f"{sep}[@click=app.client('{client}')][u]$n{i}[/u][/] ({n})")
        else:
            parts.append(f"{sep}$n{i} ({n})")
    return Content.from_markup("".join(parts), **variables)


def legend_text() -> Text:
    """One-line key to the symbols in the Domains / TLDs columns (details: ``?``)."""
    t = Text(" ")
    for sym, style, meaning in (
        ("▲", "red", "≥25% more than the previous period"),
        ("▼", "green", "≥20% fewer"),
        ("★", "cyan", "new (none before)"),
        ("▸ ▾", "", "site closed / open"),
        ("+N", "", "more subdomains"),
    ):
        t.append(sym, style=f"bold {style}".strip())
        t.append(f" {meaning}  ·  ", style="dim")
    t.append("? ", style="bold")
    t.append("all keys and symbols", style="dim")
    return t


def view_bar(active: str, key_color: str) -> Text:
    """Menu-style view selector: `1 Domains │ 2 Clients │ …`, keys coloured like the footer.

    The active view is shown in reverse video; the others in the normal colour.
    """
    bar_text = Text()
    for i, (key, label) in enumerate(VIEWS.items()):
        if i:
            bar_text.append(" │ ", style="dim")
        number, _, name = label.partition(" ")
        on = key == active
        bar_text.append(f" {number}", style=f"bold {key_color}" + (" reverse" if on else ""))
        bar_text.append(f" {name} ", style="bold reverse" if on else "")
    return bar_text


def store_unlisted() -> str:
    """Label for blocks whose zone is in no indexed list."""
    return UNLISTED


def list_lines(
    rows: list[ListFileRow], status: str | None, checked: int | None, now: int, tz: ZoneInfo
) -> list[str]:
    """Health-view lines for indexed blocklists."""
    head = f"Blocklists: {status or 'not indexed yet'} (checked {ago(checked, now)})"
    lines = [head]
    for r in rows:
        state = f"removed {fmt_local(r.removed, tz, '%m-%d')}" if r.removed else "current"
        entries = f", header says {r.entries:,}" if r.entries is not None else ""
        lines.append(
            f"  {r.name:<20} {r.zones:>10,} zones{entries}  file {r.file} "
            f"{fmt_local(r.mtime, tz, '%m-%d %H:%M')}  [{state}]"
        )
    return lines


def allow_lines(names: list[str], status: str | None, path: str) -> list[str]:
    """Health-view lines listing what ``ALLOW_FILE`` allows, with how to undo."""
    if status and status != "ok":
        return [f"Allow list: {status}"]
    if status is None:
        return ["Allow list: not read yet (read on every pull)"]
    if not names:
        return [f"Allow list: none ({path})"]
    shown = ", ".join(names[:MAX_ALLOW_SHOWN])
    more = f" … +{len(names) - MAX_ALLOW_SHOWN}" if len(names) > MAX_ALLOW_SHOWN else ""
    return [
        f"Allow list ({len(names)}): {shown}{more}",
        f"  undo: delete the line in {path}; now: unbound-control local_zone_remove <name>.",
    ]


def device_alert_line(reader: Reader) -> str:
    """Health-view line for ``NOTIFY_CLIENTS=on``, with what keeps it from working."""
    cfg = reader.cfg
    if not cfg.notify_url:
        return "Device alerts: off, NOTIFY_URL is not set"
    text = f"Device alerts: on (from {cfg.notify_client_min:,} blocks in an hour)"
    if cfg.notify_client_lists:
        text += f", lists watched: {', '.join(cfg.notify_client_lists)}"
        unknown = alerts.find_lists(cfg.notify_client_lists, reader.lists_all())[1]
        if unknown:
            text += f"  ⚠ no list called {', '.join(unknown)}"
    return text


def client_lines(reader: Reader, st: Status, now: int) -> list[str]:
    """Health-view lines for the dnsmasq ACL log (``CLIENTS=on``)."""
    cfg = reader.cfg
    lines = [
        f"Client log: {st.acl or 'not read yet'} (read {ago(st.acl_last, now)}, "
        f"every {cfg.client_pull_minutes} min and before every pull)   {cfg.acl_log}"
    ]
    total, several, unknown = reader.client_coverage(now - 86400)
    if total:
        lines.append(
            f"  last 24h: {100.0 * (total - several - unknown) / total:.1f}% of blocks matched "
            f"to one device, {several:,} to several, {unknown:,} unknown"
        )
    if cfg.client_names_firewalla:
        lines.append(
            f"  Firewalla device names: {st.names or 'not read yet'} "
            f"(read {ago(st.names_checked, now)}, with every client-log read)"
        )
    if cfg.notify_clients:
        lines.append(f"  {device_alert_line(reader)}")
    if st.acl_gaps:
        lines.append(
            f"  gaps: {st.acl_gaps} (last {fmt_local(st.acl_last_gap, cfg.tz)}): lines rotated "
            "away before they were read; blocks then show 'unknown client'"
        )
    return lines


def qstats_lines(qs: QueryStats | None, status: str | None) -> list[str]:
    """Health-view lines for Unbound query stats (``status`` = last sampling outcome)."""
    if status and status != "ok":
        return [f"Query stats: {status}"]
    if qs is None:
        return ["Query stats: waiting for a second sample (one per pull)"]
    return [
        f"Queries:      ~{qs.est_queries:,} in {human_span(qs.span)} "
        f"(~{qs.per_minute:,.0f}/min; Unbound counted {qs.queries:,}, dnsmasq forwards twice)",
        f"Blocked:      {qs.block_pct or 0:.1f}% of queries   cache hits: {qs.cache_pct or 0:.1f}%",
    ]


SEP = "  │ "


def join_parts(parts: list[Text], width: int | None = None, sep: str = SEP) -> Text:
    """Join header items with ``sep``, breaking lines only between items.

    With ``width`` (terminal cells), an item that would overflow the line starts a new
    line (indented one space) instead of letting the terminal split it mid-item.
    Without ``width`` everything stays on one line.
    """
    out = Text()
    line = 0
    for i, part in enumerate(parts):
        if i:
            if width and line + cell_len(sep) + part.cell_len > width:
                out.append("\n ")
                line = 1
            else:
                out.append(sep)
                line += cell_len(sep)
        out.append_text(part)
        line += part.cell_len
    return out


FAILED = frozenset({"failed", "breaker-open", "disk-low"})


def other_warnings(others: Iterable[Reader]) -> list[Text]:
    """Header items for the Firewallas not on screen: only what is wrong with them."""
    out = []
    for reader in others:
        st = reader.status()
        if st.stale or st.status in FAILED:
            what = st.status if st.status in FAILED else "STALE"
            out.append(Text(f"⚠ {reader.cfg.fw_name}: {what}", style="bold red"))
    return out


def header_text(
    reader: Reader,
    width: int | None = None,
    *,
    paused: bool = False,
    others: Iterable[Reader] = (),
) -> Text:
    """Status header; wraps between ``│`` items when ``width`` is too narrow for one line.

    ``paused``: a ``⏸ PAUSED`` badge right after the name, where it can't be missed.
    ``others``: the Firewallas not on screen, named only if something is wrong with them.
    """
    cfg, st, now = reader.cfg, reader.status(), reader.now()
    name = Text(" blocktop ", style="bold reverse")
    name.append(f"  {cfg.fw_name} ({cfg.fw_host})", style="bold")
    pull = Text("last pull: ")
    if st.last_success:
        ok = st.status not in FAILED
        pull.append(f"{fmt_local(st.last_success, cfg.tz)} ({ago(st.last_success, now)}) ")
        pull.append("✔" if ok else "✘", style="green" if ok else "red")
    else:
        pull.append("never", style="yellow")
    status = Text("status: ")
    status.append(st.status, style=STATUS_STYLE.get(st.status, "yellow"))
    parts = [
        name,
        *([Text(" ⏸ PAUSED (p) ", style="bold black on yellow")] if paused else []),
        Text(fmt_local(now, cfg.tz, "%Y-%m-%d %H:%M:%S %Z")),
        pull,
        Text(f"next: {fmt_next(st.next_pull, now, cfg.tz)}"),
        status,
    ]
    if st.stale:
        parts.append(Text("⚠ STALE", style="bold red"))
    parts += other_warnings(others)
    if cfg.list_manage and (job := reader.active_job("update")) is not None:
        phase = reader.job_phase(job.id)
        label = PHASE_LABELS.get(phase, phase) or "queued"
        parts.append(Text(f"⟳ list update: {label}", style="bold cyan"))
    t = join_parts(parts, width)
    if st.status in FAILED and st.last_error:
        t.append(f"\n {st.last_error[:160]}", style="red")
    if st.rotation and st.rotation != "ok":
        t.append(f"\n rotation: {st.rotation}", style="yellow")
    return t


class HelpScreen(ModalScreen[None]):
    """Key reference."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q,question_mark", "dismiss", "Exit")]
    TEXT = """[b]blocktop keys[/b]

  1 … 7      Domains · Clients · TLDs · Health · New · Lists · Hours
  t          Blocklist tag on each domain (flat list, g)
  r          Pull latest blocks now (stays on this view, refreshes when done;
             extra presses are ignored until it finishes)
  L          Open the Live window (pulls now and follows)
  /          Filter domains (Esc clears)
  x          Expand / collapse every site into its subdomains (tree)
  g          Group by site / flat list of full domains
  Enter      On a site: expand or collapse it. On a domain: drill down
             (drill-down: a copies the allow commands). On a client
             (2 Clients, CLIENTS=on): its week by hour and its top blocked
             domains. On an hour (7 Hours): what was blocked then
  w          Next Firewalla (with several, FW2_HOST)
  p          Pause / resume auto-refresh
  e          Export current view (CSV + JSON)
  o          Look up the highlighted site/domain (LOOKUP_URL, default Cisco
             Talos): new browser tab in the web UI, link copied in a terminal.
             The drill-down has a clickable link for each level. Off in
             the TLDs view (a TLD has no reputation)
  ?          This help
  q          Quit

[b]Lists view with LIST_MANAGE=on[/b]
  m          Manage mode: edit blocklists.env and update lists through
             update_dns.sh on the Firewalla (Esc leaves)
  space      Enable / disable      a  Add (^t checks the URL)    e  Edit
  d          Delete (asks)         J/K  Move down / up (order = who is
             credited for shared domains)   c  Check the URL downloads
  u          Update all blocklists (live progress; Esc detaches, run goes on)
  s          Update the highlighted list only (also from the plain Lists view)
  D          Dry run: preview what an update would change; A then applies it
  F  R       Force an update / Reload
  T          Schedule: set or remove the automatic daily update (also from the plain view)

[b]Symbols (Domains / TLDs)[/b]
  [red]▲[/]          At least 25% more blocks than the previous period of the same
             length (Last hour: the hour before)
  [green]▼[/]          At least 20% fewer than the previous period
  [cyan]★[/]          New: no blocks in the previous period
             No mark: about the same. Marks appear only once the database
             holds that whole previous period
  ▸ / ▾      Site with subdomains, closed / open (Enter toggles, x all)
  +N         N more subdomains inside the site
  ├─ └─      Subdomain rows of an open site; (apex) = the site itself
  Long names wrap onto the next line
  partial    Footer: less history than the window covers

[b]Live window[/b]
  f          Follow off / on: pull every LIVE_POLL_SECONDS (on at open, auto-stops)
  /          Filter by domain
  Esc        Back to dashboard

[@click=app.github][u]upmcplanetracker github[/u][/]"""

    def compose(self) -> ComposeResult:
        """Help body."""
        with VerticalScroll(id="help-body"):  # scrolls on short terminals
            yield Static(self.TEXT)
        yield Footer()


class ClientScreen(ModalScreen[None]):
    """One client: name, MAC, addresses, network, totals and its top blocked domains."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q", "dismiss", "Exit")]

    def __init__(self, reader: Reader, client: str) -> None:
        super().__init__()
        self.reader, self.client = reader, client

    def compose(self) -> ComposeResult:
        """Client body: details, per-window totals, top domains (24h, else the first window)."""
        cfg, wins = self.reader.cfg, self.reader.windows()
        addrs, names = self.reader.client_addresses(), self.reader.client_names()
        with Vertical(id="drill"):
            yield Static(Text(clients.label(cfg, self.client, names), style="bold"))
            details = Text()
            for field, value in clients.detail_rows(cfg, self.client, addrs, names):
                details.append(f"{field}: ", style="dim")
                details.append(f"{value}\n")
            yield Static(details, id="client-details")
            yield Static(
                "   ".join(
                    f"{w.title}: {self.reader.client_total(self.client, w.since):,}" for w in wins
                )
            )
            yield Static("Blocks by hour:")
            yield Static(heatmap.strip(self.reader.client_heat(self.client)), id="client-hours")
            ref = next((w for w in wins if w.key == "24h"), wins[0])
            yield Static(f"Top blocked domains, {ref.title} (Enter: drill down):")
            table: DataTable[object] = DataTable(id="client-domains", cursor_type="row")
            table.add_columns("#", "Domain", "Count")
            for rank, (domain, n) in enumerate(
                self.reader.client_domains(self.client, ref.since), 1
            ):
                table.add_row(rank, domain, f"{n:,}", key=f"d:{domain}")
            yield table
        yield Footer()  # "esc Exit" on every drill-down screen

    @on(DataTable.RowSelected, "#client-domains")
    def _bt_domain(self, event: DataTable.RowSelected) -> None:
        # Stop here: unhandled, the event bubbles to the app, which opened a second
        # drill-down on top (Esc had to be pressed twice).
        event.stop()
        kind, _, name = (event.row_key.value or "").partition(":")
        if kind == "d" and name:
            self.app.push_screen(DrillScreen(self.reader, name))


class HourScreen(ModalScreen[None]):
    """What was blocked in one hour (Enter on a cell of the Hours view)."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q", "dismiss", "Exit")]

    def __init__(self, reader: Reader, cell: heatmap.Cell, substring: str) -> None:
        super().__init__()
        self.reader, self.cell, self.substring = reader, cell, substring

    def compose(self) -> ComposeResult:
        """Total, devices (``CLIENTS=on``) and top domains."""
        cfg, cell = self.reader.cfg, self.cell
        with Vertical(id="drill"):
            title = (
                f"{fmt_local(cell.start, cfg.tz, '%a %b %d, %H:%M')}"
                f" to {fmt_local(cell.end, cfg.tz, '%H:%M')}: {cell.count or 0:,} blocks"
            )
            yield Static(Text(title, style="bold"), id="hour-title")
            if self.substring:
                yield Static(Text(f"filter: {self.substring}", style="cyan"))
            if cfg.clients_enabled:
                found = self.reader.span_top(cell.start, cell.end, "client", self.substring)
                yield Static(
                    client_links(cfg, found, self.reader.client_names()), id="hour-clients"
                )
            yield Static("Top blocked domains (Enter: drill down):")
            table: DataTable[object] = DataTable(id="hour-domains", cursor_type="row")
            table.add_columns("#", "Domain", "Count")
            rows = self.reader.span_top(cell.start, cell.end, "domain", self.substring)
            for rank, (domain, n) in enumerate(rows, 1):
                table.add_row(rank, domain, f"{n:,}", key=f"d:{domain}")
            yield table
        yield Footer()

    @on(DataTable.RowSelected, "#hour-domains")
    def _bt_domain(self, event: DataTable.RowSelected) -> None:
        event.stop()  # as in ClientScreen
        kind, _, name = (event.row_key.value or "").partition(":")
        if kind == "d" and name:
            self.app.push_screen(DrillScreen(self.reader, name))


class DrillScreen(ModalScreen[None]):
    """Per-domain details."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q", "dismiss", "Exit"),
        Binding("a", "copy_allow", "Copy allow commands"),
        Binding("A", "apply_allow", "Allow / un-allow"),
        Binding("o", "lookup_domain", "Look up"),
    ]

    def __init__(self, reader: Reader, domain: str) -> None:
        super().__init__()
        self.reader, self.domain = reader, domain
        self.allow = allow_commands(reader.cfg, domain)

    def compose(self) -> ComposeResult:
        """Drill-down body, with "esc Exit" in the footer."""
        with Vertical(id="drill"):
            yield from self._bt_body()
        yield Footer()

    def _bt_body(self) -> ComposeResult:
        """Domain details: totals, hourly sparkline, zones, lists, clients, lookup, allow."""
        cfg, d = self.reader.cfg, self.reader.drill(self.domain)
        yield Static(Text(self.domain, style="bold"))
        if d is None:
            yield Static("no data")
            return
        totals = "   ".join(
            f"{w.title}: {self.reader.domain_total(self.domain, w.since):,}"
            for w in self.reader.windows()
        )
        yield Static(totals)
        yield Static("Last 24h, hourly:")
        yield Sparkline(d.hourly, id="drill-spark")
        yield Static(
            f"first seen {fmt_local(d.first_seen, cfg.tz)} · "
            f"last seen {fmt_local(d.last_seen, cfg.tz)}"
        )
        yield Static(
            "Matched blocklist zone(s): " + ", ".join(f"{z} ({n})" for z, n in d.zones[:8])
        )
        if cfg.lists_enabled:
            yield Static(self._bt_lists_text([z for z, _n in d.zones[:4]]), id="drill-lists")
        yield Static("Query types: " + ", ".join(f"{q} {n}" for q, n in d.qtypes[:8]))
        if cfg.clients_enabled:
            found = self.reader.domain_clients(self.domain)
            yield Static(client_links(cfg, found, self.reader.client_names()), id="drill-clients")
        if cfg.lookup_url:
            yield Static(lookup_links(cfg.lookup_url, self.domain), id="drill-lookup")
        yield Static(self._bt_allow_text(), id="drill-allow")

    def _bt_lists_text(self, zones: list[str]) -> Text:
        """Which blocklist(s) hold each matched zone; the one Unbound uses is marked."""
        found = self.reader.zone_lists(zones)
        t = Text("Lists: ")
        for i, zone in enumerate(zones):
            if i:
                t.append("  │  ")
            if len(zones) > 1:
                t.append(f"{zone} → ", style="dim")
            entries = found.get(zone) or []
            if not entries:
                t.append(store_unlisted(), style="yellow")
                continue
            for j, (name, owner, removed) in enumerate(entries):
                if j:
                    t.append(", ")
                label = name + (" (removed)" if removed else "")
                t.append(label, style="bold" if owner else "")
                if owner and len(entries) > 1:
                    t.append(" (used)", style="green")
        return t

    def _bt_allow_text(self) -> Text:
        if self.domain in self.reader.allow_list():
            t = Text("\nAlready in ALLOW_FILE ", style="bold green")
            t.append("(as of the last pull; it takes effect at Unbound's next restart)\n")
            return t
        t = Text("\nAllow it (run on the Firewalla; blocktop never runs these):\n", style="bold")
        if self.allow is None:
            t.append("no safe command for this name (unexpected characters)", style="yellow")
            return t
        now, persistent = self.allow
        t.append("now, until Unbound restarts:\n", style="dim")
        t.append(now + "\n", style="green")
        t.append("persistent (a listed name also needs a list update):\n", style="dim")
        t.append(persistent, style="green")
        t.append("\n[a] copy both", style="dim")
        if cast("BlocktopApp", self.app).manage_allowed:
            t.append("   [A] let blocktop do it", style="dim")
        return t

    def action_lookup_domain(self) -> None:
        """Open the reputation lookup for this domain (``o``)."""
        cast("BlocktopApp", self.app).action_lookup(self.domain)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """``A`` needs list management on and a safe name."""
        if action == "apply_allow":
            return cast("BlocktopApp", self.app).manage_allowed and self.allow is not None
        return True

    def action_apply_allow(self) -> None:
        """Ask, then have the daemon add the name to ALLOW_FILE (or remove it)."""
        app = cast("BlocktopApp", self.app)
        allowed = self.domain not in self.reader.allow_list()
        text = (
            f"Allow {self.domain}?\n\nIt is added to {self.reader.cfg.allow_file} on the "
            "Firewalla and allowed in the running Unbound at once."
            if allowed
            else f"Remove {self.domain} from {self.reader.cfg.allow_file}?\n\n"
            "It is blocked again at Unbound's next restart or update."
        )

        def done(yes: bool | None) -> None:
            if yes:
                app.lm_allow(self.domain, allowed)

        self.app.push_screen(lm.ConfirmScreen(text + "\n\n[y] yes   [n] no"), done)

    def action_copy_allow(self) -> None:
        """Copy both allow commands to the clipboard (OSC 52)."""
        if self.allow is None:
            self.notify("no safe command for this name", severity="warning")
            return
        self.app.copy_to_clipboard("\n".join(self.allow) + "\n")
        self.notify("allow commands copied")


class LiveScreen(Screen[None]):
    """Individual blocks within the last LIVE_WINDOW_MINUTES."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "Back"),
        Binding("f", "follow", "Follow"),
        Binding("slash", "filter", "Filter"),
        Binding("r", "pull", "Pull latest blocks"),
    ]

    def __init__(self, reader: Reader) -> None:
        super().__init__()
        self.reader = reader
        self.following_until = 0
        self._bt_follow_timer: object | None = None
        self._bt_pull_cooldown = Cooldown(PULL_KEY_COOLDOWN)

    def compose(self) -> ComposeResult:
        """Live body."""
        yield Static(id="live-header")
        yield Input(placeholder="filter domain…", id="live-filter")
        yield DataTable(id="live-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        """Set up table and refresh timer."""
        table = self.query_one("#live-table", DataTable)
        table.add_columns(
            "Time",
            "Domain",
            "Type",
            "Zone",
            *(["Client"] if self.reader.cfg.clients_enabled else []),
            "×N",
        )
        box = self.query_one("#live-filter", Input)
        box.display = False
        box.can_focus = False
        table.focus()
        self.set_interval(2, self.refresh_live)
        self._bt_start_follow()

    def refresh_live(self) -> None:
        """Re-query live events and header."""
        cfg, now = self.reader.cfg, self.reader.now()
        st = self.reader.status()
        if self.following_until and now >= self.following_until:
            self._bt_stop_follow("follow auto-stopped")
        flt = self.query_one("#live-filter", Input).value.strip()
        rows = self.reader.live(flt)
        parts = [
            Text(f" Live: last {cfg.live_window_minutes} min ", style="bold reverse")
            + Text(f"  pulled {ago(st.last_success, now)}"),
            Text(f"newest log line {ago(st.newest_event, now)}"),
        ]
        if self.following_until:
            parts.append(Text(f"FOLLOW ({self.following_until - now}s left)", style="bold green"))
        if st.status in {"pulling", "retrying"}:
            parts.append(Text("pulling…", style="yellow"))
        elif st.status in FAILED:
            parts.append(Text(f"pull failed: {st.last_error or st.status}", style="bold red"))
        elif not rows:
            parts.append(Text("no blocks in window (log is current)", style="green"))
        t = join_parts(parts, self.size.width or None)
        self.query_one("#live-header", Static).update(t)

        table = self.query_one("#live-table", DataTable)
        table.clear()
        names = self.reader.client_names() if cfg.clients_enabled else {}
        for ts, domain, zone, qtype, n, client in collapse(rows):
            table.add_row(
                fmt_local(ts, cfg.tz, "%H:%M:%S"),
                domain,
                qtype,
                zone,
                *(
                    [Text(wrap(clients.label(cfg, client, names), LIVE_CLIENT_WIDTH))]
                    if cfg.clients_enabled
                    else []
                ),
                f"×{n}" if n > 1 else "",
                height=None,
            )

    def action_back(self) -> None:
        """Leave (stops follow)."""
        box = self.query_one("#live-filter", Input)
        if box.has_focus:
            box.display = False
            box.can_focus = False
            self.query_one("#live-table", DataTable).focus()
            return
        self._bt_stop_follow(None)
        self.app.pop_screen()

    def action_filter(self) -> None:
        """Show and focus the filter box."""
        box = self.query_one("#live-filter", Input)
        box.can_focus = True
        box.display = True
        box.focus()

    @on(Input.Changed, "#live-filter")
    def _bt_filter_changed(self) -> None:
        self.refresh_live()

    def action_pull(self) -> None:
        """Manual pull; repeat presses within :data:`PULL_KEY_COOLDOWN` are ignored."""
        if not self._bt_pull_cooldown.ready():
            return
        if not self.reader.request_pull("manual"):
            self.notify("database busy or not initialised yet: try again", severity="warning")
            return
        self.notify("pull requested")

    def action_follow(self) -> None:
        """Toggle follow mode."""
        if self.following_until:
            self._bt_stop_follow("follow off")
            return
        self._bt_start_follow()

    def _bt_start_follow(self) -> None:
        """Pull now, then every ``LIVE_POLL_SECONDS`` until ``LIVE_FOLLOW_MAX_MINUTES``."""
        cfg = self.reader.cfg
        self.following_until = self.reader.now() + cfg.live_follow_max_minutes * 60
        self.reader.request_pull("follow")
        self._bt_follow_timer = self.set_interval(
            cfg.live_poll_seconds, lambda: self.reader.request_pull("follow")
        )
        self.notify(
            f"follow on: every {cfg.live_poll_seconds}s for {cfg.live_follow_max_minutes} min"
        )
        self.refresh_live()

    def _bt_stop_follow(self, message: str | None) -> None:
        timer = self._bt_follow_timer
        if timer is not None:
            timer.stop()  # type: ignore[attr-defined]
        self._bt_follow_timer = None
        self.following_until = 0
        if message:
            self.notify(message)


class _Rows:
    """Rows buffered so the column widths are known before the table is first painted.

    ``DataTable`` measures auto-width columns later, when it goes idle; until then it
    paints them only as wide as their headers, which can stay on screen for seconds.
    """

    def __init__(self) -> None:
        self.rows: list[tuple[tuple[object, ...], int, str | None]] = []

    def add_row(self, *cells: object, height: int = 1, key: str | None = None) -> None:
        """Buffer one row (same arguments as ``DataTable.add_row``)."""
        self.rows.append((cells, height, key))

    def fill(self, table: DataTable[object], *labels: str) -> None:
        """Replace ``table``'s columns and rows, giving every column an explicit width."""
        table.clear(columns=True)
        for i, label in enumerate(labels):
            texts = [label, *(str(cells[i]) for cells, _h, _k in self.rows)]
            table.add_column(label, width=max(cell_len(s) for t in texts for s in t.split("\n")))
        for cells, height, key in self.rows:
            table.add_row(*cells, height=height, key=key)


class FilterInput(Input):
    """The ``/`` filter box: while it has focus the footer shows ``esc Back`` (closes and
    clears it), like the Help screen's ``esc Exit``."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "app.clear_filter", "Back")]


# Palette commands removed: Screenshot writes an SVG inside the container (in the web UI it
# opened a blank tab and printed terminal codes over the screen); Quit duplicates `q`;
# Keys duplicates `^k` in the footer.
_HIDDEN_COMMANDS = frozenset({"Screenshot", "Quit", "Keys"})


class WrapLayout(HorizontalLayout):
    """Horizontal layout that starts a new row when the next child would overflow.

    Children are laid out exactly as ``HorizontalLayout`` does (same widths and gaps), then
    cut into rows between children, so a footer entry is never split or pushed off-screen.
    """

    name = "wrap"

    def arrange(
        self, parent: Widget, children: list[Widget], size: Size, greedy: bool = True
    ) -> ArrangeResult:
        """Place ``children`` left to right, wrapping before any child that doesn't fit."""
        placements = super().arrange(parent, children, size, greedy)
        if not placements:
            return placements
        row_height = max(p.region.height for p in placements)
        out: ArrangeResult = []
        x, row, prev_right = 0, 0, 0
        for p in placements:
            width = p.region.width
            gap = p.region.x - prev_right if out else 0  # margin the horizontal layout left
            prev_right = p.region.right
            if out and x + gap + width > size.width:
                row, x, gap = row + 1, 0, 0
            x += gap
            out.append(p._replace(region=Region(x, row * row_height, width, p.region.height)))
            x += width
        return out


class ToggleFooter(Footer):
    """Footer of the main screen: re-lights the toggles that are on (Pause, Group, Expand)
    each time it rebuilds its entries, which would otherwise drop the highlight.

    Entries wrap onto extra rows on narrow screens (``WrapLayout``) instead of running off
    the right edge; the footer grows to as many rows as it needs."""

    DEFAULT_CSS = """
    ToggleFooter { height: auto; overflow: hidden; }
    """

    @property
    def layout(self) -> Layout:
        """Wrap instead of the CSS ``horizontal`` layout the stock footer uses."""
        return WrapLayout()

    async def recompose(self) -> None:
        """Rebuild the entries, then mark the active toggles."""
        await super().recompose()
        mark = getattr(self.app, "_bt_mark_toggle_keys", None)
        if mark is not None:
            mark()


class BlocktopApp(App[None]):
    """Dashboard application."""

    TITLE = "blocktop"
    CSS = """
    #status { height: auto; padding: 0 0; }
    #filter { display: none; }
    #legend { height: 1; color: $text-muted; }
    #switch { height: 1fr; }
    #tops { grid-size: 4; grid-gutter: 0 1; height: 1fr; }
    .col { border: round $primary; height: 1fr; }
    .col DataTable { height: 1fr; }
    #health, #clients, #new, #lists, #hours { height: 1fr; }
    #hours-table { height: 1fr; }
    #lists-table, #lm-table { height: 1fr; }
    #lm-table { display: none; }
    #new-table { height: 1fr; }
    #help-body { max-height: 90%; }
    #drill, #help-body { width: 90; height: auto; border: thick $accent; padding: 1 2;
                         background: $surface; }
    DrillScreen, HelpScreen, ClientScreen, HourScreen { align: center middle; }
    #hour-domains { max-height: 22; }
    #drill-spark { height: 3; }
    #live-table { height: 1fr; }
    /* │ between footer commands, like the view bar; ^p palette already draws its own. */
    FooterKey { border-left: solid $foreground 30%; }
    FooterKey:first-of-type { border-left: none; }
    FooterKey.-command-palette { border-left: vkey $foreground 20%; }
    /* A pressed key's footer entry lights up briefly (see run_action). */
    FooterKey.-pressed { background: $accent; color: $text; text-style: bold; }
    FooterKey.-pressed .footer-key--key { background: $accent; }
    /* Toggles that are on stay lit: Pause (yellow, like the header badge), Group, Expand. */
    FooterKey.-on { background: $warning; color: $background; text-style: bold; }
    FooterKey.-on .footer-key--key { background: $warning; color: $background; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        # Only shown while a widget is maximized (command palette → Maximize); Esc then
        # restores it, like Help's "esc Exit".
        Binding("escape", "restore", "Back"),
        Binding("ctrl+k", "toggle_keys", "Keys"),
        # ^m would be Enter (terminals send the same byte), so full screen is ^f.
        Binding("ctrl+f", "toggle_maximize", "Maximize panel"),
        Binding("q", "quit", "Quit"),
        Binding("r", "pull_now", "Pull latest blocks"),
        Binding("L", "live", "Live blocks"),
        Binding("slash", "filter", "Filter"),
        Binding("p", "pause", "Pause refresh"),
        Binding("w", "next_firewalla", "Next Firewalla"),  # only with several: check_action
        Binding("x", "expand", "Expand all sites"),
        Binding("g", "group", "Group by site"),
        Binding("e", "export", "Export view"),
        Binding("question_mark", "help", "Help"),
        Binding("1", "view('domains')", "Domains", show=False),
        Binding("2", "view('clients')", "Clients", show=False),
        Binding("3", "view('tlds')", "TLDs", show=False),
        Binding("4", "view('health')", "Health", show=False),
        Binding("5", "view('new')", "New", show=False),
        Binding("6", "view('lists')", "Lists", show=False),
        Binding("7", "view('hours')", "Hours", show=False),
        Binding("t", "tags", "List tags", show=False),
        Binding("o", "lookup_row", "Look up domain"),
        Binding("escape", "clear_filter", "Clear", show=False),
        # Blocklist management (LIST_MANAGE=on, Lists view). Only the ones that apply now are
        # enabled and shown: see check_action.
        Binding("m", "lm_mode", "Manage blocklists"),
        Binding("escape", "lm_leave", "Leave manage", show=False),
        Binding("space", "lm_toggle", "Enable / disable list"),
        Binding("a", "lm_add", "Add list"),
        Binding("e", "lm_edit", "Edit list"),
        Binding("d", "lm_delete", "Delete list"),
        Binding("K", "lm_move(-1)", "Move list up"),
        Binding("J", "lm_move(1)", "Move list down"),
        Binding("c", "lm_check", "Check list URL"),
        Binding("u", "lm_update", "Update all blocklists"),
        Binding("s", "lm_update_one", "Update selected blocklist"),
        Binding("U", "lm_update_one", "Update selected blocklist", show=False),
        Binding("D", "lm_dry", "Preview update (dry run)"),
        Binding("T", "lm_schedule", "Update schedule"),
        Binding("F", "lm_force", "Force update all"),
        Binding("R", "lm_reload", "Reload lists from Firewalla"),
    ]

    async def run_action(
        self,
        action: str | ActionParseResult,
        default_namespace: DOMNode | None = None,
        namespaces: Mapping[str, DOMNode] | None = None,
    ) -> bool:
        """Every key binding runs through here: light up its footer entry, then run it."""
        if isinstance(action, str):
            self._bt_flash_key(action)
        return await super().run_action(action, default_namespace, namespaces)

    def _bt_flash_key(self, action: str) -> None:
        """Highlight the footer entry for ``action`` on the current screen for a moment."""
        keys = [k for k in self.screen.query(FooterKey) if k.action == action]
        for key in keys:
            key.add_class("-pressed")
        if keys:
            self.set_timer(KEY_FLASH_SECONDS, lambda: [k.remove_class("-pressed") for k in keys])

    def __init__(self, cfg: Config, surface: str = "tui", start: int = 1) -> None:
        super().__init__()
        # A reader per Firewalla; ``cfg`` and ``reader`` are those of the one on screen.
        self._bt_readers = {c.fw_number: Reader(c) for c in cfg.firewallas}
        self.reader = self._bt_readers[start]
        self.cfg = self.reader.cfg
        self.surface = surface  # "tui" or "web": the web UI has no login (see LIST_MANAGE_WEB)
        self.lm_mode = False  # Lists view shows the blocklists.env table with edit keys
        # queued job (Firewalla number, job id) -> (label, op)
        self._lm_jobs: dict[tuple[int, int], tuple[str, str]] = {}
        self._lm_timer: Timer | None = None
        self.view = "domains"
        self._bt_width = 0  # from the last Resize event; ``self.size`` lags behind it
        self.paused = False
        self.filter = ""
        self._bt_rows: dict[str, list[tuple[str, int]]] = {}
        self._bt_heat: tuple[object, ...] = ()  # what the Hours table was drawn from
        self._bt_pull_base: tuple[int | None, int | None] = (None, None)
        self._bt_pull_deadline = 0
        self._bt_pull_timer: Timer | None = None
        self._bt_pull_cooldown = Cooldown(PULL_KEY_COOLDOWN)
        self._bt_export_cooldown = Cooldown(EXPORT_KEY_COOLDOWN)
        self.grouped = True  # Domains view: collapse to registrable sites by default
        self.list_tags = False  # flat Domains view: show each domain's blocklist
        self._bt_all_open = False  # global expand state
        self._bt_flipped: set[str] = set()  # sites whose state differs from the global one

    # -------------------------------------------------------------- layout

    def compose(self) -> ComposeResult:
        """Dashboard layout."""
        yield Static(id="status")
        yield Static(id="views")
        yield Static(legend_text(), id="legend")
        yield FilterInput(placeholder="filter domains (substring)…", id="filter")
        with ContentSwitcher(initial="tops", id="switch"):
            with Grid(id="tops"):
                # Window set depends only on DAYS_KEEP_DATA: fixed for the process lifetime.
                for w in self.reader.windows():
                    with Vertical(classes="col", id=f"c-{w.key}"):
                        table: DataTable[object] = DataTable(id=f"t-{w.key}", cursor_type="row")
                        table.add_columns("#", "Site / domain", "Count", "")
                        yield table
            yield VerticalScroll(
                Static(
                    "Clients is off (CLIENTS=off).\n\n"
                    "Unbound only sees Firewalla's dnsmasq (127.0.0.1). With CLIENTS=on, "
                    "blocktop also reads Firewalla's dnsmasq ACL log (read-only) and shows "
                    "which device each block came from. It then stores per-device block "
                    "counts: see docs/CONFIG.md before turning it on.",
                    id="clients-msg",
                ),
                id="clients",
            )
            with Vertical(id="health"):
                yield Static(id="health-summary")
                yield DataTable(id="pulls", zebra_stripes=True)
            with Vertical(id="new"):
                yield Static(id="new-summary")
                yield DataTable(id="new-table", cursor_type="row", zebra_stripes=True)
            with Vertical(id="lists"):
                yield Static(id="lists-summary")
                yield DataTable(id="lists-table", cursor_type="row", zebra_stripes=True)
                yield DataTable(id="lm-table", cursor_type="row", zebra_stripes=True)
            with Vertical(id="hours"):
                yield Static(id="hours-summary")
                yield DataTable(id="hours-table", cursor_type="cell", cell_padding=0)
        yield ToggleFooter()

    def on_mount(self) -> None:
        """Build columns and start timers."""
        pulls = self.query_one("#pulls", DataTable)
        pulls.add_columns(
            "Started", "Kind", "OK", "Bytes", "Lines", "Blocks", "Dup", "Errors", "Rotated", "Error"
        )
        self.query_one("#new-table", DataTable).add_columns(
            "#", "Domain", "First blocked", "Last blocked", "Count", ""
        )
        box = self.query_one("#filter", Input)
        box.can_focus = False
        self.query_one("#tops DataTable", DataTable).focus()
        self._bt_apply_layout()
        self.set_interval(1, self._bt_tick_header)
        # Footer shows/hides "esc Back" as soon as a widget is maximized or restored.
        self.watch(self.screen, "maximized", self._bt_maximized_changed, init=False)
        self.set_interval(self.cfg.ui_refresh_seconds, self._bt_auto_refresh)
        self.refresh_data()

    def _bt_apply_layout(self) -> None:
        n = len(self.reader.windows())
        width = self._bt_width or self.size.width or 160
        per_row = n if width >= NARROW else (2 if width >= 70 else 1)
        grid = self.query_one("#tops", Grid)
        grid.styles.grid_size_columns = max(1, min(n, per_row))

    def on_resize(self, event: events.Resize) -> None:
        """Stack columns on narrow terminals."""
        self._bt_width = event.size.width
        self._bt_apply_layout()
        self.refresh_data()

    # ------------------------------------------------------------- refresh

    def _bt_tick_header(self) -> None:
        if self._bt_closing():
            return
        with contextlib.suppress(NoMatches):
            width = self._bt_width or self.size.width or None
            self.query_one("#status", Static).update(
                header_text(
                    self.reader,
                    width,
                    paused=self.paused,
                    others=[r for r in self._bt_readers.values() if r is not self.reader],
                )
            )
        self._bt_mark_toggle_keys()

    def _bt_closing(self) -> bool:
        """The app is shutting down: its screens go before its timers, and a refresh that
        fires in between ended a clean quit with a ``ScreenStackError``."""
        return not self.is_running

    def _bt_auto_refresh(self) -> None:
        if not self.paused:
            with contextlib.suppress(NoMatches):
                self.refresh_data()

    def refresh_data(self) -> None:
        """Reload whichever view is active."""
        if self._bt_closing():
            return
        self._bt_tick_header()
        views = view_bar(self.view, self._bt_key_color())
        if self.paused:
            views.append("  PAUSED", style="bold yellow")
        if self.filter:
            views.append(f"  filter: {self.filter}", style="cyan")
        add_github_link(views, self._bt_width or self.size.width)
        self.query_one("#views", Static).update(views)
        self._bt_mark_toggle_keys()
        self.query_one("#legend", Static).display = self.view in {"domains", "tlds"}
        if self.view in {"domains", "tlds"} or (
            self.view == "clients" and self.cfg.clients_enabled
        ):
            self._bt_refresh_tops()
        elif self.view == "health":
            self._bt_refresh_health()
        elif self.view == "new":
            self._bt_refresh_new()
        elif self.view == "lists":
            self._bt_refresh_lists()
        elif self.view == "hours":
            self._bt_refresh_hours()

    def _bt_key_color(self) -> str:
        """The footer's key colour (theme-dependent), so `1`…`7` match `r`, `q` …."""
        try:
            return self.get_css_variables().get("footer-key-foreground", "") or "#FFA62B"
        except Exception:  # cosmetic only: never break the header
            return "#FFA62B"

    def _bt_is_open(self, site: str) -> bool:
        return self._bt_all_open != (site in self._bt_flipped)

    def _bt_refresh_tops(self) -> None:
        wins = self.reader.windows()
        grid = self.query_one("#tops", Grid)
        cols = max(1, int(grid.styles.grid_size_columns or 1))
        # rank + count + 12-cell bar + cell padding + borders ≈ 31 columns of overhead
        width = self._bt_width or self.size.width or 160
        show_bar = width >= BAR_MIN_WIDTH
        name_width = max(12, width // cols - (31 if show_bar else 19))
        tree = self.view == "domains" and self.grouped
        now = self.reader.now()
        self._bt_rows = {}
        start = self.reader.history_start()
        trend_view = "site" if tree else ("domain" if self.view == "domains" else "tld")
        by_client = self.view == "clients"
        addrs = self.reader.client_addresses() if by_client else {}
        for w in wins:
            span = now - w.since
            # Arrows only when the whole previous period of equal length is in the DB.
            prev = (
                self.reader.counts_between(w.since - span, w.since, trend_view)
                if start is not None and start <= w.since - span and not by_client
                else None
            )
            col = self.query_one(f"#c-{w.key}", Vertical)
            title = f"{w.title} · {self.reader.total(w.since):,} blocked"
            qs = self.reader.qstats(w.since)
            if qs and qs.block_pct is not None and qs.span >= PCT_MIN_COVERAGE * (now - w.since):
                title += f" · {qs.block_pct:.1f}% of queries"
            col.border_title = title
            col.border_subtitle = w.footer
            table = self.query_one(f"#t-{w.key}", DataTable)
            cursor, cursor_key = table.cursor_row, self._bt_cursor_key(table)
            buf = _Rows()
            if tree:
                rows = self._bt_fill_tree(buf, w.since, name_width, show_bar, prev)
            elif by_client:
                rows = self._bt_fill_clients(buf, w.since, name_width, show_bar, addrs)
            else:
                kind = "domain" if self.view == "domains" else "tld"
                rows = self.reader.top(w.since, kind, self.filter)
                peak = rows[0][1] if rows else 0
                tags = (
                    self.reader.owner_names([r[0] for r in rows])
                    if self.list_tags and kind == "domain"
                    else {}
                )
                for rank, (name, n) in enumerate(rows, 1):
                    tag = tags.get(name, "")
                    label = Text(wrap(name, name_width))
                    if tag:
                        last = label.plain.rsplit("\n", 1)[-1]
                        sep = " · " if len(last) + len(tag) + 3 <= name_width else "\n"
                        label.append(f"{sep}{tag}", style="dim cyan")
                    buf.add_row(
                        rank,
                        label,
                        count_cell(n, None if prev is None else prev.get(name, 0)),
                        *([Text(bar(n, peak), style="red")] if show_bar else []),
                        height=label.plain.count("\n") + 1,
                        # "t:" keeps TLD rows out of domain-only actions (o lookup).
                        key=f"{'d' if kind == 'domain' else 't'}:{name}",
                    )
            heading = "Client" if by_client else "Site / domain"
            buf.fill(table, "#", heading, "Count", *([""] if show_bar else []))
            self._bt_rows[w.key] = rows
            if table.row_count:
                try:
                    table.move_cursor(row=table.get_row_index(cursor_key or ""))
                except Exception:
                    table.move_cursor(row=min(cursor, table.row_count - 1))

    def _bt_fill_clients(
        self,
        buf: _Rows,
        since: int,
        name_width: int,
        show_bar: bool,
        addrs: dict[str, tuple[str, str]],
    ) -> list[tuple[str, int]]:
        """Clients view rows: device name (or MAC), network tag, count. Key ``c:<client>``."""
        rows = self.reader.top_clients(since, self.filter)
        peak = rows[0][1] if rows else 0
        names = self.reader.client_names()
        out: list[tuple[str, int]] = []
        for rank, (client, n) in enumerate(rows, 1):
            name = clients.label(self.cfg, client, names)
            special = not clients.is_device(client)
            cell = Text(wrap(name, name_width), style="dim" if special else "")
            net = clients.network_of(self.cfg, *clients.addresses(client, addrs))
            if net:
                last = cell.plain.rsplit("\n", 1)[-1]
                sep = " · " if len(last) + len(net) + 3 <= name_width else "\n"
                cell.append(f"{sep}{net}", style="dim cyan")
            buf.add_row(
                rank,
                cell,
                count_cell(n, None),
                *([Text(bar(n, peak), style="red")] if show_bar else []),
                height=cell.plain.count("\n") + 1,
                key=f"c:{client}",
            )
            out.append((name, n))
        return out

    @staticmethod
    def _bt_cursor_key(table: DataTable[object]) -> str | None:
        if not table.row_count:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None

    def _bt_fill_tree(
        self,
        table: _Rows,
        since: int,
        name_width: int,
        show_bar: bool,
        prev: Counter[str] | None = None,
    ) -> list[tuple[str, int]]:
        """Fill ``table`` with site rows (plus subdomain rows when open); return site totals."""
        groups = self.reader.top_sites(since, self.filter)
        peak = groups[0].total if groups else 0
        for rank, g in enumerate(groups, 1):
            kids = [(d, n) for d, n in g.children if d != g.site]
            opened = self._bt_is_open(g.site)
            mark = ("▾ " if opened else "▸ ") if kids else "  "
            extra = f"  +{len(kids)}" if kids and not opened else ""
            title = wrap(f"{mark}{g.site}{extra}", name_width, "  ")
            table.add_row(
                rank,
                title,
                count_cell(g.total, None if prev is None else prev.get(g.site, 0)),
                *([Text(bar(g.total, peak), style="red")] if show_bar else []),
                height=title.count("\n") + 1,
                key=f"s:{g.site}",
            )
            if not (opened and kids):
                continue
            shown = kids[:MAX_CHILDREN]
            apex = g.total - sum(n for _, n in kids)
            lines = [(g.site, apex)] if apex else []
            lines += shown
            more = len(kids) - len(shown)
            for idx, (dom, n) in enumerate(lines):
                last = idx == len(lines) - 1 and not more
                label = "(apex)" if dom == g.site else dom.removesuffix(f".{g.site}")
                stem = "   " if last else "│  "
                name = wrap(label, max(4, name_width - 3)).replace("\n", f"\n{stem}")
                table.add_row(
                    "",
                    Text(("└─ " if last else "├─ ") + name, style="dim"),
                    f"{n:,}",
                    *([Text(bar(n, peak), style="dark_red")] if show_bar else []),
                    height=name.count("\n") + 1,
                    key=f"d:{dom}",
                )
            if more:
                rest = sum(n for _, n in kids[MAX_CHILDREN:])
                table.add_row(
                    "",
                    Text(f"└─ … {more} more", style="dim"),
                    f"{rest:,}",
                    *([""] if show_bar else []),
                    key=f"m:{g.site}",
                )
        return [(g.site, g.total) for g in groups]

    def _bt_refresh_health(self) -> None:
        cfg, st, now = self.cfg, self.reader.status(), self.reader.now()
        lines = [
            f"Status: {st.status}   consecutive failures: {st.failures}",
            f"Last attempt: {fmt_local(st.last_attempt, cfg.tz)} ({ago(st.last_attempt, now)})",
            f"Last success: {fmt_local(st.last_success, cfg.tz)} ({ago(st.last_success, now)})"
            + ("   ⚠ STALE" if st.stale else ""),
            f"Next pull:    {fmt_local(st.next_pull, cfg.tz)}",
            f"Newest block: {fmt_local(st.newest_event, cfg.tz)} ({ago(st.newest_event, now)})",
            f"Remote rotation: {st.rotation or 'not yet run'}   "
            f"every {cfg.remote_rotate_hours}h or >{cfg.remote_max_mb} MB",
            f"Retention: {cfg.days_keep_data} days   Source: {cfg.fw_user}@{cfg.fw_host}:"
            f"{cfg.remote_log_path}",
        ]
        if cfg.qstats_enabled:
            lines += qstats_lines(self.reader.qstats(0), st.qstats)
        if cfg.allow_list_enabled:
            lines += allow_lines(self.reader.allow_list(), st.allow, cfg.allow_file)
        if cfg.lists_enabled:
            lines += list_lines(self.reader.lists_all(), st.lists, st.lists_checked, now, cfg.tz)
        if cfg.clients_enabled:
            lines += client_lines(self.reader, st, now)
        if self.manage_allowed:
            lines += lm.health_lines(self.reader, now, cfg.tz)
        if st.last_error:
            lines.append(f"Last error: {st.last_error}")
        if st.warnings:
            lines.append(f"Warnings: {st.warnings}")
        self.query_one("#health-summary", Static).update("\n".join(lines))
        table = self.query_one("#pulls", DataTable)
        table.clear()
        for started, _fin, kind, ok, err, b, ln, bl, dup, pe, rot in self.reader.pulls():
            table.add_row(
                fmt_local(int(str(started)), cfg.tz, "%m-%d %H:%M:%S"),
                kind,
                Text("✔", "green") if ok else Text("✘", "red") if ok == 0 else "…",
                f"{int(str(b)):,}",
                ln,
                bl,
                dup,
                pe,
                rot,
                (str(err or ""))[:60],
            )

    def _bt_lists_summary(self, meta: Mapping[str, ListFileRow], st: Status, now: int) -> Text:
        """Header text of the Lists view (counts, dedupe note, list-manager status)."""
        t = Text()
        t.append(" Blocks per blocklist ", style="bold reverse")
        current = [r for r in meta.values() if r.removed is None]
        t.append(f"  {len(current)} lists, {sum(r.zones for r in current):,} zones")
        t.append(f"  │ indexed {ago(st.lists_checked, now)}")
        if st.lists and st.lists != "ok":
            t.append(f"\n {st.lists}", style="yellow")
        if not self.cfg.lists_enabled:
            t.append("\n LISTS_ENABLED=false: list attribution is off", style="yellow")
        elif len(current) > 1 and st.list_dup_zones == 0:
            t.append(
                "\n No zone is in more than one list (update_dns.sh DEDUPE=true): each block is "
                "credited to the first list in blocklists.env that has the domain.",
                style="dim",
            )
        elif st.list_dup_zones:
            t.append(
                f"\n {st.list_dup_zones:,} zones are in more than one list: Unbound uses the "
                "file that sorts last; Overlap = blocks another list also has.",
                style="dim",
            )
        if self.manage_allowed:
            t.append("\n")
            t.append_text(self._lm_status_text(now))
            t.append("   (m to manage)", style="dim")
        return t

    def _bt_refresh_lists(self) -> None:
        cfg, st, now = self.cfg, self.reader.status(), self.reader.now()
        manage_on = self.lm_mode and self.manage_allowed
        self.query_one("#lists-table", DataTable).display = not manage_on
        self.query_one("#lm-table", DataTable).display = manage_on
        if manage_on:
            self._bt_refresh_manage(self.query_one("#lists-summary", Static))
            return
        wins = self.reader.windows()
        table = self.query_one("#lists-table", DataTable)
        if not table.columns:
            table.add_columns(
                "List", *[w.title for w in wins], "Overlap 24h", "Zones", "File updated"
            )
        per_window = {w.key: {c.file: c for c in self.reader.lists_top(w.since)} for w in wins}
        totals = {k: sum(c.blocks for c in v.values()) for k, v in per_window.items()}
        ref = "24h" if "24h" in per_window else wins[0].key
        meta = {r.file: r for r in self.reader.lists_all()}
        files = [r.file for r in meta.values()]
        if self._bt_show_unlisted(per_window, totals):
            files.append("")
        self.query_one("#lists-summary", Static).update(self._bt_lists_summary(meta, st, now))
        cursor_key = self._bt_cursor_key(table)
        table.clear()
        self._bt_rows = {}
        for f in files:
            row = meta.get(f)
            name = row.name if row else store_unlisted()
            if row and row.removed:
                name += " (removed)"
            cells: list[object] = [Text(name, style="yellow" if not row else "")]
            for w in wins:
                c = per_window[w.key].get(f)
                n = c.blocks if c else 0
                share = 100.0 * n / totals[w.key] if totals[w.key] else 0.0
                cells.append(f"{n:,} · {share:.0f}%" if n else "-")
                self._bt_rows.setdefault(w.key, []).append((name, n))
            ov = per_window[ref].get(f)
            cells.append(f"{ov.overlap:,}" if ov and ov.overlap else "-")
            cells.append(f"{row.zones:,}" if row else "")
            cells.append(fmt_local(row.mtime, cfg.tz, "%m-%d %H:%M") if row else "")
            table.add_row(*cells, key=f"l:{f}")
        if table.row_count and cursor_key:
            with contextlib.suppress(Exception):
                table.move_cursor(row=table.get_row_index(cursor_key))

    def _bt_show_unlisted(
        self, per_window: Mapping[str, Mapping[str, ListCount]], totals: Mapping[str, int]
    ) -> bool:
        """The ``(unlisted)`` row appears only if it is at least ``LISTS_UNLISTED_MIN_PCT`` % of
        a window's blocks (0 = whenever it has any). A handful of blocks from a list that was
        installed and removed between two pulls is noise, not something to look at."""
        floor = self.cfg.lists_unlisted_min_pct
        for key, counts in per_window.items():
            c = counts.get("")
            if c is None or not c.blocks:
                continue
            if floor == 0 or (totals[key] and 100.0 * c.blocks / totals[key] >= floor):
                return True
        return False

    def _bt_refresh_new(self) -> None:
        cfg, now = self.cfg, self.reader.now()
        _since, rows = self.reader.newly(self.filter)
        start = self.reader.history_start()
        history = now - start if start else 0
        t = Text()
        t.append(f" First blocked in the last {cfg.new_window_hours}h ", style="bold reverse")
        t.append(f"  {len(rows)} shown (top {cfg.top_n})")
        t.append(f"  │ baseline: {human_span(history) if history else 'none'} of history")
        if history < 2 * cfg.new_window_hours * 3600:
            t.append(
                "\n Not much history yet: most domains will look new until there are more.",
                style="yellow",
            )
        self.query_one("#new-summary", Static).update(t)
        table = self.query_one("#new-table", DataTable)
        cursor_key = self._bt_cursor_key(table)
        buf = _Rows()
        peak = rows[0][2] if rows else 0
        name_width = max(20, (self._bt_width or self.size.width or 160) - 80)
        for rank, (domain, first, last, n) in enumerate(rows, 1):
            name = wrap(domain, name_width)
            buf.add_row(
                rank,
                name,
                f"{fmt_local(first, cfg.tz, '%m-%d %H:%M')} ({ago(first, now)})",
                f"{fmt_local(last, cfg.tz, '%m-%d %H:%M')} ({ago(last, now)})",
                f"{n:,}",
                Text(bar(n, peak), style="red"),
                height=name.count("\n") + 1,
                key=f"d:{domain}",
            )
        buf.fill(table, "#", "Domain", "First blocked", "Last blocked", "Count", "")
        self._bt_rows = {"new": [(d, n) for d, _f, _l, n in rows]}
        if table.row_count and cursor_key:
            with contextlib.suppress(Exception):  # row gone: cursor stays where it was
                table.move_cursor(row=table.get_row_index(cursor_key))

    def _bt_refresh_hours(self) -> None:
        """Hours view: a row per day, a column per hour, the brighter the more blocks."""
        days = self.reader.heat(self.filter)
        numbers = (self._bt_width or self.size.width or 160) >= HEAT_NUMBERS_WIDTH
        self._bt_rows = {
            f"{day.day}": [
                (f"{hour:02}:00", cell.count)
                for hour, cell in enumerate(day.cells)
                if cell and cell.count is not None
            ]
            for day in days
        }
        drawn = (numbers, days)
        if self._bt_heat == drawn:
            return  # nothing new: leave the cursor and the scroll position alone
        self._bt_heat = drawn
        average, top = heatmap.averages(days, self.reader.now()), heatmap.scale(days)
        self.query_one("#hours-summary", Static).update(self._bt_hours_summary(average))
        table = self.query_one("#hours-table", DataTable)
        cursor = table.cursor_coordinate
        table.clear(columns=True)
        table.add_column("", width=11)
        for hour in range(heatmap.HOURS):
            narrow = f"{hour:02}" if hour % 2 == 0 else ""  # all of them would run together
            table.add_column(f"{hour:>4}" if numbers else narrow, width=5 if numbers else 2)
        table.add_column(Text("Total", justify="right"), width=10)
        rows: list[tuple[str, str, list[float | None], str]] = [
            ("average", "a:", average, f"{sum(n or 0 for n in average):,.0f}")
        ]
        rows += [
            (
                f"{day.day:%a %b %d}",
                f"h:{day.day}",
                [cell.count if cell else None for cell in day.cells],
                f"{day.total:,}",
            )
            for day in days
        ]
        for label, key, counts, total in rows:
            shades = [heatmap.cell_text(n, top, numbers=numbers) for n in counts]
            table.add_row(Text(label), *shades, Text(total, justify="right"), key=key)
        table.move_cursor(row=min(cursor.row, len(rows) - 1), column=cursor.column)

    @staticmethod
    def _bt_hours_summary(average: list[float | None]) -> Text:
        t = Text()
        t.append(" Blocks by hour ", style="bold reverse")
        known = [(n, hour) for hour, n in enumerate(average) if n is not None]
        if known:
            (most, busy), (least, quiet) = max(known), min(known)
            t.append(f"  busiest: {busy:02}:00 (average {most:,.0f})")
            t.append(f"  │ quietest: {quiet:02}:00 ({least:,.0f})")
        t.append("  │ ")
        for shade in range(1, heatmap.LEVELS + 1):
            t.append(heatmap.GLYPHS[shade] * 2, style=heatmap.COLORS[shade])
        t.append(" few to many   · no data   ", style="dim")
        t.append("Enter", style="bold")
        t.append(" what was blocked in that hour", style="dim")
        return t

    @on(DataTable.CellSelected, "#hours-table")
    def _bt_hour(self, event: DataTable.CellSelected) -> None:
        """Open the hour under the cursor."""
        kind, _, day_s = (event.cell_key.row_key.value or "").partition(":")
        hour = event.coordinate.column - 1
        if kind != "h" or not 0 <= hour < heatmap.HOURS:
            return
        day = next((d for d in self.reader.heat(self.filter) if str(d.day) == day_s), None)
        cell = day.cells[hour] if day else None
        if cell is None or cell.count is None:
            self.notify("no data for that hour")
            return
        self.push_screen(HourScreen(self.reader, cell, self.filter))

    # ------------------------------------------------------------- actions

    def action_view(self, view: str) -> None:
        """Switch view."""
        self.view = view
        target = {
            "domains": "tops",
            "tlds": "tops",
            "clients": "tops" if self.cfg.clients_enabled else "clients",
            "health": "health",
            "new": "new",
            "lists": "lists",
            "hours": "hours",
        }
        self.query_one("#switch", ContentSwitcher).current = target[view]
        if view == "new":
            self.query_one("#new-table", DataTable).focus()
        elif view == "lists":
            self.query_one("#lists-table", DataTable).focus()
        elif view == "hours":
            self.query_one("#hours-table", DataTable).focus()
        elif target[view] == "tops":
            self.query_one("#tops DataTable", DataTable).focus()
        self.refresh_data()

    def action_next_firewalla(self) -> None:
        """Show the next Firewalla in the same view, with the same filter and grouping."""
        numbers = list(self._bt_readers)
        at = numbers.index(self.cfg.fw_number)
        self.reader = self._bt_readers[numbers[(at + 1) % len(numbers)]]
        self.cfg = self.reader.cfg
        # These belong to the one just left. A pull requested there goes on without the toast.
        if self._bt_pull_timer is not None:
            self._bt_pull_timer.stop()
            self._bt_pull_timer = None
        self._bt_pull_cooldown = Cooldown(PULL_KEY_COOLDOWN)
        self.lm_mode = False
        self.action_view(self.view)
        self.refresh_bindings()

    def action_pull_now(self) -> None:
        """Request a pull and stay on the current view; refresh when the daemon finishes it.

        While a requested pull is still pending, or within :data:`PULL_KEY_COOLDOWN` of the
        last press, ``r`` does nothing: no duplicate request and no stacked notifications.
        """
        if self._bt_pull_timer is not None or not self._bt_pull_cooldown.ready():
            return
        if not self.reader.request_pull("manual"):
            self.notify(
                "database busy or not initialised yet: is the daemon running?", severity="warning"
            )
            return
        st = self.reader.status()
        self._bt_pull_base = (st.last_attempt, st.last_success)
        self._bt_pull_deadline = self.reader.now() + PULL_WAIT_SECONDS
        self.notify("pull requested")
        self._bt_pull_timer = self.set_interval(1, self._bt_poll_pull)

    def _bt_poll_pull(self) -> None:
        """Watch for the requested pull to finish, then refresh and report the outcome."""
        st = self.reader.status()
        done = (st.last_attempt, st.last_success) != self._bt_pull_base
        if not done and self.reader.now() < self._bt_pull_deadline:
            return
        if self._bt_pull_timer is not None:
            self._bt_pull_timer.stop()
            self._bt_pull_timer = None
        if not done:
            self.notify("pull still pending: is the daemon running?", severity="warning")
            return
        self.refresh_data()
        if st.last_error and st.last_attempt != st.last_success:
            self.notify(f"pull failed: {st.last_error[:80]}", severity="error")
        else:
            self.notify("pull complete")

    def action_live(self) -> None:
        """Open the live window (which starts following). No-op if it is already open."""
        if isinstance(self.screen, LiveScreen):
            return  # a second copy would leave its own follow timer behind
        self.push_screen(LiveScreen(self.reader))

    def action_filter(self) -> None:
        """Show the filter box."""
        box = self.query_one("#filter", Input)
        box.can_focus = True
        box.styles.display = "block"
        box.focus()

    @on(Input.Submitted, "#filter")
    @on(Input.Changed, "#filter")
    def _bt_filter_changed(self, event: Input.Changed | Input.Submitted) -> None:
        self.filter = event.value.strip()
        self.refresh_data()

    def action_clear_filter(self) -> None:
        """Hide and clear the filter (in manage mode Esc leaves manage mode instead)."""
        if self.lm_mode:
            self.action_lm_leave()
            return
        box = self.query_one("#filter", Input)
        box.value = ""
        box.styles.display = "none"
        box.can_focus = False
        self.filter = ""
        self.query_one("#tops DataTable", DataTable).focus()
        self.refresh_data()

    def action_pause(self) -> None:
        """Toggle auto-refresh."""
        self.paused = not self.paused
        self.refresh_data()

    def get_system_commands(self, screen: Screen[object]) -> Iterable[SystemCommand]:
        """Textual's palette commands minus :data:`_HIDDEN_COMMANDS`."""
        for command in super().get_system_commands(screen):
            if command.title not in _HIDDEN_COMMANDS:
                yield command

    @property
    def manage_allowed(self) -> bool:
        """List management is on, and (in the web UI, which has no login) allowed there."""
        return self.cfg.list_manage and (self.surface != "web" or self.cfg.list_manage_web)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """``esc Back`` exists only while a widget is maximized; otherwise Esc falls through
        to the hidden ``clear_filter`` binding. List-management keys exist only in the Lists
        view (``m`` to enter, the rest inside manage mode)."""
        if action == "restore":
            return self.screen.maximized is not None
        if action == "next_firewalla":
            # Not over another screen (Live): it has a reader of its own.
            return self.cfg.several and self.screen is self.screen_stack[0]
        if action.startswith("lm_"):
            return self._lm_action_enabled(action)
        return not (action == "export" and self.lm_mode and self.view == "lists")  # `e` edits

    def _lm_action_enabled(self, action: str) -> bool:
        on_main = self.screen is self.screen_stack[0] and self.view == "lists"
        if not (on_main and self.manage_allowed):
            return False
        if action == "lm_mode":
            return not self.lm_mode
        # `u` and `s` also start a run from the read-only status view
        return self.lm_mode or action in ("lm_update", "lm_update_one", "lm_schedule")

    def _bt_maximized_changed(self, _value: object) -> None:
        self.refresh_bindings()  # "esc Back" appears / goes
        self._bt_mark_toggle_keys()  # "^f Maximize" lit while maximized

    def action_restore(self) -> None:
        """Restore the maximized widget (Textual also does this on Esc by itself)."""
        self.screen.minimize()

    def action_toggle_maximize(self) -> None:
        """Maximize the focused widget, or restore it if one is maximized (``^f``)."""
        if self.screen.maximized is not None:
            self.screen.minimize()
        else:
            self.screen.action_maximize()
        self.call_after_refresh(self._bt_mark_toggle_keys)

    def action_toggle_keys(self) -> None:
        """Show or hide the keys panel (command palette → Keys) with ``^k``."""
        if self.screen.query("HelpPanel"):
            self.action_hide_help_panel()
        else:
            self.action_show_help_panel()
        self.call_after_refresh(self._bt_mark_toggle_keys)

    def _bt_mark_toggle_keys(self) -> None:
        """Light the footer entries of toggles that are on: Pause while paused, Group while
        grouped by site, Expand while every site is expanded (only meaningful grouped).
        Re-applied on every refresh and header tick, because the footer rebuilds its
        entries whenever the bindings change."""
        on = {
            "toggle_keys": bool(self.screen.query("HelpPanel")),
            "toggle_maximize": self.screen.maximized is not None,
            "pause": self.paused,
            "group": self.grouped,
            "expand": self.grouped and self._bt_all_open,
        }
        for key in self.screen.query(FooterKey):
            if key.action in on:
                key.set_class(on[key.action], "-on")

    def action_help(self) -> None:
        """Show help."""
        self.push_screen(HelpScreen())

    @on(DataTable.RowSelected)
    def _bt_drill(self, event: DataTable.RowSelected) -> None:
        if event.data_table.screen is not self.screen_stack[0]:
            return  # a table on a drill-down screen: that screen handles it
        if self.view not in {"domains", "new", "clients"} or event.data_table.id in {"pulls"}:
            return
        key = event.row_key.value or ""
        kind, _, name = key.partition(":")
        if kind == "c":
            self.push_screen(ClientScreen(self.reader, name))
        elif kind == "s":
            self._bt_toggle_site(name)
        elif kind == "d" and name:
            self.push_screen(DrillScreen(self.reader, name))

    def _bt_toggle_site(self, site: str) -> None:
        """Open or close one site (Enter on a site row)."""
        self._bt_flipped ^= {site}
        self.refresh_data()

    def action_expand(self) -> None:
        """Expand or collapse every site."""
        self._bt_all_open = not self._bt_all_open
        self._bt_flipped.clear()
        self.refresh_data()

    def action_client(self, client: str) -> None:
        """Open the client screen (clickable client names in the domain drill-down)."""
        if clients.is_device(client):
            self.push_screen(ClientScreen(self.reader, client))

    def action_lookup(self, domain: str) -> None:
        """Open ``LOOKUP_URL`` for ``domain``: new browser tab in the web UI; in a terminal the
        link is copied (OSC 52) and shown, since the container has no browser."""
        url = lookup_url(self.cfg.lookup_url, domain)
        if url is None:
            self.notify("lookups are off (LOOKUP_URL) or the name is unusual", severity="warning")
            return
        self._bt_open_link(url)

    def action_github(self) -> None:
        """Open the author's GitHub page."""
        self._bt_open_link(GITHUB_URL)

    def _bt_open_link(self, url: str) -> None:
        """New browser tab in the web UI; copy and show the link in a terminal."""
        if self.is_web:
            self.open_url(url, new_tab=True)
            return
        self.copy_to_clipboard(url)
        self.notify(f"link copied: {url}", timeout=8)

    def action_lookup_row(self) -> None:
        """``o``: look up the highlighted site or domain in the focused table."""
        table = self.focused if isinstance(self.focused, DataTable) else None
        key = self._bt_cursor_key(table) if table is not None else None
        kind, _, name = (key or "").partition(":")
        if kind in {"s", "d"} and name:
            self.action_lookup(name)
        elif kind == "t":
            self.notify("lookups work on sites and domains, not TLDs", severity="warning")
        else:
            self.notify("highlight a site or domain first", severity="warning")

    def action_tags(self) -> None:
        """Toggle blocklist tags on rows of the flat Domains view."""
        self.list_tags = not self.list_tags
        if self.list_tags and self.grouped:
            self.notify("list tags show in the flat list: press g")
        self.refresh_data()

    def action_group(self) -> None:
        """Toggle grouped-by-site vs flat full-domain list."""
        self.grouped = not self.grouped
        self.refresh_data()

    # ------------------------------------------------- blocklist management
    # Every key queues a job; the daemon's worker runs it over SSH and the UI polls the result.

    def _lm_snapshot(self) -> ManageSnapshot:
        return self.reader.manage_snapshot()

    def _lm_selected(self) -> listmgr.EnvLine | None:
        """The env-file list under the cursor (enabled or catalog)."""
        table = self.query_one("#lm-table", DataTable)
        key = self._bt_cursor_key(table)
        if not key or not key.startswith("lm:") or key.startswith("lm:err:"):
            return None
        name = key[3:]
        return next((ln for ln in self._lm_snapshot().lines if ln.name == name), None)

    def action_lm_mode(self) -> None:
        """Enter manage mode: the Lists view shows blocklists.env instead of block counts."""
        self.lm_mode = True
        self.refresh_bindings()
        self.refresh_data()
        self.query_one("#lm-table", DataTable).focus()

    def action_lm_leave(self) -> None:
        """Back to the block-count table."""
        if not self.lm_mode:
            return
        self.lm_mode = False
        self.refresh_bindings()
        self.refresh_data()
        self.query_one("#lists-table", DataTable).focus()

    def _lm_queue(
        self, kind: str, params: dict[str, object], detail: str, op: str = ""
    ) -> int | None:
        jid = self.reader.queue_job(kind, params, detail, source=self.surface)
        if jid is None:
            self.notify("could not queue the job (database busy or not ready, or already running)",
                        severity="warning")  # fmt: skip
            return None
        self._lm_jobs[self.cfg.fw_number, jid] = (detail, op)
        if self._lm_timer is None:
            self._lm_timer = self.set_interval(0.3, self._lm_poll)
        return jid

    def _lm_edit_job(self, params: dict[str, object]) -> None:
        self._lm_queue("edit", params, manage.describe_edit(params), str(params["op"]))

    def _lm_poll(self) -> None:
        """Report finished jobs; stop polling once none are waiting."""
        for (number, jid), (detail, _op) in list(self._lm_jobs.items()):
            reader = self._bt_readers[number]
            job = reader.job(jid)
            if job is None or job.state in ("queued", "running"):
                continue
            del self._lm_jobs[number, jid]
            label = detail if reader is self.reader else f"{reader.cfg.fw_name}: {detail}"
            res = json.loads(job.result or "{}")
            if job.state == "failed":
                self.notify(f"{label}: {res.get('error', 'failed')}", severity="error", timeout=10)
            elif job.kind == "check_url":
                self.notify(f"{label}: usable list, {res.get('domains', 0):,} domains")
            elif job.kind in ("schedule", "allow"):
                self.notify(f"{label}: {res.get('message', 'done')}", timeout=10)
            elif job.kind == "edit" and res.get("changed"):
                self.notify(f"{label}: saved. Press u to apply it.")
            self.refresh_data()
        if not self._lm_jobs and self._lm_timer is not None:
            self._lm_timer.stop()
            self._lm_timer = None

    def action_lm_toggle(self) -> None:
        """Enable or disable the highlighted list (comments it in or out of the file)."""
        if (ln := self._lm_selected()) is not None:
            self._lm_edit_job({"op": "toggle", "name": ln.name, "enabled": ln.kind != "list"})

    def action_lm_move(self, step: int) -> None:
        """Move the highlighted list up or down; order decides who is credited for shared
        domains (DEDUPE)."""
        if (ln := self._lm_selected()) is not None:
            self._lm_edit_job({"op": "move", "name": ln.name, "step": step})

    def action_lm_add(self) -> None:
        """Add a blocklist (with an optional download check)."""

        def done(fields: dict[str, str] | None) -> None:
            if fields:
                self._lm_edit_job({"op": "add", **fields})

        self.push_screen(lm.EditScreen(self.reader), done)

    def action_lm_edit(self) -> None:
        """Change the highlighted list's URL or output file."""
        ln = self._lm_selected()
        if ln is None:
            return

        def done(fields: dict[str, str] | None) -> None:
            if not fields:
                return
            changes = {k: v for k, v in (("url", fields["url"]), ("output", fields["output"]))
                       if v and v != getattr(ln, k)}  # fmt: skip
            if changes:
                self._lm_edit_job({"op": "edit", "name": ln.name, **changes})

        self.push_screen(
            lm.EditScreen(self.reader, name=ln.name, url=ln.url, output=ln.output, adding=False),
            done,
        )

    def action_lm_delete(self) -> None:
        """Remove the highlighted list from blocklists.env (its file goes at the next update)."""
        ln = self._lm_selected()
        if ln is None:
            return

        def done(yes: bool | None) -> None:
            if yes:
                self._lm_edit_job({"op": "delete", "name": ln.name})

        self.push_screen(
            lm.ConfirmScreen(
                f"Delete [b]{ln.name}[/b] from blocklists.env?\n\nIts list file is removed at "
                "the next update. A backup of blocklists.env is kept."
            ),
            done,
        )

    def action_lm_check(self) -> None:
        """Download the highlighted list's URL on the Firewalla and say if it is usable."""
        if (ln := self._lm_selected()) is not None:
            self.notify(f"checking {ln.name}…")
            self._lm_queue("check_url", {"url": ln.url}, f"check {ln.name}")

    def action_lm_reload(self) -> None:
        """Re-read blocklists.env and the status from the Firewalla now."""
        self._lm_queue("refresh", {}, "reload")

    def action_lm_update(self) -> None:
        """Update every enabled list (or show the run that is already going)."""
        self._lm_start_update({}, "update all lists")

    def _lm_selected_any_view(self) -> listmgr.EnvLine | None:
        """The highlighted list: from the env table in manage mode, else the block-count
        row (matched to its env line by output file)."""
        if self.lm_mode:
            return self._lm_selected()
        key = self._bt_cursor_key(self.query_one("#lists-table", DataTable))
        if not key or not key.startswith("l:") or not key[2:]:
            return None
        return next(
            (
                ln
                for ln in self._lm_snapshot().lines
                if ln.kind == "list" and ln.output and Path(ln.output).name == key[2:]
            ),
            None,
        )

    def action_lm_update_one(self) -> None:
        """Update only the highlighted list; the others use their cached copy."""
        ln = self._lm_selected_any_view()
        if ln is None or ln.kind != "list":
            self.notify("highlight an enabled list first", severity="warning")
            return
        self._lm_start_update({"only": [ln.name]}, f"update {ln.name}")

    def action_lm_schedule(self) -> None:
        """Set or remove the script's automatic-update schedule (its own cron entry)."""
        st = self._lm_snapshot().status
        self.push_screen(
            lm.ScheduleScreen(st.schedule_cron if st else None, st.schedule_live if st else True),
            self._lm_schedule_chosen,
        )

    def _lm_schedule_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            return
        kind, cron = choice
        if kind == "set":
            self._lm_queue("schedule", {"cron": cron}, f"schedule {cron}", "schedule")
        else:
            self._lm_queue("schedule", {}, "schedule off", "schedule")

    def lm_allow(self, domain: str, allowed: bool) -> None:
        """Queue adding ``domain`` to ALLOW_FILE (and live), or removing its entry."""
        verb = "allow" if allowed else "unallow"
        self._lm_queue("allow", {"domain": domain, "allowed": allowed}, f"{verb} {domain}", "allow")

    def action_lm_dry(self) -> None:
        """Download and build everything but install nothing."""
        self._lm_start_update({"dry_run": True}, "dry run")

    def action_lm_force(self) -> None:
        """Update even if nothing looks changed."""
        self._lm_start_update({"force": True}, "update all lists (force)")

    def _lm_start_update(self, params: dict[str, object], label: str) -> None:
        job = self.reader.active_job("update")
        if job is not None:
            jid, label = job.id, job.detail or label
        else:
            jid_or_none = self._lm_queue("update", params, label)
            if jid_or_none is None:
                return
            jid = jid_or_none
            del self._lm_jobs[self.cfg.fw_number, jid]  # the run screen reports it, not a toast
        snap = self._lm_snapshot()
        names = [ln.name for ln in snap.lines if ln.kind == "list"]
        typical = self._lm_typical_seconds()
        self.push_screen(
            lm.RunScreen(self.reader, jid, names, typical, params), self._lm_run_closed
        )

    def _lm_run_closed(self, apply: dict[str, object] | None) -> None:
        """Back from the run screen; ``apply`` is set when a dry run was approved."""
        self.refresh_data()
        if apply is not None:
            only = apply.get("only")
            label = (
                "update " + ",".join(str(n) for n in only)
                if isinstance(only, list) and only
                else "update all lists"
            )
            self._lm_start_update(apply, label)

    def _lm_typical_seconds(self) -> int | None:
        """How long the last full, successful update took (for the "typical" hint)."""
        for j in self.reader.recent_jobs("update", 8):
            if j.state == "done" and j.detail.startswith("update all") and j.started and j.finished:
                return j.finished - j.started
        return None

    def _lm_status_text(self, now: int) -> Text:
        job = self.reader.active_job("update")
        return lm.status_line(
            self._lm_snapshot(),
            now,
            self.cfg.tz,
            dirty=bool(self.reader.meta("lm_dirty")),
            job=job,
            phase=self.reader.job_phase(job.id) if job else "",
        )

    def _bt_refresh_manage(self, summary: Static) -> None:
        """Manage mode: the blocklists.env table plus the status line."""
        now = self.reader.now()
        snap = self._lm_snapshot()
        t = Text(" Manage blocklists ", style="bold reverse")
        t.append(
            "  space on/off  a add  e edit  d delete  J/K move  c check  u update  Esc back",
            style="dim",
        )
        t.append("\n")
        t.append_text(self._lm_status_text(now))
        summary.update(t)
        table = self.query_one("#lm-table", DataTable)
        cursor_key = self._bt_cursor_key(table)
        labels, rows = lm.config_rows(snap, self._bt_width or self.size.width or 160)
        buf = _Rows()
        for key, cells in rows:
            buf.add_row(*cells, key=key)
        buf.fill(table, *labels)
        if table.row_count and cursor_key:
            with contextlib.suppress(Exception):
                table.move_cursor(row=table.get_row_index(cursor_key))

    def action_export(self) -> None:
        """Write the current view to CSV and JSON under the exports dir (rate-limited)."""
        if not self._bt_export_cooldown.ready():
            return
        allowed = {"domains", "tlds", "new", "lists", "hours"} | (
            {"clients"} if self.cfg.clients_enabled else set()
        )
        if self.view not in allowed:
            self.notify(
                "export works in every view but Health (Clients: with CLIENTS=on)",
                severity="warning",
            )
            return
        out_dir = self.cfg.export_dir
        try:
            out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            base = out_dir / f"blocktop-{self.view}-{export_stamp(self.reader.now(), self.cfg.tz)}"
            records = [
                {"window": key, "rank": i, "name": name, "count": n}
                for key, rows in self._bt_rows.items()
                for i, (name, n) in enumerate(rows, 1)
            ]
            with base.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=["window", "rank", "name", "count"])
                writer.writeheader()
                writer.writerows(records)
            base.with_suffix(".json").write_text(json.dumps(records, indent=2), "utf-8")
        except OSError as exc:
            self.notify(f"export failed: {exc.strerror}", severity="error")
            return
        self.notify(f"exported {base.name}.csv/.json")


def export_stamp(ts: int, tz: ZoneInfo) -> str:
    """Local time for export file names, with its UTC offset: without it, the hour repeated
    when DST ends gave the same name twice and the later export overwrote the earlier one."""
    return datetime.fromtimestamp(ts, tz).strftime("%Y%m%d-%H%M%S%z")


def run(cfg: Config, surface: str = "tui", start: int = 1) -> None:
    """Run the TUI (``surface`` ``"web"`` when served to a browser), showing Firewalla ``start``."""
    BlocktopApp(cfg, surface, start).run()
