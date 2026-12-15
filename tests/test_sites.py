"""Registrable-site grouping and the grouped top query."""

from __future__ import annotations

import pytest

from blocktop.sites import site_of


@pytest.mark.parametrize(
    ("domain", "site"),
    [
        ("ad.doubleclick.net.", "doubleclick.net"),
        ("a.b.c.gvt2.com", "gvt2.com"),
        ("rlcdn.com", "rlcdn.com"),
        ("tracker.example.co.uk", "example.co.uk"),
        ("x.example.com.au", "example.com.au"),
        ("localhost", "localhost"),
        ("Foo.BAR.org", "bar.org"),
    ],
)
def test_site_of(domain: str, site: str) -> None:
    assert site_of(domain) == site
