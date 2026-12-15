"""Registrable-site grouping for the tree view (``a.b.doubleclick.net`` -> ``doubleclick.net``)."""

from __future__ import annotations

from functools import lru_cache

# Second-level labels that, under a 2-letter ccTLD, make a 3-label registrable name
# (``example.co.uk``, ``example.com.au``). Small built-in heuristic instead of the full
# Public Suffix List: no dependency and no network, at the cost of rare mis-grouping
# (e.g. private suffixes such as ``github.io`` group under ``github.io``).
_SECOND_LEVEL = frozenset({"co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go", "mil"})


@lru_cache(maxsize=65536)
def site_of(domain: str) -> str:
    """Return the registrable domain of ``domain`` (lower-case, no trailing dot)."""
    labels = domain.rstrip(".").lower().split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])
