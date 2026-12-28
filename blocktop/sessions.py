"""How many browser pages may run the UI at once.

textual-serve starts one app process per page and has no limit of its own. The container has one
(memory), and past it the kernel kills a process: any page, or the server itself.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

RETRY_SECONDS = 5  # how often the "all pages in use" page tries again
# A page that is reloaded or closed gives its place back only once its process has ended.
WAIT_SECONDS = 3.0
_POLL = 0.1


class NoFreeSession(Exception):
    """Every place is taken."""


class SessionLimit:
    """Counts running pages. Used from one event loop, so the counter needs no lock."""

    def __init__(self, limit: int, wait: float | None = None) -> None:
        self.limit = limit
        self.active = 0
        self._wait = WAIT_SECONDS if wait is None else wait

    async def free(self) -> bool:
        """Whether a page may start, waiting a moment for one that is just closing."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait
        while self.active >= self.limit:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_POLL)
        return True

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Take a place for the length of the block; :class:`NoFreeSession` if there is none."""
        if not await self.free():
            raise NoFreeSession
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1

    def busy_page(self, title: str) -> str:
        """HTML that says why there is no UI, and tries again by itself."""
        name = html.escape(title)
        pages = "1 other page" if self.limit == 1 else f"{self.limit} other pages"
        return (
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{name}</title>'
            f'<meta http-equiv="refresh" content="{RETRY_SECONDS}">'
            '<meta name="viewport" content="width=device-width">'
            "<style>body{background:#0c181f;color:#eee;font:16px monospace;padding:2em}</style>"
            f"</head><body><p>{name} is open in {pages}, the most it allows.</p>"
            f"<p>Close one. This page tries again every {RETRY_SECONDS} seconds.</p>"
            "<p>The limit is WEB_MAX_SESSIONS. Raise it together with the container's memory limit."
            "</p></body></html>"
        )
