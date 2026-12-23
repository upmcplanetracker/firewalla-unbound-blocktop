"""Blocklist management through ``update_dns.sh`` (firewalla-huge-blocklists v3.2.0+).

blocktop is a remote control: the script stays on the Firewalla and owns the
``blocklists.env`` grammar and every root-side safety step (config test with a throwaway
Unbound, atomic install, rollback). Nothing here re-implements them. Python-side checks (see
:mod:`blocktop.envfile`) exist only for instant feedback; ``--validate`` is authoritative.

Security: user text (URLs, names) reaches the Firewalla only as file bytes on stdin. Command
strings contain the configured script and file paths (validated, quoted), list names that match
``NAME_RE``, integers and fixed flags.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from blocktop import allow, envfile, schedule
from blocktop.config import DEFAULT_LIST_ENV, Config
from blocktop.remote import Remote, RemoteError

SCHEMA = 1  # the script's JSON "schema"; a higher number means a newer, unknown shape
PROGRESS_PREFIX = "##PROGRESS "
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_ENV_BYTES = 256 * 1024
# --check-url: blocktop waits CHECK_TIMEOUT seconds; the script is told to give up well before
# (CHECK_TRIES attempts of CHECK_PER_TRY seconds, CHECK_DELAY apart). With the script's own
# defaults (3 x 600 s) it kept downloading on the Firewalla after blocktop gave up, and a retry
# started a second download beside it. Scripts before 3.2.6 ignore CHECK_MAX_TIME.
CHECK_TIMEOUT = 180
CHECK_TRIES = 2
CHECK_DELAY = 5
CHECK_PER_TRY = (CHECK_TIMEOUT - 30 - (CHECK_TRIES - 1) * CHECK_DELAY) // CHECK_TRIES


class ListMgrError(Exception):
    """A list-management operation failed; the message is safe to show in the UI."""


def mask_url(url: str) -> str:
    """``scheme://host/path`` with credentials and query hidden (tokens live there)."""
    try:
        p = urlsplit(url)
    except ValueError:
        return "(invalid url)"
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    out = f"{p.scheme}://{host}{p.path}"
    return out + "?…" if p.query else out


@dataclass(frozen=True, slots=True)
class ListRow:
    """One list as reported by ``--status --json``."""

    name: str
    url: str
    output: str
    enabled: bool
    last_success: int
    entries: int
    age_days: int | None
    stale: bool
    result: str


@dataclass(frozen=True, slots=True)
class ListsStatus:
    """``--status --json`` (read-only, no root)."""

    version: str
    env_file: str
    env_errors: int
    unbound_running: bool
    last_run_ts: int
    last_run_result: str
    pending_install: bool
    rolled_back: bool
    running: bool
    schedule_cron: str | None
    schedule_live: bool
    stale_days: int
    lists: tuple[ListRow, ...]

    @property
    def by_name(self) -> dict[str, ListRow]:
        return {r.name: r for r in self.lists}


@dataclass(frozen=True, slots=True)
class EnvLine:
    """One line of ``--list-env``."""

    line: int
    kind: str  # list | disabled | error | comment | blank
    name: str = ""
    url: str = ""
    output: str = ""
    description: str = ""
    error: str = ""


@dataclass(frozen=True, slots=True)
class Validation:
    """``--validate``: ``ok`` is False when any line is invalid."""

    ok: bool
    enabled: int
    errors: tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class UrlCheck:
    """``--check-url``."""

    ok: bool
    url: str
    size: int
    html: bool
    domains: int
    formats: dict[str, int]
    sample: tuple[str, ...]
    reason: str


@dataclass(slots=True)
class ApplyResult:
    """Outcome of :meth:`ListManager.apply_env`."""

    ok: bool
    message: str = ""
    errors: list[tuple[int, str]] = field(default_factory=list)
    backup: str = ""


def _load(raw: bytes | str, what: str) -> dict[str, Any]:
    if isinstance(raw, bytes):
        # json.loads(bytes) raises on invalid UTF-8; a byte from blocklists.env (a Latin-1
        # comment shows up as a description) must not make the whole reply unreadable.
        raw = raw.decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ListMgrError(f"{what}: not JSON (is update_dns.sh v3.2.0 or newer?)") from exc
    if not isinstance(data, dict) or not isinstance(data.get("schema"), int):
        raise ListMgrError(f"{what}: unexpected output (update the script to v3.2.0+)")
    if data["schema"] > SCHEMA:
        raise ListMgrError(f"{what}: script is newer than this blocktop (schema {data['schema']})")
    return data


