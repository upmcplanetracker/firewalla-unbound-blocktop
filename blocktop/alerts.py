"""Daemon-side alerts to ntfy or a generic webhook.

Conditions are derived from the daemon's own ``meta`` status, so alerts never contact the
Firewalla. With ``LIST_MANAGE=on`` that includes the blocklists, from the worker's last
snapshot of ``update_dns.sh --status``. Each active condition is sent once, re-sent at most every
``NOTIFY_COOLDOWN_HOURS`` while it stays active, and followed by one "resolved" message
when it clears. ``alerts_sent`` records what has been sent, so a daemon restart neither
re-sends nor forgets an active alert.
"""

from __future__ import annotations

import http.client
import json
import logging
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from typing import IO
from urllib.parse import urlsplit

from blocktop import listmgr, store
from blocktop.config import Config

log = logging.getLogger(__name__)

CHECK_EVERY = 60  # seconds between evaluations
SEND_TIMEOUT = 10.0


@dataclass(frozen=True, slots=True)
class Alert:
    """One alert condition (``key`` is stable; ``message`` may change)."""

    key: str
    title: str
    message: str


Sender = Callable[[Alert, bool], None]  # (alert, resolved)


def _num(meta: dict[str, str], key: str) -> int | None:
    value = meta.get(key)
    return int(value) if value and value.lstrip("-").isdigit() else None


def _lists(cfg: Config, meta: dict[str, str], now: int) -> list[Alert]:
    """Blocklist conditions from the stored ``update_dns.sh`` snapshot.

    A single failed download is not one: the script keeps the previous copy and says
    "partial", and the list turns stale if it goes on.
    """
    try:
        raw = json.loads(meta["lm_status"])
        at, st = int(raw["at"]), listmgr.status_from_dict(raw)
    except (KeyError, ValueError, TypeError):
        return []  # never read yet, or stored by another version
    out: list[Alert] = []
    if meta.get("lm_error") and now - at >= cfg.notify_stale_hours * 3600:
        out.append(
            Alert(
                "lists_status",
                "blocktop: blocklist status unknown",
                f"update_dns.sh has not answered for {(now - at) // 3600} h: {meta['lm_error']}",
            )
        )
    stale = [r for r in st.lists if r.stale]
    if stale:
        names = ", ".join(
            f"{r.name} ({r.age_days} d)" if r.age_days is not None else r.name for r in stale
        )
        cron = "" if st.schedule_cron else " No automatic update is scheduled."
        out.append(
            Alert(
                "lists_stale",
                "blocktop: blocklists not updating",
                f"No successful update for over {st.stale_days} days: {names}.{cron}",
            )
        )
    result = st.last_run_result
    failed = bool(result) and result != "ok" and not result.startswith("partial")
    if not st.running and (failed or st.pending_install or st.rolled_back):
        what = result if failed else ("rolled back" if st.rolled_back else "interrupted")
        out.append(
            Alert(
                "lists_update",
                "blocktop: blocklist update failed",
                f"update_dns.sh's last run did not install its lists: {what}. "
                "See /var/log/unbound_update.log on the Firewalla.",
            )
        )
    if st.env_errors:
        out.append(
            Alert(
                "lists_env",
                "blocktop: invalid lines in blocklists.env",
                f"{st.env_errors} line(s) in blocklists.env are skipped by update_dns.sh.",
            )
        )
    return out


def evaluate(cfg: Config, meta: dict[str, str], now: int, started: int) -> dict[str, Alert]:
    """Active alert conditions keyed by ``Alert.key``.

    ``started`` is the daemon start time: a daemon that has never pulled successfully
    goes stale ``NOTIFY_STALE_HOURS`` after it started.
    """
    active: dict[str, Alert] = {}
    stale_after = cfg.notify_stale_hours * 3600
    last_success = _num(meta, "last_success")
    reference = last_success if last_success else started
    if now - reference >= stale_after:
        since = (
            f"last success {datetime.fromtimestamp(last_success, UTC):%Y-%m-%d %H:%M} UTC"
            if last_success
            else "none since the daemon started"
        )
        err = meta.get("last_error") or "no error recorded"
        active["stale"] = Alert(
            "stale",
            "blocktop: no successful pull",
            f"No successful pull for {(now - reference) // 3600} h ({since}). Last error: {err}",
        )
    breaker_until = _num(meta, "breaker_until") or 0
    if now < breaker_until:
        active["breaker"] = Alert(
            "breaker",
            "blocktop: circuit breaker open",
            f"{meta.get('consecutive_failures', '?')} failed pulls in a row; scheduled pulls "
            f"paused for {(breaker_until - now) // 60 + 1} min. Last error: "
            f"{meta.get('last_error') or 'unknown'}",
        )
    rotation = meta.get("rotation_status") or ""
    if rotation.startswith(("verify failed", "disabled")):
        active["rotation"] = Alert(
            "rotation",
            "blocktop: Firewalla log rotation problem",
            f"Rotation status: {rotation}. The Firewalla copy is kept until this clears.",
        )
    if meta.get("status") == "disk-low":
        active["disk"] = Alert(
            "disk",
            "blocktop: low disk space",
            f"Pulls are paused: {meta.get('last_error') or 'free space below MIN_FREE_MB'}",
        )
    if cfg.list_manage and cfg.notify_lists:
        active |= {a.key: a for a in _lists(cfg, meta, now)}
    return active


