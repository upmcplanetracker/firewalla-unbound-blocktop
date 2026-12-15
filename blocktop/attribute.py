"""Blocklist attribution hook (v2).

v1 ships :class:`NoopAttributor`, which leaves every event unattributed (stored
as the empty string, shown as "-"). v2 will add an index attributor that maps
the Unbound-reported *zone* (exact local-zone name, so no label walking is
needed) to the blocklist file(s) that define it.
"""

from __future__ import annotations

from typing import Protocol

from blocktop.parse import Event

UNATTRIBUTED = ""


class Attributor(Protocol):
    """Maps a blocked event to the blocklist name(s) responsible for it."""

    def attribute(self, ev: Event) -> str:
        """Return a list label, or :data:`UNATTRIBUTED`."""
        ...


class NoopAttributor:
    """v1 attributor: never attributes."""

    def attribute(self, ev: Event) -> str:
        """Return :data:`UNATTRIBUTED` for every event."""
        return UNATTRIBUTED