def _int(v: object, default: int = 0) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def parse_status(raw: bytes | str) -> ListsStatus:
    """Parse ``--status --json``."""
    d = _load(raw, "status")
    unbound, last, sched = d.get("unbound") or {}, d.get("last_run") or {}, d.get("schedule") or {}
    rows = tuple(
        ListRow(
            name=str(r.get("name", "")),
            url=str(r.get("url", "")),
            output=str(r.get("output", "")),
            enabled=bool(r.get("enabled", True)),
            last_success=_int(r.get("last_success")),
            entries=_int(r.get("entries")),
            age_days=r["age_days"] if isinstance(r.get("age_days"), int) else None,
            stale=bool(r.get("stale", False)),
            result=str(r.get("result", "")),
        )
        for r in d.get("lists") or []
        if isinstance(r, dict)
    )
    return ListsStatus(
        version=str(d.get("version", "")),
        env_file=str(d.get("env_file", "")),
        env_errors=_int(d.get("env_errors")),
        unbound_running=bool(unbound.get("running", False)),
        last_run_ts=_int(last.get("ts")),
        last_run_result=str(last.get("result", "")),
        pending_install=bool(d.get("pending_install", False)),
        rolled_back=bool(d.get("rolled_back", False)),
        running=bool(d.get("running", False)),
        schedule_cron=sched.get("cron") if isinstance(sched.get("cron"), str) else None,
        schedule_live=bool(sched.get("live", False)),
        stale_days=_int(d.get("stale_days"), 8),
        lists=rows,
    )


def status_from_dict(d: dict[str, Any]) -> ListsStatus:
    """Rebuild a :class:`ListsStatus` from ``dataclasses.asdict`` output (the stored snapshot)."""
    rows = tuple(ListRow(**r) for r in d.get("lists", []))
    fields = {k: v for k, v in d.items() if k not in ("lists", "at")}
    return ListsStatus(**fields, lists=rows)


def parse_list_env(raw: bytes | str) -> list[EnvLine]:
    """Parse ``--list-env``."""
    d = _load(raw, "list-env")
    return [
        EnvLine(
            line=_int(r.get("line")),
            kind=str(r.get("kind", "")),
            name=str(r.get("name", "")),
            url=str(r.get("url", "")),
            output=str(r.get("output", "")),
            description=str(r.get("description", "")),
            error=str(r.get("error", "")),
        )
        for r in d.get("lines") or []
        if isinstance(r, dict)
    ]


def one_per_name(lines: Iterable[EnvLine]) -> list[EnvLine]:
    """``lines`` with one entry per list name: the active one, else the first commented-out
    one, which is also the line an edit changes (:func:`blocktop.envfile.entries`)."""
    lines = list(lines)
    taken = {ln.name for ln in lines if ln.kind == "list"}
    out = []
    for ln in lines:
        if ln.kind == "disabled":
            if ln.name in taken:
                continue
            taken.add(ln.name)
        out.append(ln)
    return out


def parse_validate(raw: bytes | str) -> Validation:
    """Parse ``--validate``."""
    d = _load(raw, "validate")
    errs = d.get("errors")
    errors = (
        tuple((_int(e.get("line")), str(e.get("error", ""))) for e in errs if isinstance(e, dict))
        if isinstance(errs, list)
        else ()
    )
    return Validation(bool(d.get("ok", False)), _int(d.get("enabled")), errors)


def parse_check_url(raw: bytes | str) -> UrlCheck:
    """Parse ``--check-url``."""
    d = _load(raw, "check-url")
    fmts = d.get("formats")
    return UrlCheck(
        ok=bool(d.get("ok", False)),
        url=str(d.get("url", "")),
        size=_int(d.get("bytes")),
        html=bool(d.get("html", False)),
        domains=_int(d.get("domains")),
        formats={str(k): _int(v) for k, v in fmts.items()} if isinstance(fmts, dict) else {},
        sample=tuple(str(s) for s in d.get("sample") or []),
        reason=str(d.get("reason", "")),
    )


