"""Reputation lookup links (``LOOKUP_URL``, default Cisco Talos) for a domain and its parents.

Names come from the Firewalla log, so links are only built for plain DNS names
(:func:`blocktop.allow.is_safe_domain`) and the name is URL-quoted into the template.
"""

from __future__ import annotations

from urllib.parse import quote

from blocktop import config
from blocktop.allow import is_safe_domain
from blocktop.sites import site_of

DEFAULT_LOOKUP_URL = config.DEFAULT_LOOKUP_URL


def lookup_url(template: str, domain: str) -> str | None:
    """The lookup URL for ``domain``, or ``None`` if lookups are off or the name is unsafe."""
    name = domain.lower().rstrip(".")
    if not template or not is_safe_domain(name):
        return None
    return template.replace("{domain}", quote(name, safe=""))


def lookup_chain(domain: str) -> list[str]:
    """``domain`` and each parent down to its registrable site, most specific first.

    ``a.b.nytimes.com`` → ``a.b.nytimes.com``, ``b.nytimes.com``, ``nytimes.com``.
    """
    name = domain.lower().rstrip(".")
    site = site_of(name)
    chain = [name]
    while chain[-1] != site and "." in chain[-1]:
        chain.append(chain[-1].split(".", 1)[1])
    return chain
