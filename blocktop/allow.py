"""Copy-ready Unbound allow commands for a blocked domain (display only, never executed).

Two forms are produced for the drill-down:

* **now**: ``unbound-control local_zone <name>. transparent``. Takes effect at once without a
  reload (it also changes the type of an existing zone) but is lost when Unbound restarts.
* **persistent**: an idempotent append of ``local-zone: "<name>." transparent`` to
  ``ALLOW_FILE``. The more specific zone wins over a blocking parent zone. For an exact
  duplicate the file that sorts last wins, which is the blocklist, not ``00-…``;
  update_dns.sh 3.2.7+ therefore leaves allowed names out of its lists.

Domain names come from the Firewalla log, so they are untrusted: commands are only built
for names made of letters, digits, ``-``, ``_`` and ``.``.
"""

from __future__ import annotations

import re
import shlex

from blocktop.config import Config

_ALLOW_LINE = re.compile(
    r'^\s*local-zone:\s*"?(?P<name>[^"\s]+?)\.?"?\s+'
    r"(?P<type>transparent|always_transparent|typetransparent)\s*(?:#.*)?$"
)
MAX_ALLOW_BYTES = 65536
_SAFE_DOMAIN = re.compile(r"^(?!.*\.\.)[a-z0-9_-][a-z0-9_.-]{0,252}$")


# A hand-edited file may end without a newline: appending would glue the new entry to its
# last line and break Unbound's config. (tail -c1 of a file ending in "\n" is empty.)
_NEWLINE = '{ [ -z "$(tail -c1 "$F")" ] || echo >> "$F"; }'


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
        f"{_NEWLINE}; "
        'grep -qxF "$L" "$F" || echo "$L" >> "$F"'
    )
    return now, persistent


def _allow_parts(cfg: Config, name: str) -> tuple[str, str, str]:
    """Quoted ``F=`` path, ``L=`` line and the unbound-control prefix for a safe ``name``."""
    u = cfg.fw_unbound_dir
    ctl = f"LD_LIBRARY_PATH={u} {u}/unbound-control -c {u}/unbound.conf"
    line = f'    local-zone: "{name}." transparent'
    return f"F={shlex.quote(cfg.allow_file)}", f"L={shlex.quote(line)}", ctl


def apply_command(cfg: Config, domain: str) -> str | None:
    """One command that allows ``domain`` now and persistently (run by blocktop's worker).

    The file entry is written first; its failure fails the command. The live change is
    best effort and prints ``NOW_OK`` or ``NOW_FAIL``. ``None`` if the name is unsafe.
    """
    name = domain.lower().rstrip(".")
    if not is_safe_domain(name):
        return None
    f, line, ctl = _allow_parts(cfg, name)
    return (
        f'{f}; {line}; {{ [ -s "$F" ] || echo server: > "$F"; }} && {_NEWLINE} && '
        f'{{ grep -qxF "$L" "$F" || echo "$L" >> "$F"; }} && '
        f"{{ {ctl} local_zone {name}. transparent >/dev/null 2>&1"
        " && echo NOW_OK || echo NOW_FAIL; }"
    )


def remove_command(cfg: Config, domain: str) -> str | None:
    """One command that removes the exact entry :func:`apply_command` wrote (file only).

    Prints ``REMOVED``, or ``NO_ENTRY`` if there is no such line (an entry written by hand in
    another form, which is left alone).

    Unbound keeps the live allowance until it restarts or the lists are updated; removing a
    zone from the running server could unblock a listed name, so that is not attempted.

    The file lives in Unbound's include directory, so it is never rewritten in place: the
    new version goes to a hidden temp file beside it (Unbound skips dot files; the name
    matches what update_dns.sh removes if it is ever left behind) and is renamed over it.
    grep exit 1 (no line left) is fine; 2 (read/write error) fails without touching it.
    """
    name = domain.lower().rstrip(".")
    if not is_safe_domain(name):
        return None
    f, line, _ctl = _allow_parts(cfg, name)
    return (
        f'{f}; {line}; [ -f "$F" ] || {{ echo NO_ENTRY; exit 0; }}; '
        'grep -qxF -- "$L" "$F"; rc=$?; [ "$rc" = 1 ] && { echo NO_ENTRY; exit 0; }; '
        '[ "$rc" = 0 ] || exit 1; '
        'T="$(dirname -- "$F")/.$(basename -- "$F").tmp.$$"; '
        'cp -p -- "$F" "$T" || { rm -f -- "$T"; exit 1; }; '
        'grep -vxF -- "$L" "$F" > "$T"; rc=$?; '
        'if [ "$rc" -le 1 ] && sync -- "$T" && mv -f -- "$T" "$F"; then echo REMOVED; exit 0; fi; '
        'rm -f -- "$T"; exit 1'
    )


def parse_allow_file(text: str) -> list[str]:
    """Names allowed by ``local-zone: "<name>." transparent`` (and its variants) lines.

    Lower-cased, trailing dot dropped, de-duplicated, in file order. Unrelated lines,
    comments and other zone types are ignored.
    """
    names: list[str] = []
    for line in text.splitlines():
        m = _ALLOW_LINE.match(line)
        if m:
            name = m["name"].lower().rstrip(".")
            if name and name not in names:
                names.append(name)
    return names