def check(conn: sqlite3.Connection, cfg: Config, now: int, started: int, send: Sender) -> None:
    """Send new / due / resolved alerts and record them in ``alerts_sent``."""
    active = evaluate(cfg, store.meta_all(conn), now, started)
    sent = {str(k): int(t) for k, t in conn.execute("SELECT key, last_sent_utc FROM alerts_sent")}
    cooldown = cfg.notify_cooldown_hours * 3600
    for key, alert in active.items():
        last = sent.get(key)
        if last is not None and 0 <= now - last < cooldown:  # negative: clock was ahead
            continue
        if _deliver(send, alert, resolved=False):
            conn.execute(
                "INSERT INTO alerts_sent(key, last_sent_utc) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET last_sent_utc=excluded.last_sent_utc",
                (key, now),
            )
    for key in sent.keys() - active.keys():
        cleared = Alert(key, f"blocktop: resolved ({key})", f"The {key} alert has cleared.")
        if _deliver(send, cleared, resolved=True):
            conn.execute("DELETE FROM alerts_sent WHERE key=?", (key,))


def _deliver(send: Sender, alert: Alert, *, resolved: bool) -> bool:
    try:
        send(alert, resolved)
    # urllib errors are OSError subclasses; a garbled reply raises http.client.HTTPException.
    except (OSError, ValueError, http.client.HTTPException) as exc:
        log.warning("alert %s not sent (will retry): %s", alert.key, exc)
        return False
    log.info("alert %s %s", alert.key, "resolved" if resolved else "sent")
    return True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fails on a redirect instead of following it.

    urllib follows a 301/302 (a proxy sending http to https) with a GET and no body: the
    server's web page answers 200 and the alert counted as sent without ever arriving. It also
    passes ``Authorization`` on to whatever host the redirect names.
    """

    def redirect_request(  # noqa: PLR0917 - urllib's signature
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        """Raise ``HTTPError`` naming the new server (not the path: it may hold the topic)."""
        to = urlsplit(newurl)
        why = f"redirected to {to.scheme}://{to.netloc}: put the final address in NOTIFY_URL"
        raise urllib.error.HTTPError(req.full_url, code, why, headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_sender(cfg: Config) -> Sender:
    """Sender for ``NOTIFY_KIND`` (``ntfy`` text POST or ``webhook`` JSON POST)."""

    def send(alert: Alert, resolved: bool) -> None:
        headers = {"User-Agent": "blocktop"}
        if cfg.notify_token:
            headers["Authorization"] = f"Bearer {cfg.notify_token}"
        if cfg.notify_kind == "ntfy":
            body = alert.message.encode("utf-8")
            headers |= {
                "Title": alert.title,
                "Priority": "default" if resolved else "high",
                "Tags": "white_check_mark" if resolved else "warning",
                "Content-Type": "text/plain; charset=utf-8",
            }
        else:
            body = json.dumps(
                {
                    "key": alert.key,
                    "title": alert.title,
                    "message": alert.message,
                    "state": "resolved" if resolved else "firing",
                    "source": cfg.source,
                }
            ).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(cfg.notify_url, data=body, headers=headers, method="POST")  # noqa: S310 - http(s) only, validated by config
        with _OPENER.open(req, timeout=SEND_TIMEOUT) as resp:
            if resp.status >= 300:
                raise urllib.error.URLError(f"HTTP {resp.status}")

    return send
