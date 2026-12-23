"""Line editor for ``blocklists.env`` (firewalla-huge-blocklists).

The file is edited as a list of lines and written back byte for byte: lines this module does
not touch are never reformatted. The grammar itself (what counts as a valid list line) is owned
by ``update_dns.sh``; the checks here are only for instant feedback in the UI. The script's
``--validate`` is authoritative and always runs on the candidate before it is installed.

A list line is ``NAME|URL|OUTPUT`` (a ``# `` prefix disables it).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
OUTPUT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*\.conf$")  # same base-name rule as the script
RESERVED_OUTPUTS = frozenset({"unbound_local.conf"})
URL_RE = re.compile(r"^https?://[^\s|]+$")
MAX_LINE = 2048
PARTS = 3  # NAME|URL|OUTPUT


class EnvEditError(ValueError):
    """The requested edit cannot be applied (unknown or duplicate name, bad field)."""


@dataclass(frozen=True, slots=True)
class Entry:
    """One list line of the file."""

    index: int  # line index in the file
    name: str
    url: str
    output: str
    enabled: bool


# How the file's bytes become text and back. ``surrogateescape`` keeps bytes that are not
# UTF-8 (a Latin-1 comment from another editor) as they are, so the text round-trips exactly
# and :func:`sha` equals the Firewalla's ``sha256sum``; with ``replace`` the hashes never
# matched and every edit failed as "changed on the Firewalla".
ENCODING, ERRORS = "utf-8", "surrogateescape"


def decode(raw: bytes) -> str:
    """The file's text (exact: see :data:`ERRORS`)."""
    return raw.decode(ENCODING, ERRORS)


def encode(text: str) -> bytes:
    """The bytes to write back for ``text`` (inverse of :func:`decode`)."""
    return text.encode(ENCODING, ERRORS)


def sha(text: str) -> str:
    """Content hash used for compare-and-swap before writing (of the file's exact bytes)."""
    return hashlib.sha256(encode(text)).hexdigest()


def _split(text: str) -> list[str]:
    return text.split("\n")  # a trailing newline yields a final "" that join restores


def _parse_line(line: str) -> tuple[bool, str, str, str] | None:
    """``(enabled, name, url, output)`` for a list line, else ``None``."""
    body = line.strip()
    enabled = True
    if body.startswith("#"):
        enabled = False
        body = body.lstrip("#").strip()
    parts = body.split("|")
    if len(parts) != PARTS:
        return None
    name, url, output = (p.strip() for p in parts)
    if not (name and url and output) or any(c in output for c in " \t"):
        return None  # the script's own "malformed line" test; --validate has the final say
    return enabled, name, url, output


def entries(text: str) -> list[Entry]:
    """Every list line (enabled or commented-out catalog entry) in file order."""
    out = []
    for i, line in enumerate(_split(text)):
        parsed = _parse_line(line)
        if parsed:
            enabled, name, url, output = parsed
            out.append(Entry(i, name, url, output, enabled))
    return out


def with_conf(output: str) -> str:
    """``output`` with ``.conf`` appended unless it already ends in it (empty stays empty)."""
    output = output.strip()
    return output if not output or output.endswith(".conf") else f"{output}.conf"


def check_fields(name: str, url: str, output: str) -> str | None:
    """First problem with the three fields, or ``None``."""
    if not NAME_RE.fullmatch(name):
        return "name: letters, digits, . _ - only"
    if not URL_RE.fullmatch(url):
        return "url: must be http(s):// with no spaces or |"
    if not OUTPUT_RE.fullmatch(output) or output in RESERVED_OUTPUTS:
        return "output: a plain file name ending in .conf (not unbound_local.conf)"
    if len(name) + len(url) + len(output) + 2 > MAX_LINE:
        return "line too long"
    return None


def _pick(found: list[Entry], name: str) -> Entry:
    """The entry ``name`` refers to: the enabled one, else the first.

    A commented-out copy of a list (its old URL, kept above the active line) has the same
    name. Taken by position, an edit changed the comment, said "saved", and left the list as
    it was.
    """
    same = [e for e in found if e.name == name]
    if not same:
        raise EnvEditError(f"unknown list: {name}")
    return next((e for e in same if e.enabled), same[0])


