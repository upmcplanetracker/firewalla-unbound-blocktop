"""Startup summary and web-bind planning (IPv4 + IPv6)."""

from __future__ import annotations

import logging
import os
import platform
import socket
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata

from blocktop import __version__
from blocktop.config import Config

_ARCH = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


@dataclass(frozen=True, slots=True)
class Bind:
    """One listening address of the web UI and whether this host can bind it."""

    host: str
    ok: bool
    reason: str = ""

    @property
    def family(self) -> str:
        """``IPv6`` or ``IPv4``."""
        return "IPv6" if ":" in self.host else "IPv4"

    def url(self, port: int) -> str:
        """Display form such as ``http://[::]:8080``."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{port}"


def _probe(host: str) -> Bind:
    """Try to bind ``host`` on an ephemeral port (detects IPv6 disabled in the container)."""
    v6 = ":" in host
    try:
        with socket.socket(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM) as sock:
            if v6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((host, 0))
    except OSError as exc:
        return Bind(host, False, exc.strerror or "bind failed")
    return Bind(host, True)


def bind_plan(cfg: Config) -> list[Bind]:
    """Probe every configured web address."""
    return [_probe(h) for h in cfg.web_hosts]


def usable_hosts(cfg: Config) -> tuple[list[str], list[Bind]]:
    """Addresses to listen on, and the ones skipped.

    A single explicit address must work (fail fast); for ``*``/``localhost`` a missing
    family (e.g. IPv6 off in the container) is skipped with a warning.
    """
    plan = bind_plan(cfg)
    return [b.host for b in plan if b.ok], [b for b in plan if not b.ok]


def _ssh_version() -> str:
    try:
        out = subprocess.run(
            ["ssh", "-V"],  # noqa: S607 - ssh from PATH, installed in the image
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    return (out.stderr or out.stdout).split(",")[0].strip() or "unknown"


def _pkg(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "?"


def summary_lines(cfg: Config, plan: list[Bind] | None = None) -> list[str]:
    """Human-readable startup report: build, runtime, every variable, web exposure."""
    machine = platform.machine()
    arch = _ARCH.get(machine, machine)
    ref = os.environ.get("BLOCKTOP_BUILD_REF", "") or "unknown"
    sha = (os.environ.get("BLOCKTOP_BUILD_SHA", "") or "unknown")[:12]
    lines = [
        f"blocktop {__version__} | image ref={ref} commit={sha} | arch={arch} ({machine})",
        f"runtime: python {platform.python_version()}, textual {_pkg('textual')}, "
        f"textual-serve {_pkg('textual-serve')}, {_ssh_version()}, "
        f"uid={os.getuid()} gid={os.getgid()}, tz={cfg.tz_name}",
        f"variables ({len(cfg.settings)}; '*' = set, blank = default, 'f' = read from *_FILE):",
    ]
    mark = {"set": "*", "default": " ", "file": "f"}
    lines += [f"  {mark[src]} {name}={value}" for name, value, src in cfg.settings]
    for other in cfg.others:
        lines.append(
            f"Firewalla {other.fw_number}: {other.fw_name} ({other.fw_host}), "
            f"database {other.db_path}, as above except:"
        )
        lines += [f"  {mark[src]} {name}={value}" for name, value, src in other.settings]
    if not cfg.web_enabled:
        lines.append("web: disabled (WEB_ENABLED=false)")
        return lines
    plan = plan if plan is not None else bind_plan(cfg)
    lines.append(f"web: ENABLED, WEB_BIND={cfg.web_bind} -> port {cfg.web_port}, no built-in login")
    for b in plan:
        state = "listening" if b.ok else f"SKIPPED ({b.reason})"
        lines.append(f"  {b.family}: {b.url(cfg.web_port)} {state}")
    if cfg.web_public_url:
        lines.append(f"  public URL for the browser: {cfg.web_public_url}")
    lines.append(
        "  opened by: IP address, name without a dot, .lan and other private names"
        + "".join(f", {n}" for n in cfg.web_allowed_hosts)
        + (" and the public URL" if cfg.web_public_url else "")
        + " (WEB_ALLOWED_HOSTS)"
    )
    lines.append(
        "  inside the container only: host exposure is set by compose.yaml/Quadlet PublishPort"
    )
    return lines


def report(cfg: Config, log: logging.Logger) -> int | None:
    """Log the startup summary; return an exit code if the web UI can't be exposed, else None."""
    plan = bind_plan(cfg) if cfg.web_enabled else []
    for line in summary_lines(cfg, plan):
        log.info("%s", line)
    if not cfg.web_enabled:
        return None
    if not any(b.ok for b in plan):
        log.error("web UI: no WEB_BIND address can be bound; refusing to start")
        return 2
    if len(plan) == 1 and not plan[0].ok:
        log.error("web UI: WEB_BIND address unusable (%s); refusing to start", plan[0].reason)
        return 2
    return None


if __name__ == "__main__":  # pragma: no cover - debugging aid
    from blocktop import config

    print("\n".join(summary_lines(config.load(require_ssh=False))), file=sys.stderr)
