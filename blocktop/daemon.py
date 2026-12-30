"""Daemon: schedule, on-demand pulls, retries, circuit breaker, retention, health."""

from __future__ import annotations

import logging
import os
import random
import signal
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from blocktop import alerts, retention, store
from blocktop.attribute import NoopAttributor
from blocktop.config import Config
from blocktop.listmgr import ListManager
from blocktop.manage import ManageWorker
from blocktop.pull import (
    DiskLowError,
    PullBusyError,
    Puller,
    reconcile_mirrors,
    remove_stale_temp,
)
from blocktop.remote import Remote, RemoteError

log = logging.getLogger(__name__)

TICK_SECONDS = 2.0
ONDEMAND_MIN_GAP = 5
NO_RETRY_KINDS = frozenset({"hostkey", "auth", "refused"})
WEEK = 7 * 86400
# The watchdog keeps the heartbeat fresh while one loop iteration runs (a long pull, list
# index or VACUUM) for at most this many PULL_TIMEOUT_SECONDS; a loop stuck longer goes
# unhealthy and the healthcheck restarts the container.
WATCHDOG_TIMEOUTS = 3
# A failed daily prune or weekly VACUUM is tried again after this long, not on every tick.
MAINTENANCE_RETRY = 3600
# A list-management worker that could not start (database locked) is started again after this.
MANAGE_RETRY = 5.0


def _minutes(seconds: int) -> int:
    """Whole minutes, rounded up (never "0 min" while something is still ahead)."""
    return max(0, seconds + 59) // 60


