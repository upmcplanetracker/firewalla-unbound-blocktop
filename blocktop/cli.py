"""Command-line entry points.

``blocktop``              TUI (default; ``podman exec -it blocktop blocktop``)
``blocktop daemon``       puller/ingest/retention loop
``blocktop supervise``    container entrypoint: daemon (+ optional web UI), restarts on crash
``blocktop web``          serve the TUI over HTTP via textual-serve
``blocktop healthcheck``  exit 0 if the daemon heartbeat is fresh
``blocktop check-config`` validate the environment and exit
``blocktop forget-clients`` delete every stored client (MACs, IPs, per-device counts)
``blocktop reimport``     add blocks the raw log mirrors have but the database lacks
                          (``--dry-run``: only say how many)

With several Firewallas (``FW2_HOST`` ...), ``--fw N`` picks one for the TUI, ``daemon``,
``forget-clients`` and ``reimport``. Without it the TUI starts on the first and the others do all.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from blocktop import config, origin, sessions, startup

if TYPE_CHECKING:
    from aiohttp import web
    from aiohttp.typedefs import Handler, Middleware

HEALTH_MAX_AGE = 60
_MAX_LOGGED_HOSTS = 50  # refused names logged, once each
_RESTART_BACKOFF_MAX = 60

# textual-serve's page leaves the keyboard unfocused until the terminal is clicked. Focus
# xterm's input once the app has drawn (``-first-byte`` is set by textual.js).
_FOCUS_SCRIPT = """<script>
new MutationObserver((_, observer) => {
  const input = document.querySelector("#terminal .xterm-helper-textarea");
  if (input && document.body.classList.contains("-first-byte")) {
    input.focus();
    observer.disconnect();
  }
}).observe(document.body, { subtree: true, childList: true, attributes: true });
</script>
"""


# textual-serve sizes the terminal to ``100vh``, which on a phone is the page height with the
# browser's address bar hidden, so the footer lands below the visible screen. ``dvh`` is the
# height actually visible (browsers without it keep ``100vh``).
_VIEWPORT_STYLE = """<style>
html, body { height: 100%; overflow: hidden; }
.textual-terminal { height: 100vh !important; height: 100dvh !important; }
</style>
"""


def _with_focus_script(html: str) -> str:
    """Add the autofocus script and the mobile-height fix to the web UI's index page."""
    return html.replace("</body>", f"{_VIEWPORT_STYLE}{_FOCUS_SCRIPT}</body>", 1)


class _ZoneFormatter(logging.Formatter):
    """Log timestamps in ``TZ``, ISO 8601 with the UTC offset."""

    def __init__(self, fmt: str, tz: ZoneInfo) -> None:
        super().__init__(fmt)
        self.tz = tz

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        """``2026-12-16T05:15:01-05:00``."""
        return datetime.fromtimestamp(record.created, self.tz).isoformat(timespec="seconds")


def _logging(level: str, tz: ZoneInfo, firewalla: str = "") -> None:
    """Log to stderr; ``firewalla`` marks the lines of one daemon among several."""
    handler = logging.StreamHandler(sys.stderr)
    mark = f"[{firewalla}] " if firewalla else ""
    handler.setFormatter(
        _ZoneFormatter(f"%(asctime)s %(levelname)s {mark}%(name)s: %(message)s", tz)
    )
    logging.basicConfig(level=level, handlers=[handler])


