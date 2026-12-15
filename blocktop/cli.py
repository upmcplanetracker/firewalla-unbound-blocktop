"""Command-line entry points.

``blocktop``              TUI (default; ``podman exec -it blocktop blocktop``)
``blocktop daemon``       puller/ingest/retention loop
``blocktop supervise``    container entrypoint: daemon (+ optional web UI), restarts on crash
``blocktop web``          serve the TUI over HTTP via textual-serve
``blocktop healthcheck``  exit 0 if the daemon heartbeat is fresh
``blocktop check-config`` validate the environment and exit
"""

from __future__ import annotations

import logging
import signal
import subprocess
import sys
import threading
import time

from blocktop import config

HEALTH_MAX_AGE = 60
_RESTART_BACKOFF_MAX = 60


def _logging(level: str) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=level,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stderr,
    )


def _load(require_ssh: bool) -> config.Config:
    try:
        return config.load(require_ssh=require_ssh)
    except config.ConfigError as exc:
        print(f"blocktop: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _healthcheck() -> int:
    cfg = _load(require_ssh=False)
    try:
        age = time.time() - cfg.health_path.stat().st_mtime
    except FileNotFoundError:
        print("unhealthy: no heartbeat", file=sys.stderr)
        return 1
    if age > HEALTH_MAX_AGE:
        print(f"unhealthy: heartbeat {age:.0f}s old", file=sys.stderr)
        return 1
    return 0


def _supervise() -> int:
    """Run the daemon (and web UI) as children; restart on crash; forward SIGTERM."""
    cfg = _load(require_ssh=True)
    _logging(cfg.log_level)
    log = logging.getLogger("blocktop.supervise")
    stop = threading.Event()
    children: dict[str, subprocess.Popen[bytes]] = {}
    commands = {"daemon": [sys.executable, "-m", "blocktop", "daemon"]}
    if cfg.web_enabled:
        commands["web"] = [sys.executable, "-m", "blocktop", "web"]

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
    return 0


def _ui() -> int:
    cfg = _load(require_ssh=False)
    from blocktop.ui.app import run  # noqa: PLC0415 - keep daemon free of textual

    run(cfg)
    return 0


def _daemon() -> int:
    cfg = _load(require_ssh=True)
    _logging(cfg.log_level)
    from blocktop.daemon import main as daemon_main  # noqa: PLC0415

    return daemon_main(cfg)


def _web() -> int:
    cfg = _load(require_ssh=False)
    _logging(cfg.log_level)
    from textual_serve.server import Server  # noqa: PLC0415

    Server(
        f"{sys.executable} -m blocktop ui", host=cfg.web_host, port=cfg.web_port, title="blocktop"
    ).serve()
    return 0


def _check_config() -> int:
    _load(require_ssh=True)
    print("configuration OK")
    return 0


_COMMANDS = {
    "ui": _ui,
    "tui": _ui,
    "daemon": _daemon,
    "supervise": _supervise,
    "web": _web,
    "healthcheck": _healthcheck,
    "check-config": _check_config,
}


def main(argv: list[str] | None = None) -> int:
    """Dispatch a subcommand (default: ``ui``)."""
    args = sys.argv[1:] if argv is None else argv
    handler = _COMMANDS.get(args[0] if args else "ui")
    if handler is None:
        print(__doc__, file=sys.stderr)
        return 2
    return handler()