def touch(path: Path) -> None:
    """Update the heartbeat file (mode 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    now = time.time()
    os.utime(path, (now, now))


class Daemon:
    """Single-writer loop. All timing goes through ``clock``/``stop`` for testability."""

    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        puller: Puller,
        clock: Callable[[], float] = time.time,
        stop: threading.Event | None = None,
        *,
        sender: alerts.Sender | None = None,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.puller = puller
        self.clock = clock
        self.stop = stop or threading.Event()
        now = int(clock())
        self.failures = int(store.meta_get(conn, "consecutive_failures", "0") or 0)
        # A stored breaker never outlasts one cooldown from now (clock changes, a lower
        # BREAKER_COOLDOWN_MINUTES after a restart).
        self.breaker_until = min(
            int(store.meta_get(conn, "breaker_until", "0") or 0),
            now + cfg.breaker_cooldown_minutes * 60,
        )
        self.next_pull = now + cfg.pull_startup_delay
        self.last_ondemand = 0
        self.started = now
        self.sender = sender or (alerts.http_sender(cfg) if cfg.notify_url else None)
        self.devices = alerts.DeviceWatch(cfg)
        self.next_alert_check = now + alerts.CHECK_EVERY
        self.next_heartbeat = now + cfg.heartbeat_minutes * 60
        self.next_acl = now + cfg.pull_startup_delay
        store.meta_set(conn, next_pull=self.next_pull, status="starting")

    # --------------------------------------------------------------- waiting

    def _wait(self, seconds: float) -> None:
        """Sleep in small steps, keeping the heartbeat fresh; returns early on stop.
        A clock set back meanwhile restarts the wait instead of lengthening it."""
        end = self.clock() + seconds
        while not self.stop.is_set():
            touch(self.cfg.health_path)
            left = end - self.clock()
            if left <= 0:
                return
            if left > seconds:
                end, left = self.clock() + seconds, seconds
            self.stop.wait(min(TICK_SECONDS, left))

    # ------------------------------------------------------------------ pull

    def run_pull(self, kind: str) -> bool:
        """Attempt a pull; scheduled pulls retry with backoff + jitter."""
        retries = self.cfg.pull_max_retries if kind == "scheduled" else 0
        err = "unknown"
        before = store.meta_get(self.conn, "status")
        for attempt in range(retries + 1):
            now = int(self.clock())
            store.meta_set(
                self.conn,
                status="pulling" if attempt == 0 else "retrying",
                last_attempt=now,
            )
            pull_id = store.pull_start(self.conn, kind, now)
            retryable = True
            try:
                stats = self.puller.pull()
            except PullBusyError:
                store.pull_finish(
                    self.conn,
                    pull_id,
                    int(self.clock()),
                    False,
                    "busy",
                    bytes_=0,
                    lines=0,
                    blocks=0,
                    duplicates=0,
                    parse_errors=0,
                    rotated=0,
                )
                # Not "pulling": nothing is, and that would show until the next pull.
                store.meta_set(self.conn, status=before)
                return False
            except DiskLowError as exc:
                err, retryable = f"disk-low: {exc}", False
            except RemoteError as exc:
                err, retryable = str(exc), exc.kind not in NO_RETRY_KINDS
            except (OSError, sqlite3.Error) as exc:
                err = f"{type(exc).__name__}: {exc}"
            except Exception as exc:  # a bug or unexpected input: fail this pull, keep running
                log.exception("unexpected error in pull")
                err, retryable = f"internal: {type(exc).__name__}: {exc}", False
            else:
                done = int(self.clock())
                store.pull_finish(
                    self.conn,
                    pull_id,
                    done,
                    True,
                    None,
                    bytes_=stats.bytes,
                    lines=stats.lines,
                    blocks=stats.blocks,
                    duplicates=stats.duplicates,
                    parse_errors=stats.parse_errors,
                    rotated=stats.rotated,
                )
                for warning in stats.warnings:
                    log.warning("%s", warning)
                self.failures = 0
                self.breaker_until = 0
                store.meta_set(
                    self.conn,
                    status="ok",
                    last_success=done,
                    last_error=None,
                    consecutive_failures=0,
                    breaker_until=0,
                    last_warnings="; ".join(stats.warnings)[:500] or None,
                )
                log.info(
                    "pull ok (%s): %d bytes, %d blocks, %d dup, %d errors",
                    kind,
                    stats.bytes,
                    stats.blocks,
                    stats.duplicates,
                    stats.parse_errors,
                )
                return True
            store.pull_finish(
                self.conn,
                pull_id,
                int(self.clock()),
                False,
                err[:500],
                bytes_=0,
                lines=0,
                blocks=0,
                duplicates=0,
                parse_errors=0,
                rotated=0,
            )
            log.warning("pull failed (%s, attempt %d): %s", kind, attempt + 1, err)
            if not retryable or attempt == retries:
                break
            base = self.cfg.pull_backoff_base * (2**attempt)
            self._wait(base + random.uniform(0, self.cfg.pull_backoff_base))  # noqa: S311
            if self.stop.is_set():
                break
        self._record_failure(err)
        return False

    def run_acl(self) -> None:
        """ACL-only poll (``CLIENTS=on``). Failures are logged and shown in Health; they never
        count towards the breaker, which belongs to the Unbound pull."""
        try:
            self.puller.pull_acl()
        except PullBusyError:
            return
        except Exception as exc:  # RemoteError, OSError, sqlite3.Error or a bug: never fatal
            log.warning("client log poll failed: %s", exc)
            store.meta_set(
                self.conn, acl_status=f"error: {str(exc)[:200]}", acl_last_try=int(self.clock())
            )

    def _acl_due(self) -> int:
        """When the next ACL poll is due: ``CLIENT_PULL_MINUTES`` after the last attempt
        (every Unbound pull polls it too)."""
        last = min(
            int(self.clock()), int(store.meta_get(self.conn, "acl_last_try", "0") or 0)
        )  # never in the future (clock set back)
        return max(self.next_acl, last + self.cfg.client_pull_minutes * 60)

    def _record_failure(self, err: str) -> None:
        now = int(self.clock())
        self.failures += 1
        status = "disk-low" if err.startswith("disk-low") else "failed"
        if self.failures >= self.cfg.breaker_threshold:
            self.breaker_until = now + self.cfg.breaker_cooldown_minutes * 60
            status = "breaker-open"
        store.meta_set(
            self.conn,
            status=status,
            last_error=err[:500],
            consecutive_failures=self.failures,
            breaker_until=self.breaker_until,
        )

    # ------------------------------------------------------------------ loop

    def _heartbeat(self, now: int, next_pull: int) -> None:
        """Every ``HEARTBEAT_MINUTES``, log when the next scheduled pull is due (0 = off).

        With ``CLIENTS=on`` the same line also says when the client log was last read and
        when the next read is due, so one line covers both pulls.
        """
        if not self.cfg.heartbeat_minutes or now < self.next_heartbeat:
            return
        self.next_heartbeat = now + self.cfg.heartbeat_minutes * 60
        if next_pull - now <= 60:
            return  # the pull's own log line is about to follow
        fmt = "%Y-%m-%d %H:%M %Z"
        line = "heartbeat: %s - next scheduled pull is %s, %d min left"
        args: list[object] = [
            datetime.fromtimestamp(now, self.cfg.tz).strftime(fmt),
            datetime.fromtimestamp(next_pull, self.cfg.tz).strftime(fmt),
            _minutes(next_pull - now),
        ]
        if self.cfg.clients_enabled:
            last = int(store.meta_get(self.conn, "acl_last", "0") or 0)
            status = store.meta_get(self.conn, "acl_status") or "not read yet"
            line += "; client log read %s (%s), next in %d min"
            args += [
                f"{(now - last) // 60} min ago" if last else "never",
                status,
                _minutes(self._acl_due() - now),
            ]
        log.info(line, *args)

    def _maintenance(self, now: int) -> None:
        """Daily retention and weekly VACUUM. A failure (a VACUUM needs about the database's
        size in free space) is logged and retried after :data:`MAINTENANCE_RETRY`; it never
        stops the pull that follows in the same tick. Nothing is pruned unless the Firewalla
        confirms the date (:meth:`Puller.check_clock`): it cannot be undone."""

        def prune() -> None:
            self.puller.check_clock()
            retention.run(self.conn, self.cfg.log_dir, self.cfg.days_keep_data, now)

        jobs = (
            ("last_prune", 86400, prune),
            ("last_vacuum", WEEK, lambda: store.vacuum(self.conn)),
        )
        for key, every, job in jobs:
            last = int(store.meta_get(self.conn, key, "0") or 0)
            if 0 <= now - last < every:  # negative: stamped while the clock was ahead
                continue
            try:
                job()
            except (OSError, sqlite3.Error, RemoteError) as exc:
                log.warning(
                    "%s failed (retry in %d min): %s", key[5:], MAINTENANCE_RETRY // 60, exc
                )
                store.meta_set(self.conn, **{key: now - every + MAINTENANCE_RETRY})
            else:
                store.meta_set(self.conn, **{key: now})

    def _alerts(self, now: int) -> None:
        """Evaluate and send alerts; a failure is logged, never fatal to the tick."""
        if self.sender is None or now < self.next_alert_check:
            return
        self.next_alert_check = now + alerts.CHECK_EVERY
        try:
            alerts.check(self.conn, self.cfg, now, self.started, self.sender, devices=self.devices)
        except Exception as exc:  # a bug or odd data: alerts must never stop the pull
            log.warning("alert check failed: %s", exc)

    def _clamp_schedule(self, now: int) -> None:
        """No timer may lie further ahead than its own interval. After the clock was set back
        (NTP correcting a wrong boot time) every pull, client-log read and alert check waited
        until the old, wrong time came round again."""
        self.next_pull = min(
            self.next_pull,
            now + max(self.cfg.pull_interval_minutes * 60, self.cfg.pull_startup_delay),
        )
        self.breaker_until = min(self.breaker_until, now + self.cfg.breaker_cooldown_minutes * 60)
        self.next_acl = min(
            self.next_acl,
            now + max(self.cfg.client_pull_minutes * 60, self.cfg.pull_startup_delay),
        )
        self.next_alert_check = min(self.next_alert_check, now + alerts.CHECK_EVERY)
        self.next_heartbeat = min(self.next_heartbeat, now + self.cfg.heartbeat_minutes * 60)
        self.last_ondemand = min(self.last_ondemand, now)

    def tick(self) -> None:
        """One loop iteration."""
        touch(self.cfg.health_path)
        now = int(self.clock())
        self._clamp_schedule(now)
        self._maintenance(now)
        self._alerts(now)

        kind = store.claim_pull_requests(self.conn, now)
        breaker_open = now < self.breaker_until
        if kind is not None and not (kind == "follow" and breaker_open):
            if now - self.last_ondemand < ONDEMAND_MIN_GAP:
                self._wait(ONDEMAND_MIN_GAP - (now - self.last_ondemand))
            self.last_ondemand = int(self.clock())
            self.run_pull(kind)

        now = int(self.clock())
        if now >= self.next_pull and now >= self.breaker_until:
            self.run_pull("scheduled")
            interval = self.cfg.pull_interval_minutes * 60
            nxt = self.next_pull + interval
            now = int(self.clock())
            self.next_pull = nxt if nxt > now else now + interval
        now = int(self.clock())
        if self.cfg.clients_enabled and now >= self._acl_due() and now >= self.breaker_until:
            self.run_acl()
            self.next_acl = int(self.clock()) + self.cfg.client_pull_minutes * 60
        shown_next = max(self.next_pull, self.breaker_until)
        store.meta_set(self.conn, next_pull=shown_next)
        self._heartbeat(int(self.clock()), shown_next)

    def _start_manage(self) -> threading.Thread:
        """Start the list-management worker (own thread and database connection: an update
        run takes minutes and must not hold up pulls or the heartbeat)."""

        def work() -> None:
            # Opening the database fails while the daemon holds the write lock for longer
            # than the busy timeout (a weekly VACUUM or list index right at start). Without
            # the retry the thread was gone and every list job stayed queued until a restart.
            while not self.stop.is_set():
                try:
                    conn = store.connect_rw(self.cfg.db_path)
                    try:
                        mgr = ListManager(self.cfg, self.puller.remote, self.clock)
                        ManageWorker(self.cfg, conn, mgr, self.stop, self.clock).run_forever()
                    finally:
                        conn.close()
                except Exception as exc:
                    log.warning("list management did not start (will retry): %s", exc)
                    self.stop.wait(MANAGE_RETRY)

        thread = threading.Thread(target=work, name="manage", daemon=True)
        thread.start()
        return thread

    def run_forever(self) -> None:
        """Loop until ``stop`` is set. One failed iteration is logged, never fatal."""
        log.info("daemon started")
        if self.cfg.list_manage:
            self._start_manage()
            log.info("list management on (%s)", self.cfg.list_script)
        watchdog = Watchdog(self.cfg, self.stop)
        watchdog.start()
        while not self.stop.is_set():
            watchdog.busy()
            try:
                self.tick()
            except sqlite3.Error:
                log.exception("database error in loop")
            except Exception:
                log.exception("unexpected error in loop")
            finally:
                watchdog.idle()
            self.stop.wait(TICK_SECONDS)
        log.info("daemon stopped")


class Watchdog(threading.Thread):
    """Touches the heartbeat every ``TICK_SECONDS`` while the loop is idle or has been busy
    for less than ``WATCHDOG_TIMEOUTS * PULL_TIMEOUT_SECONDS``.

    Without it the heartbeat only moved between pulls, so a pull, list index or VACUUM
    longer than the healthcheck's limit got the container killed in the middle of it.
    """

    def __init__(
        self, cfg: Config, stop: threading.Event, clock: Callable[[], float] = time.monotonic
    ) -> None:
        super().__init__(name="heartbeat", daemon=True)
        self.cfg = cfg
        self.stop = stop
        self.clock = clock
        self.limit = WATCHDOG_TIMEOUTS * cfg.pull_timeout_seconds
        self._busy_since: float | None = None

    def busy(self) -> None:
        """A loop iteration starts."""
        self._busy_since = self.clock()

    def idle(self) -> None:
        """The loop iteration ended."""
        self._busy_since = None

    def beat(self) -> bool:
        """Touch the heartbeat unless the loop looks stuck; returns whether it did."""
        since = self._busy_since
        if since is not None and self.clock() - since > self.limit:
            return False
        try:
            touch(self.cfg.health_path)
        except OSError as exc:
            log.warning("heartbeat not written: %s", exc)
            return False
        return True

    def run(self) -> None:
        """Beat until ``stop`` is set."""
        while not self.stop.is_set():
            self.beat()
            self.stop.wait(TICK_SECONDS)


def main(cfg: Config) -> int:
    """Daemon entry point."""
    stop = threading.Event()

    def _handle(signum: int, _frame: object) -> None:
        log.info("signal %d: stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    conn = store.connect_rw(cfg.db_path)
    if closed := store.pulls_interrupted(conn, int(time.time())):
        log.warning("%d pull(s) were cut off by a restart: marked failed", closed)
    for warning in reconcile_mirrors(conn, cfg.log_dir):
        log.warning("%s", warning)
    remove_stale_temp(cfg)
    cfg.export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    puller = Puller(cfg, conn, Remote(cfg), NoopAttributor())
    Daemon(cfg, conn, puller, stop=stop).run_forever()
    conn.close()
    return 0
