"""Which web pages may open the web UI's websocket.

Browsers let any page open a websocket to any address, also to one on the visitor's LAN, and
textual-serve accepts them all. Without this check a page on the internet could show, read and
drive the UI through the browser of anyone on the LAN who opens it.
"""

from __future__ import annotations

from urllib.parse import urlsplit

_DEFAULT_PORT = {"http": ":80", "https": ":443"}


def _netloc(netloc: str, scheme: str) -> str:
    """``host[:port]`` in lower case, without the scheme's default port."""
    return netloc.lower().removesuffix(_DEFAULT_PORT[scheme])


def allowed(origin: str | None, host: str, public_url: str = "") -> bool:
    """Whether a page at ``origin`` may connect to a server addressed as ``host``.

    Allowed: the UI's own page (same host and port as the request's ``Host``), a page at
    ``WEB_PUBLIC_URL``, and requests without an ``Origin`` header, which browsers always send.
    The scheme is not compared: behind a TLS proxy the page is https and this server http.
    """
    if origin is None:
        return True
    try:
        page, public = urlsplit(origin), urlsplit(public_url)
    except ValueError:
        return False
    if page.scheme not in _DEFAULT_PORT or not page.netloc:  # also "null" (sandboxed pages)
        return False
    mine = {_netloc(host, page.scheme)}
    if public.scheme in _DEFAULT_PORT:
        mine.add(_netloc(public.netloc, public.scheme))
    return _netloc(page.netloc, page.scheme) in mine
