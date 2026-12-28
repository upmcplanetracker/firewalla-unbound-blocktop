"""Which web pages may use the web UI.

Browsers let any page open a websocket to any address, also to one on the visitor's LAN, and
textual-serve accepts them all. Without :func:`allowed` a page on the internet could show, read
and drive the UI through the browser of anyone on the LAN who opens it.

:func:`allowed` compares the page's address with the request's ``Host``, and both name the
attacker's site after DNS rebinding: ``evil.example`` serves its page, then points its own name at
the UI's LAN address. The browser takes the UI for that same site. :func:`host_allowed` closes
that: a rebound page can only arrive under a name its owner controls in the public DNS.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from urllib.parse import urlsplit

_DEFAULT_PORT = {"http": ":80", "https": ":443"}
# Endings that exist only on private networks: nobody can register such a name on the internet.
_PRIVATE_SUFFIXES = (
    ".lan", ".local", ".localhost", ".localdomain", ".home.arpa", ".internal", ".home", ".corp",
)  # fmt: skip


def _hostname(netloc: str) -> str:
    """The name in ``host[:port]``: lower case, no port, brackets or trailing dot; ``""`` if bad."""
    try:
        return (urlsplit(f"//{netloc}").hostname or "").rstrip(".")
    except ValueError:
        return ""


def host_allowed(host: str, public_url: str = "", names: Iterable[str] = ()) -> bool:
    """Whether the UI may be used under the name in the request's ``Host`` header.

    Allowed: an IP address, a name without a dot, a name with a private-network ending
    (``nas.lan``), the name in ``WEB_PUBLIC_URL``, and ``names`` (``WEB_ALLOWED_HOSTS``: exact,
    ``*.example.org`` for everything below a domain, or ``*`` for no check at all).
    """
    wanted = {n.lower() for n in names}
    if "*" in wanted:
        return True
    name = _hostname(host)
    if not name:
        return False
    if "." not in name or name.endswith(_PRIVATE_SUFFIXES) or name in wanted:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return True
    if public_url and name == _hostname(urlsplit(public_url).netloc):
        return True
    return any(n.startswith("*.") and name.endswith(n[1:]) for n in wanted)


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