def _find(text: str, name: str) -> Entry:
    return _pick(entries(text), name)


def _format(name: str, url: str, output: str, *, enabled: bool) -> str:
    line = f"{name}|{url}|{output}"
    return line if enabled else f"# {line}"


def _replace_line(text: str, index: int, line: str) -> str:
    lines = _split(text)
    lines[index] = line
    return "\n".join(lines)


def set_enabled(text: str, name: str, enabled: bool) -> str:
    """Enable or disable a list: add or drop the leading ``# `` only."""
    e = _find(text, name)
    if e.enabled == enabled:
        return text
    return _replace_line(text, e.index, _format(e.name, e.url, e.output, enabled=enabled))


def edit(text: str, name: str, *, url: str | None = None, output: str | None = None) -> str:
    """Change the URL and/or output file of a list (the name is its identity: delete + add)."""
    e = _find(text, name)
    new_url, new_out = url or e.url, with_conf(output or e.output)
    if problem := check_fields(e.name, new_url, new_out):
        raise EnvEditError(problem)
    if new_out != e.output and any(o.output == new_out for o in entries(text) if o.name != name):
        raise EnvEditError(f"output {new_out} is already used by another list")
    return _replace_line(text, e.index, _format(e.name, new_url, new_out, enabled=e.enabled))


def add(text: str, name: str, url: str, output: str | None = None, *, description: str = "") -> str:
    """Append a new enabled list after the last list line (or at the end)."""
    output = with_conf(output or "") or f"{name}.conf"
    if problem := check_fields(name, url, output):
        raise EnvEditError(problem)
    existing = entries(text)
    if any(e.name == name for e in existing):
        raise EnvEditError(f"a list named {name} already exists")
    if any(e.output == output for e in existing):
        raise EnvEditError(f"output {output} is already used by another list")
    lines = _split(text)
    new: list[str] = []
    new.extend(f"# {d.strip()}" for d in description.splitlines() if d.strip())
    new.append(_format(name, url, output, enabled=True))
    if existing:
        at = existing[-1].index + 1
    else:
        at = len(lines) - 1 if lines and lines[-1] == "" else len(lines)
        if at and lines[at - 1].strip():
            new.insert(0, "")
    lines[at:at] = new
    return "\n".join(lines)


def _description_span(lines: list[str], index: int) -> int:
    """First line of the comment block directly above ``index`` that describes it."""
    start = index
    while start > 0:
        prev = lines[start - 1].strip()
        if not prev.startswith("#") or _parse_line(lines[start - 1]) is not None:
            break
        start -= 1
    return start


def delete(text: str, name: str) -> str:
    """Remove a list line and the plain comment lines directly above it.

    A comment block is only removed when no blank line separates it from the list line, so a
    file header or section comment stays.
    """
    e = _find(text, name)
    lines = _split(text)
    start = _description_span(lines, e.index)
    del lines[start : e.index + 1]
    return "\n".join(lines)


def move(text: str, name: str, step: int) -> str:
    """Swap a list with the neighbouring list line (``step`` -1 up, +1 down).

    Order decides which list is credited for a domain several lists share (DEDUPE), so it
    matters. Each list travels with its own description comments.
    """
    es = entries(text)
    pos = es.index(_pick(es, name))
    other = pos + step
    if not 0 <= other < len(es):
        return text
    lines = _split(text)
    a, b = sorted((es[pos], es[other]), key=lambda e: e.index)
    a_start = _description_span(lines, a.index)
    b_start = _description_span(lines, b.index)
    block_a, gap, block_b = (
        lines[a_start : a.index + 1],
        lines[a.index + 1 : b_start],
        lines[b_start : b.index + 1],
    )
    lines[a_start : b.index + 1] = [*block_b, *gap, *block_a]
    return "\n".join(lines)
