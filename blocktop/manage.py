"""Worker for list-management jobs (runs in its own thread inside the daemon).

The UI never opens SSH: it queues rows in ``manage_jobs`` and reads progress from
``manage_events``. This worker claims them one at a time and runs them through
:class:`blocktop.listmgr.ListManager`. It has its own database connection and thread because
an update run takes minutes and must not stall pulls or the daemon heartbeat.

It also keeps a snapshot of ``--status`` / ``--list-env`` in ``meta`` (``lm_status``,
``lm_env``, ``lm_error``) so the Lists view works without any SSH of its own.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Any

from blocktop import envfile, listmgr, store
from blocktop.config import Config
from blocktop.listmgr import ListManager, ListMgrError
from blocktop.remote import RemoteError

log = logging.getLogger(__name__)

STATUS_EVERY = 300  # seconds between background snapshots
# A start-up check of an edit cut off by a restart that could not reach the Firewalla is
# tried again after this long.
INFLIGHT_RETRY = 60
POLL_SECONDS = 0.3
MAX_LOG_EVENTS = 3000  # per job; a run prints a few hundred lines
SUDO_HINT = (
    "passwordless sudo for update_dns.sh is not set up on the Firewalla (sudo -n failed): "
    "see docs/BLOCKLISTS.md"
)


def _retry(fn: Callable[[], object], tries: int = 5, pause: float = 1.0) -> None:
    """Run a DB write, riding out a short "database is locked" (a long pull transaction)."""
    for attempt in range(tries):
        try:
            fn()
        except sqlite3.OperationalError:
            if attempt == tries - 1:
                raise
            time.sleep(pause)
        else:
            return


def _best_effort(fn: Callable[[], object], what: str) -> bool:
    """:func:`_retry` for a write that comes after the job's real work: if the database stays
    locked it is logged and given up, so a job that succeeded is not recorded as failed."""
    try:
        _retry(fn)
    except sqlite3.OperationalError as exc:
        log.warning("manage: %s not stored: %s", what, exc)
        return False
    return True


def _dump(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def describe_edit(p: dict[str, Any]) -> str:
    """Masked one-line summary of an edit (what the audit trail shows)."""
    op, name = str(p.get("op", "?")), str(p.get("name", "?"))
    extra = ""
    if p.get("url"):
        extra = f" {listmgr.mask_url(str(p['url']))}"
    if op == "toggle":
        extra = " on" if p.get("enabled") else " off"
    elif op == "move":
        extra = " up" if int(p.get("step", 0)) < 0 else " down"
    return f"{op} {name}{extra}"


def apply_op(text: str, p: dict[str, Any]) -> str:
    """Apply one edit op (from a job's params) to the env text."""
    op, name = p.get("op"), str(p.get("name", ""))
    if op == "toggle":
        return envfile.set_enabled(text, name, bool(p.get("enabled")))
    if op == "add":
        return envfile.add(
            text,
            name,
            str(p.get("url", "")),
            str(p["output"]) if p.get("output") else None,
            description=str(p.get("description", "")),
        )
    if op == "edit":
        return envfile.edit(
            text,
            name,
            url=str(p["url"]) if p.get("url") else None,
            output=str(p["output"]) if p.get("output") else None,
        )
    if op == "delete":
        return envfile.delete(text, name)
    if op == "move":
        return envfile.move(text, name, -1 if int(p.get("step", 0)) < 0 else 1)
    raise envfile.EnvEditError(f"unknown edit: {op}")


class ManageWorker:
    """Claims and runs ``manage_jobs``. ``step()`` does one unit of work (used by tests)."""

    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        mgr: ListManager,
        stop: threading.Event | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.mgr = mgr
        self.stop = stop or threading.Event()
        self.clock = clock
        self._next_status = 0.0
        # (job id, ok, result) whose job_finish could not be stored yet: retried every
        # step, or the job stays "running" and every later update coalesces into it.
        self._unfinished: tuple[int, bool, str] | None = None
        store.job_recover(conn, int(clock()))
        # An edit whose outcome was never recorded (``lm_edit_inflight``: the process was
        # killed around the swap): checked against the Firewalla's file when this is due.
        self._inflight_at: float | None = (
            0.0 if store.meta_get(conn, "lm_edit_inflight") is not None else None
        )

    # ------------------------------------------------------------ loop

    def run_forever(self) -> None:
        """Poll until ``stop`` is set. A failing job never kills the loop."""
        while not self.stop.is_set():
            try:
                if not self.step():
                    self.stop.wait(POLL_SECONDS)
            except sqlite3.Error:
                log.exception("manage: database error")
                self.stop.wait(POLL_SECONDS)
            except Exception:
                log.exception("manage: unexpected error")
                self.stop.wait(POLL_SECONDS)

    def step(self) -> bool:
        """Run one queued job, else refresh the snapshot if it is due. True if work was done."""
        if self._unfinished is not None:
            job_id, ok, result = self._unfinished
            store.job_finish(self.conn, job_id, int(self.clock()), ok, result)
            self._unfinished = None
        now = int(self.clock())
        # A clock set back must not put these off until the old time comes round again.
        self._next_status = min(self._next_status, now + STATUS_EVERY)
        if self._inflight_at is not None:
            self._inflight_at = min(self._inflight_at, now + INFLIGHT_RETRY)
        if self._inflight_at is not None and now >= self._inflight_at:
            try:
                self._resolve_inflight(self.mgr.read_env())
            except (ListMgrError, RemoteError) as exc:
                self._inflight_at = now + INFLIGHT_RETRY
                log.warning("manage: cannot check an interrupted edit yet: %s", exc)
        job = store.job_claim(self.conn, now)
        if job is not None:
            self.execute(job)
            return True
        if now >= self._next_status:
            self.snapshot()
            return True
        return False

    # ------------------------------------------------------------ snapshot

    def snapshot(self) -> bool:
        """Store the script's status and the env file lines for the UI. False on failure."""
        self._next_status = self.clock() + STATUS_EVERY
        try:
            status = self.mgr.status()
            lines = self.mgr.list_env()
        except (ListMgrError, RemoteError) as exc:
            error = str(exc)[:300]
            _best_effort(lambda: store.meta_set(self.conn, lm_error=error), "the last error")
            return False
        return _best_effort(
            lambda: store.meta_set(
                self.conn,
                lm_status=_dump({"at": int(self.clock()), **dataclasses.asdict(status)}),
                lm_env=_dump([dataclasses.asdict(ln) for ln in lines]),
                lm_error=None,
            ),
            "the list status",
        )

    # ------------------------------------------------------------ jobs

    def execute(self, job: store.Job) -> None:
        """Run one claimed job and record how it ended."""
        try:
            params = json.loads(job.params or "{}")
            if job.kind != "refresh" and job.source == "web" and not self.cfg.list_manage_web:
                raise ListMgrError("list management from the web UI is off (LIST_MANAGE_WEB)")
            handler = {
                "refresh": self._refresh,
                "check_url": self._check_url,
                "edit": self._edit,
                "update": self._update,
                "schedule": self._schedule,
                "allow": self._allow,
            }[job.kind]
            ok, result = handler(job, params)
        except (ListMgrError, RemoteError, envfile.EnvEditError) as exc:
            ok, result = False, {"error": str(exc)}
        except Exception as exc:  # a bug: fail the job, keep the worker alive
            log.exception("manage: job %s crashed", job.id)
            ok, result = False, {"error": f"internal: {type(exc).__name__}"}
        done = (job.id, ok, _dump(result))
        try:
            _retry(lambda: store.job_finish(self.conn, done[0], int(self.clock()), ok, done[2]))
        except sqlite3.Error:
            self._unfinished = done
            log.warning("manage: job %s result not stored yet; retrying", job.id)
        log.info("manage: %s %s -> %s", job.kind, job.detail, "ok" if ok else "failed")

    def _event(self, job_id: int, kind: str, data: str) -> None:
        """Record a progress/log event; one that cannot be stored is dropped, not fatal."""
        try:
            _retry(lambda: store.job_event(self.conn, job_id, int(self.clock()), kind, data), 3)
        except sqlite3.OperationalError:
            log.warning("manage: dropped an event (database busy)")

    def _refresh(self, _job: store.Job, _p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        ok = self.snapshot()
        err = store.meta_get(self.conn, "lm_error")
        return ok, {} if ok else {"error": err or "refresh failed"}

    def _check_url(self, _job: store.Job, p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        res = self.mgr.check_url(str(p.get("url", "")))
        out = dataclasses.asdict(res)
        out["url"] = listmgr.mask_url(res.url)
        return res.ok, out

    def _edit(self, job: store.Job, p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        text = self.mgr.read_env()
        self._resolve_inflight(text)  # an older edit cut off by a restart: settle it first
        new = apply_op(text, p)
        if new == text:
            return True, {"changed": False, "message": "nothing to change"}
        applied = store.meta_get(self.conn, "lm_applied_sha")
        if applied is None and not store.meta_get(self.conn, "lm_dirty"):
            applied = envfile.sha(text)  # nothing pending now, so this file is what is live
            store.meta_set(self.conn, lm_applied_sha=applied)
        name, new_sha = str(p.get("name", "")), envfile.sha(new)
        # Kept only while the outcome is unknown (this process died, the Firewalla cannot be
        # asked) or not recorded (database locked): then the file there is compared with
        # new_sha later.
        store.meta_set(
            self.conn, lm_edit_inflight=_dump({"job": job.id, "name": name, "sha": new_sha})
        )
        settled = False
        try:
            try:
                res = self.mgr.apply_env(envfile.sha(text), new)
            except (ListMgrError, RemoteError):
                # The swap may have happened with only its reply lost (SSH drop, timeout):
                # then the edit is live and must show as pending, or it is never applied.
                try:
                    landed = envfile.sha(self.mgr.read_env()) == new_sha
                    settled = not landed
                except (ListMgrError, RemoteError):
                    # Still no connection, as is likely right after losing it: the edit may be
                    # live. Keep the marker; step() asks again and corrects the job.
                    landed = False
                if not landed:
                    raise
                res = listmgr.ApplyResult(True, "saved (confirmed after a lost reply)")
            if res.ok:
                _retry(lambda: self._mark_pending(new_sha, name, applied))
            settled = True
        finally:
            if settled:
                _best_effort(
                    lambda: store.meta_set(self.conn, lm_edit_inflight=None), "the edit marker"
                )
            else:
                self._inflight_at = self.clock() + INFLIGHT_RETRY
        self.snapshot()
        out: dict[str, Any] = {
            "changed": res.ok,
            "message": res.message,
            "errors": res.errors,
            "backup": res.backup,
        }
        if not res.ok:
            out["error"] = res.message
        self._event(job.id, "log", describe_edit(p))
        return res.ok, out

    def _mark_pending(self, new_sha: str, name: str, applied: str | None) -> None:
        """After a saved edit: pending only if the file now differs from what the last full
        update used (an edit and its undo, on then off, leave nothing to apply)."""
        if applied is not None and new_sha == applied:
            store.meta_set(self.conn, lm_dirty=None, lm_dirty_names=None)
        else:
            names = self._dirty_names() | {name}
            store.meta_set(
                self.conn, lm_dirty=int(self.clock()), lm_dirty_names=json.dumps(sorted(names))
            )

    def _applied(self, sha: str | None) -> None:
        """An update used the file with hash ``sha``: no edit is pending any more."""
        _best_effort(
            lambda: store.meta_set(
                self.conn, lm_dirty=None, lm_dirty_names=None, lm_applied_sha=sha
            ),
            "that the edits are applied",
        )

    def _resolve_inflight(self, text: str) -> None:
        """Settle an edit whose outcome a restart or a lost connection left open
        (``lm_edit_inflight``), given the Firewalla's current ``blocklists.env`` text.

        Its job is already marked failed. If the file has the edit's hash, the
        swap happened: the job becomes done and the edit pending, as if it had finished.
        A hash, not re-applying the edit: "move" cannot tell "applied" from "not applied".
        """
        raw = store.meta_get(self.conn, "lm_edit_inflight")
        self._inflight_at = None
        if raw is None:
            return
        try:
            mark = json.loads(raw)
            job_id, name, sha = int(mark["job"]), str(mark["name"]), str(mark["sha"])
        except (ValueError, KeyError, TypeError):
            store.meta_set(self.conn, lm_edit_inflight=None)
            return
        now = int(self.clock())
        with store.transaction(self.conn):
            if envfile.sha(text) == sha:
                self._mark_pending(sha, name, store.meta_get(self.conn, "lm_applied_sha"))
                result = {"changed": True, "message": "saved (confirmed after an interruption)"}
                store.job_finish(self.conn, job_id, now, True, _dump(result))
                log.info("manage: edit of %s (job %s) had landed after all", name, job_id)
            else:
                error = "interrupted; the edit did not reach the Firewalla"
                store.job_finish(self.conn, job_id, now, False, _dump({"error": error}))
            store.meta_set(self.conn, lm_edit_inflight=None)

    def _dirty_names(self) -> set[str]:
        """Lists edited since the last update that applied everything (``lm_dirty_names``)."""
        try:
            raw = json.loads(store.meta_get(self.conn, "lm_dirty_names") or "[]")
        except ValueError:
            return set()
        return {str(n) for n in raw} if isinstance(raw, list) else set()

    def _schedule(self, _job: store.Job, p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        cron = str(p["cron"]) if p.get("cron") else None
        message = self.mgr.set_schedule(cron)
        self.snapshot()  # the status line shows the new schedule
        return True, {"message": message}

    def _allow(self, _job: store.Job, p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        message = self.mgr.set_allowed(str(p.get("domain", "")), bool(p.get("allowed")))
        self._request_pull()  # re-read ALLOW_FILE
        return True, {"message": message}

    def _request_pull(self) -> None:
        _best_effort(
            lambda: store.request_pull(self.conn, "manual", int(self.clock())), "a pull request"
        )

    def _update(self, job: store.Job, p: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        logged = 0
        last: dict[str, Any] = {}

        def on_event(ev: dict[str, Any]) -> None:
            nonlocal last
            if ev.get("phase") == "done":
                last = ev
            self._event(job.id, "progress", _dump(ev))

        def on_log(line: str) -> None:
            nonlocal logged
            if logged < MAX_LOG_EVENTS:
                logged += 1
                self._event(job.id, "log", line[:500])

        only = [str(n) for n in p.get("only", [])]
        full = not p.get("dry_run") and not only
        try:
            before = envfile.sha(self.mgr.read_env()) if not p.get("dry_run") else None
        except ListMgrError:
            before = None
        try:
            rc, err = self.mgr.run_update(
                on_event,
                on_log,
                dry_run=bool(p.get("dry_run")),
                force=bool(p.get("force")),
                only=only,
            )
        except ListMgrError as exc:
            # ssh gone (LIST_UPDATE_TIMEOUT, network): update_dns.sh ignores SIGHUP and
            # keeps going on the Firewalla, so say so; the snapshot below shows "running".
            raise ListMgrError(f"{exc} - the update may still finish on the Firewalla") from exc
        finally:
            # The script (maybe) rewrote its list files: have the next pull re-index them.
            self._request_pull()
            self.snapshot()
        if rc not in (0, 2) and "password is required" in err:
            raise ListMgrError(SUDO_HINT)
        if rc == 0 and full:
            # A full run applied every edit; remember which file that was.
            self._applied(before)
        elif rc == 0 and only and before is not None and store.meta_get(self.conn, "lm_dirty"):
            # A single-list run installs the whole set, but only re-downloads ``only``. So it
            # applies every pending edit when each edited list is one it just downloaded
            # (e.g. a newly added list); an edit to any other list stays pending.
            recorded = store.meta_get(self.conn, "lm_dirty_names")
            if recorded is not None and not (self._dirty_names() - set(only)):
                self._applied(before)
        result = {
            "exit": rc,
            "outcome": last.get("outcome", "failed" if rc else "ok"),
            "changed": last.get("changed", 0),
            "stderr": err[-300:] if rc not in (0, 2) else "",
        }
        return rc in (0, 2), result