def parse_progress(line: str) -> dict[str, Any] | None:
    """The JSON of a ``##PROGRESS`` line, or ``None`` for any other output line."""
    if not line.startswith(PROGRESS_PREFIX):
        return None
    try:
        data = json.loads(line[len(PROGRESS_PREFIX) :])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class ListManager:
    """SSH side of list management. Used by the daemon only; the UI never opens SSH."""

    def __init__(self, cfg: Config, remote: Remote, clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.remote = remote
        self._clock = clock
        self._script = shlex.quote(cfg.list_script)
        self._env = shlex.quote(cfg.list_env_file)
        # An update and a schedule must use the file the edits go to. Left out for the script's
        # own default, so the usual commands (and a sudoers rule for them) stay as they were.
        self._other_env = "" if cfg.list_env_file == DEFAULT_LIST_ENV else f" --env {self._env}"

    # ------------------------------------------------------------ read-only

    def _json(self, args: str, what: str, ok_codes: Iterable[int] = (0,)) -> bytes:
        rc, out, err = self.remote.run_rc(f"{self._script} {args}", timeout=60)
        if rc in ok_codes:
            return out
        if rc == 127 or "not found" in err.lower():
            raise ListMgrError(f"{self.cfg.list_script} not found on the Firewalla")
        raise ListMgrError(f"{what} failed (exit {rc}): {err[-200:]}")

    def status(self) -> ListsStatus:
        """Lists, schedule and last run (``--status --json``, no root)."""
        return parse_status(self._json(f"--status --json --env {self._env}", "status"))

    def list_env(self) -> list[EnvLine]:
        """The env file as the script parses it (``--list-env``): lists, catalog, errors."""
        return parse_list_env(self._json(f"--list-env --env {self._env}", "list-env"))

    def read_env(self) -> str:
        """The live ``blocklists.env`` text."""
        rc, out, err = self.remote.run_rc(f"cat -- {self._env}", timeout=30)
        if rc != 0:
            raise ListMgrError(f"cannot read {self.cfg.list_env_file}: {err[-120:]}")
        if len(out) > MAX_ENV_BYTES:
            raise ListMgrError("blocklists.env is unexpectedly large")
        return envfile.decode(out)

    def check_url(self, url: str) -> UrlCheck:
        """Download-and-classify a URL on the Firewalla without installing anything.

        The URL travels on stdin to a here-document-free ``read``, never in the command line.
        """
        problem = envfile.check_fields("x", url, "x.conf")
        if problem and problem.startswith("url"):
            raise ListMgrError(problem)
        limits = (
            f"CHECK_MAX_TIME={CHECK_PER_TRY} MAX_RETRIES={CHECK_TRIES} RETRY_DELAY={CHECK_DELAY}"
        )
        cmd = f'IFS= read -r u; {limits} exec {self._script} --check-url "$u"'
        rc, out, err = self.remote.run_rc(cmd, data=(url + "\n").encode(), timeout=CHECK_TIMEOUT)
        if rc not in (0, 2):
            raise ListMgrError(f"check failed (exit {rc}): {err[-200:]}")
        return parse_check_url(out)

    # ------------------------------------------------------------ edit

    def apply_env(self, base_sha: str, new_text: str) -> ApplyResult:
        """Install ``new_text`` as ``blocklists.env`` if the live file still has ``base_sha``.

        Steps: stage the candidate beside the live file, ``--validate`` it with the script,
        then in one remote command compare-and-swap on the hash, back up the old file and move
        the candidate into place. Old backups beyond ``LIST_ENV_BACKUPS`` are pruned.
        """
        if not SHA_RE.fullmatch(base_sha):
            raise ListMgrError("bad base hash")
        data = envfile.encode(new_text)
        if len(data) > MAX_ENV_BYTES:
            raise ListMgrError("blocklists.env would be unexpectedly large")
        tmp = shlex.quote(f"{self.cfg.list_env_file}.new.{uuid.uuid4().hex[:12]}")
        env = self._env
        new_sha = hashlib.sha256(data).hexdigest()
        try:
            stage = f"umask 077; cat > {tmp}"
            rc, _, err = self.remote.run_rc(stage, data=data, timeout=30)
            if rc != 0:
                raise ListMgrError(f"cannot stage the new file: {err[-120:]}")
            out = self._json(f"--validate --env {tmp}", "validate", ok_codes=(0, 2))
            check = parse_validate(out)
            if not check.ok:
                return ApplyResult(False, "invalid lines", list(check.errors))
            epoch = int(self._clock())
            bak = shlex.quote(f"{self.cfg.list_env_file}.bak.{epoch}")
            keep = self.cfg.list_env_backups
            # The staged copy must be exactly what was sent: one cut short at a line
            # boundary still validates, and update_dns.sh would then remove the list files
            # of every line missing from it. sync before mv, so a power cut cannot leave an
            # empty blocklists.env. A backup name already taken this second gets a suffix.
            swap = (
                f'[ "$(sha256sum < {env} | cut -d" " -f1)" = {base_sha} ] || exit 3; '
                f'[ "$(sha256sum < {tmp} | cut -d" " -f1)" = {new_sha} ] || exit 4; '
                f'B={bak}; [ -e "$B" ] && B="$B.$$"; '
                f'cp -p -- {env} "$B" && sync -- {tmp} && mv -f -- {tmp} {env} && '
                f'echo "$B" && '
                f"{{ ls -1 {env}.bak.* 2>/dev/null | sort -r | tail -n +{keep + 1} "
                f"| xargs -r rm -f --; }}"
            )
            rc, swapped, err = self.remote.run_rc(swap, timeout=30)
        finally:
            # Never hide the outcome above; a leftover .new.* file is harmless.
            with contextlib.suppress(RemoteError):
                self.remote.run_rc(f"rm -f -- {tmp}", timeout=15)
        if rc == 3:
            return ApplyResult(False, "blocklists.env changed on the Firewalla: reload and retry")
        if rc == 4:
            return ApplyResult(False, "the new file arrived incomplete on the Firewalla: retry")
        if rc != 0:
            raise ListMgrError(f"install failed (exit {rc}): {err[-120:]}")
        backup = swapped.decode("utf-8", "replace").strip().splitlines()
        return ApplyResult(
            True, "saved", backup=backup[0] if backup else f"{self.cfg.list_env_file}.bak.{epoch}"
        )

    # ------------------------------------------------------------ schedule, allow

    def set_schedule(self, cron: str | None) -> str:
        """Set the script's cron entry (``--install-cron``) or remove it (``None``).

        The expression is validated and shell-quoted; root is needed to edit pi's crontab.
        """
        if cron is None:
            args = "--remove-cron"
        else:
            try:
                args = f"--install-cron {shlex.quote(schedule.normalize(cron))}"
            except schedule.ScheduleError as exc:
                raise ListMgrError(f"schedule: {exc}") from exc
        rc, out, err = self.remote.run_rc(
            f"sudo -n {self._script} {args}{self._other_env}", timeout=60
        )
        if rc != 0:
            if "password is required" in err:
                raise ListMgrError("sudo -n failed for update_dns.sh (see docs/BLOCKLISTS.md)")
            raise ListMgrError(f"schedule change failed (exit {rc}): {err[-200:] or out[-200:]!r}")
        return "schedule removed" if cron is None else f"scheduled: {schedule.describe(cron)}"

    def set_allowed(self, domain: str, allowed: bool) -> str:
        """Add ``domain`` to ``ALLOW_FILE`` (and allow it live) or remove its entry."""
        cmd = (
            allow.apply_command(self.cfg, domain)
            if allowed
            else allow.remove_command(self.cfg, domain)
        )
        if cmd is None:
            raise ListMgrError("no safe command for this domain name")
        rc, out, err = self.remote.run_rc(cmd, timeout=30)
        if rc != 0:
            raise ListMgrError(f"could not change {self.cfg.allow_file}: {err[-160:]}")
        if not allowed and b"NO_ENTRY" in out:
            raise ListMgrError(
                f"no entry blocktop wrote for this name in {self.cfg.allow_file}: nothing removed "
                "(an entry added by hand has to be removed by hand)"
            )
        if not allowed:
            return "removed from ALLOW_FILE; blocking resumes at Unbound's next restart or update"
        if b"NOW_OK" in out:
            return "allowed now and saved to ALLOW_FILE"
        return "saved to ALLOW_FILE; not live yet (Unbound's control socket did not answer)"

    # ------------------------------------------------------------ run

    def update_command(
        self, *, dry_run: bool = False, force: bool = False, only: Iterable[str] = ()
    ) -> str:
        """The exact command for an update run (root through ``sudo -n``)."""
        names = list(only)
        for n in names:
            if not envfile.NAME_RE.fullmatch(n):
                raise ListMgrError(f"bad list name: {n!r}")
        parts = ["sudo", "-n", self._script]
        if dry_run:
            parts.append("--dry-run")
        if force:
            parts.append("--force")
        if names:
            parts += ["--only", shlex.quote(",".join(names))]
        parts.append("--progress")
        return " ".join(parts) + self._other_env

    def run_update(
        self,
        on_event: Callable[[dict[str, Any]], None],
        on_log: Callable[[str], None],
        *,
        dry_run: bool = False,
        force: bool = False,
        only: Iterable[str] = (),
    ) -> tuple[int, str]:
        """Run an update, calling ``on_event`` per progress event and ``on_log`` per other
        line. Returns ``(exit code, stderr tail)``. Exit 0 ok, 2 finished with failures."""

        def line(text: str, is_err: bool) -> None:
            event = parse_progress(text)
            if event is not None:
                on_event(event)
            elif text.strip():
                on_log(text)

        cmd = self.update_command(dry_run=dry_run, force=force, only=only)
        try:
            return self.remote.stream(cmd, float(self.cfg.list_update_timeout), line)
        except RemoteError as exc:
            raise ListMgrError(str(exc)) from exc