def _load(require_ssh: bool) -> config.Config:
    try:
        cfg = config.load(require_ssh=require_ssh)
    except config.ConfigError as exc:
        print(f"blocktop: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    # SQLite's temp files (a VACUUM copies the whole database) go beside the database, not to
    # the container's 64 MB /tmp: the weekly VACUUM failed as "disk is full" for any database
    # over that size. SQLite reads this when the module is first imported, so it must be set
    # before ``blocktop.store`` is.
    os.environ.setdefault("SQLITE_TMPDIR", str(cfg.db_path.parent))
    return cfg


def _pick(cfg: config.Config, number: int | None) -> tuple[config.Config, ...]:
    """The Firewalla ``--fw`` names, or all of them without it."""
    found = tuple(c for c in cfg.firewallas if number in (None, c.fw_number))
    if not found:
        known = ", ".join(f"{c.fw_number} ({c.fw_name})" for c in cfg.firewallas)
        print(f"blocktop: no Firewalla {number}. Configured: {known}", file=sys.stderr)
        raise SystemExit(2)
    return found


def _healthcheck() -> int:
    """Unhealthy as soon as the daemon of one Firewalla is."""
    for cfg in _load(require_ssh=False).firewallas:
        which = f" ({cfg.fw_name})" if cfg.several else ""
        try:
            age = time.time() - cfg.health_path.stat().st_mtime
        except FileNotFoundError:
            print(f"unhealthy: no heartbeat{which}", file=sys.stderr)
            return 1
        # In the future: written before the clock was set back. A running daemon rewrites it
        # within seconds; a stuck one stayed "healthy" until that time came round again.
        if abs(age) > HEALTH_MAX_AGE:
            print(f"unhealthy: heartbeat {age:.0f}s old{which}", file=sys.stderr)
            return 1
    return 0


def _commands_for(cfg: config.Config, web: bool) -> dict[str, list[str]]:
    """Child processes of the supervisor: a daemon per Firewalla, and the web UI."""
    run = [sys.executable, "-m", "blocktop"]
    commands = {"daemon": [*run, "daemon"]}
    if cfg.several:
        commands = {
            f"daemon {c.fw_number} ({c.fw_name})": [*run, "daemon", "--fw", str(c.fw_number)]
            for c in cfg.firewallas
        }
    if web:
        commands["web"] = [*run, "web"]
    return commands


def _supervise(*, web: bool = True) -> int:
    """Run the daemons (and web UI) as children; restart on crash; stop them on SIGTERM."""
    cfg = _load(require_ssh=True)
    _logging(cfg.log_level, cfg.tz)
    log = logging.getLogger("blocktop.supervise")
    if web and startup.report(cfg, log) is not None:
        return 2
    stop = threading.Event()
    children: dict[str, subprocess.Popen[bytes]] = {}
    commands = _commands_for(cfg, web and cfg.web_enabled)

    def _term(signum: int, _frame: object) -> None:
        log.info("signal %d: shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    backoff = dict.fromkeys(commands, 1)
    started: dict[str, float] = {}
    while not stop.is_set():
        for name, argv in commands.items():
            proc = children.get(name)
            if proc is not None and proc.poll() is None:
                continue
            if proc is not None:
                ran = time.monotonic() - started[name]
                backoff[name] = 1 if ran > 300 else min(backoff[name] * 2, _RESTART_BACKOFF_MAX)
                log.warning("%s exited %s; restarting in %ds", name, proc.returncode, backoff[name])
                if stop.wait(backoff[name]):
                    break
            children[name] = subprocess.Popen(argv)
            started[name] = time.monotonic()
        stop.wait(1)
    for proc in children.values():
        if proc.poll() is None:
            proc.terminate()
    for proc in children.values():
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    return 0


def _ui(number: int | None = None) -> int:
    cfg = _load(require_ssh=False)
    start = _pick(cfg, number)[0].fw_number
    from blocktop.ui.app import run  # noqa: PLC0415 - keep daemon free of textual

    run(cfg, start=start)
    return 0


def _ui_web() -> int:
    """The TUI as served by ``blocktop web``: same app, flagged as the web surface."""
    cfg = _load(require_ssh=False)
    from blocktop.ui.app import run  # noqa: PLC0415

    run(cfg, surface="web")
    return 0


def _daemon(number: int | None = None) -> int:
    """The daemon of one Firewalla; with several and no ``--fw``, one process for each."""
    first = _load(require_ssh=True)
    if first.several and number is None:
        return _supervise(web=False)
    cfg = _pick(first, number)[0]
    _logging(cfg.log_level, cfg.tz, cfg.fw_name if cfg.several else "")
    from blocktop.daemon import main as daemon_main  # noqa: PLC0415

    return daemon_main(cfg)


def _host_guard(cfg: config.Config, log: logging.Logger) -> Middleware:
    """Refuse every request made under a name that is not this UI's (see :mod:`blocktop.origin`)."""
    from aiohttp import web  # noqa: PLC0415

    logged: set[str] = set()

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        if origin.host_allowed(request.host, cfg.web_public_url, cfg.web_allowed_hosts):
            return await handler(request)
        if request.host not in logged and len(logged) < _MAX_LOGGED_HOSTS:
            logged.add(request.host)
            log.warning(
                "refused a request for the name %.200r. If that is this UI's address, add the "
                "name to WEB_ALLOWED_HOSTS",
                request.host,
            )
        raise web.HTTPForbidden(
            text="This page was opened under a name it does not know, so it was refused "
            "(protection against DNS rebinding).\n\nIf the name in your address bar is yours, "
            "add it to WEB_ALLOWED_HOSTS and restart, or open the page by IP address.\n"
        )

    return guard


def _web() -> int:
    cfg = _load(require_ssh=False)
    _logging(cfg.log_level, cfg.tz)
    log = logging.getLogger("blocktop.web")
    from aiohttp import web  # noqa: PLC0415
    from textual_serve.server import Server  # noqa: PLC0415

    hosts, skipped = startup.usable_hosts(cfg)
    for b in skipped:
        log.warning("%s %s not available (%s); skipped", b.family, b.host, b.reason)
    if not hosts:
        log.error("no usable WEB_BIND address")
        return 2

    limit = sessions.SessionLimit(cfg.web_max_sessions)

    class _Serve(Server):
        """Build the browser's websocket URL from the request, not the bind address."""

        async def _make_app(self):  # type: ignore[no-untyped-def]
            app = await super()._make_app()
            app.middlewares.append(_host_guard(cfg, log))
            if cfg.api_enabled:
                from blocktop.api import add_routes  # noqa: PLC0415

                add_routes(app, cfg)
            if cfg.metrics_enabled:
                from blocktop import metrics  # noqa: PLC0415

                metrics.add_routes(app, cfg)
            return app

        async def handle_index(self, request):  # type: ignore[no-untyped-def]
            if not await limit.free():
                return web.Response(
                    text=limit.busy_page("blocktop"), content_type="text/html", status=503
                )
            if not cfg.web_public_url:
                proto = request.headers.get("X-Forwarded-Proto", request.scheme)
                self.public_url = f"{'https' if proto == 'https' else 'http'}://{request.host}"
            response = await super().handle_index(request)
            if isinstance(response, web.Response) and response.text:
                response.text = _with_focus_script(response.text)
            return response

        async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
            page = request.headers.get("Origin")
            if not origin.allowed(page, request.host, cfg.web_public_url):
                log.warning(
                    "refused a connection from the page %.200r: this UI is %.200r. Open it at "
                    "that address, or set WEB_PUBLIC_URL to the one you use",
                    page,
                    cfg.web_public_url or request.host,
                )
                raise web.HTTPForbidden(text="cross-origin websocket refused")
            try:
                async with limit.hold():
                    return await super().handle_websocket(request)
            except sessions.NoFreeSession:
                log.warning("refused a page: %d are open (WEB_MAX_SESSIONS)", limit.active)
                raise web.HTTPServiceUnavailable(text="too many open pages") from None

    server = _Serve(
        f"{sys.executable} -m blocktop ui-web",
        host=hosts[0],
        port=cfg.web_port,
        title="blocktop",
        public_url=cfg.web_public_url or None,
    )
    # textual-serve passes ``host`` straight to aiohttp, which accepts a list of hosts
    # (one socket per address): that is how both IPv4 and IPv6 are served.
    server.host = hosts  # type: ignore[assignment]
    if not cfg.web_public_url:
        # textual-serve's banner prints ``public_url``; per request it is replaced (see _Serve),
        # so use it to show every address actually bound instead of just the first.
        server.public_url = " and ".join(
            f"http://[{h}]:{cfg.web_port}" if ":" in h else f"http://{h}:{cfg.web_port}"
            for h in hosts
        )
    server.serve()
    return 0


def _check_config() -> int:
    cfg = _load(require_ssh=True)
    print("configuration OK")
    if cfg.several:
        for c in cfg.firewallas:
            print(f"  {c.fw_number}  {c.fw_name} ({c.fw_host})")
    return 0


def _forget_clients(number: int | None = None) -> int:
    for cfg in _pick(_load(require_ssh=False), number):
        if cfg.several:
            print(f"{cfg.fw_name}:")
        _forget_clients_of(cfg)
    return 0


def _forget_clients_of(cfg: config.Config) -> None:
    from blocktop import store  # noqa: PLC0415

    if not cfg.db_path.exists():
        print("no database yet: nothing to forget")
        return
    conn = store.connect_rw(cfg.db_path)
    try:
        done = store.forget_clients(conn)
    finally:
        conn.close()
    print(
        f"forgot clients: {done['clients']} devices, {done['hits']} count rows, "
        f"{done['live_events']} live events, {done['acl_events']} ACL rows"
    )
    if cfg.clients_enabled:
        print("CLIENTS is still on: new blocks will get clients again")


def _reimport(number: int | None = None, *, dry_run: bool = False) -> int:
    first = _load(require_ssh=False)
    _logging(first.log_level, first.tz)
    failed = 0
    for cfg in _pick(first, number):
        if cfg.several:
            print(f"{cfg.fw_name}:", flush=True)
        failed |= _reimport_one(cfg, dry_run)
    return failed


def _reimport_one(cfg: config.Config, dry_run: bool) -> int:
    from blocktop import reimport, store  # noqa: PLC0415

    if not cfg.db_path.exists():
        print("no database yet: start the daemon and wait for a pull first", file=sys.stderr)
        return 1
    conn = store.connect_rw(cfg.db_path)
    try:
        res = reimport.run(cfg, conn, dry_run=dry_run)
    except reimport.ReimportError as exc:
        print(f"blocktop: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(
        f"read {res.files} mirror files: {res.lines:,} lines, {res.errors:,} unreadable, "
        f"{res.outside:,} outside DAYS_KEEP_DATA"
    )
    if res.duplicates:
        print(f"left out as copies: {', '.join(res.duplicates)}")
    verb = "would add" if dry_run else "added"
    if res.oldest is None or res.newest is None:
        print(f"{verb} nothing: the database has every block in the mirrors")
        return 0
    first, last = (
        datetime.fromtimestamp(t, cfg.tz).strftime("%Y-%m-%d %H:%M")
        for t in (res.oldest, res.newest)
    )
    print(f"{verb} {res.added:,} blocks of {res.domains:,} domains ({first} to {last})")
    return 0


_COMMANDS = {
    "ui-web": _ui_web,
    "supervise": _supervise,
    "web": _web,
    "healthcheck": _healthcheck,
    "check-config": _check_config,
}
# These take ``--fw N``.
_PER_FIREWALLA = {
    "ui": _ui,
    "tui": _ui,
    "daemon": _daemon,
    "forget-clients": _forget_clients,
    "reimport": _reimport,
}


def main(argv: list[str] | None = None) -> int:
    """Dispatch a subcommand (default: ``ui``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    number = None
    if "--fw" in args:
        at = args.index("--fw")
        value = args[at + 1] if at + 1 < len(args) else ""
        if not (value.isascii() and value.isdecimal()):
            print("usage: --fw N (the number in FW2_HOST; 1 is FW_HOST)", file=sys.stderr)
            return 2
        number = int(value)
        del args[at : at + 2]
    name = args[0] if args else "ui"
    if name == "reimport" and args[1:] == ["--dry-run"]:
        return _reimport(number, dry_run=True)
    if name == "reimport" and len(args) > 1:  # a mistyped --dry-run must not write
        print("usage: blocktop reimport [--dry-run] [--fw N]", file=sys.stderr)
        return 2
    if name in _PER_FIREWALLA:
        return _PER_FIREWALLA[name](number)
    if name not in _COMMANDS or number is not None:
        print(__doc__, file=sys.stderr)
        return 2
    return _COMMANDS[name]()
