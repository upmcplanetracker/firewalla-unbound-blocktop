"""Copy-ready Unbound allow commands for a blocked domain (display only, never executed).

Two forms are produced for the drill-down:

* **now**: ``unbound-control local_zone <name>. transparent``. Takes effect at once without a
  reload (it also changes the type of an existing zone) but is lost when Unbound restarts.
* **persistent**: an idempotent append of ``local-zone: "<name>." transparent`` to
  ``ALLOW_FILE``. The more specific zone wins over a blocking parent zone; for an exact
  duplicate Unbound keeps the first definition, so the file must sort before the
  blocklist files (default name starts with ``00-``).

Domain names come from the Firewalla log, so they are untrusted: commands are only built
for names made of letters, digits, ``-``, ``_`` and ``.``.
"""

from __future__ import annotations

import re
import shlex

from blocktop.config import Config

_SAFE_DOMAIN = re.compile(r"^(?!.*\.\.)[a-z0-9_-][a-z0-9_.-]{0,252}$")


def is_safe_domain(domain: str) -> bool:
    """True if ``domain`` can be pasted into a shell and an Unbound config verbatim."""
    return bool(_SAFE_DOMAIN.fullmatch(domain))


def allow_commands(cfg: Config, domain: str) -> tuple[str, str] | None:
    """Return ``(now, persistent)`` shell commands for ``domain``, or ``None`` if unsafe."""
    name = domain.lower().rstrip(".")
    if not is_safe_domain(name):
        return None
    u = cfg.fw_unbound_dir
    now = f"LD_LIBRARY_PATH={u} {u}/unbound-control -c {u}/unbound.conf"
    now += f" local_zone {name}. transparent"
    line = shlex.quote(f'    local-zone: "{name}." transparent')
    path = shlex.quote(cfg.allow_file)
    persistent = (
        f"F={path}; L={line}; "
        '[ -s "$F" ] || echo server: > "$F"; '
        'grep -qxF "$L" "$F" || echo "$L" >> "$F"'
    )
    return now, persistent
