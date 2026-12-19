"""Display names for the ``client`` column: device names, networks and the special values.

``client`` is a MAC (from the dnsmasq ACL log, :mod:`blocktop.acl`), ``fw`` (the Firewalla's
own lookups), ``*`` (several devices in the same second), ``?`` (no ACL line found), dnsmasq's
loopback address (blocks from before client tracking, or with ``CLIENTS=off``) or an IP: a
device that queried Unbound directly, or one dnsmasq logged without a MAC that Firewalla has
no device for.

A MAC's name, first match wins:

1. ``CLIENT_NAMES`` (yours, in the blocktop config)
2. the name set in the Firewalla app (Redis ``host:mac:<MAC>`` field ``name``)
3. Firewalla's own ``<host>.lan`` name (``userLocalDomain`` / ``localDomain`` + suffix)
4. the DHCP hostname (``dhcpName`` / ``dnsmasq.dhcp.leaseName``)
5. the Bonjour name Firewalla learned (``bname`` / ``bonjourName``): last resort, because it
   can be wrong (a host sharing a printer)
6. the MAC

Firewalla names are data from the network (a device picks its own DHCP name): they are
cleaned here (control characters removed, length capped) and callers still render them as
plain text, never as markup.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Mapping, Sequence

from blocktop.config import PLACEHOLDER_MACS, Config
from blocktop.store import (
    CLIENT_FIREWALLA,
    CLIENT_SEVERAL,
    CLIENT_UNKNOWN,
    LOOPBACK_CLIENTS,
    ClientNames,
)

SEVERAL_LABEL = "several clients"
UNKNOWN_LABEL = "unknown client"
FIREWALLA_LABEL = "this Firewalla"
_SPECIAL_LABELS = {
    CLIENT_SEVERAL: SEVERAL_LABEL,
    CLIENT_UNKNOWN: UNKNOWN_LABEL,
    CLIENT_FIREWALLA: FIREWALLA_LABEL,
    # dnsmasq's "no MAC" placeholder, stored as a device before v1.2.5
    **dict.fromkeys(PLACEHOLDER_MACS, UNKNOWN_LABEL),
}
BEFORE_LABEL = "before client tracking"
DEFAULT_LAN_SUFFIX = "lan"
MAX_NAME = 64
_HOST_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_SUFFIX = re.compile(r"[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})*")

Names = Mapping[str, ClientNames]


def clean(value: str) -> str:
    """A name from Firewalla made safe to show: no control/format characters, single spaces,
    at most :data:`MAX_NAME` characters."""
    kept = "".join(ch for ch in value if unicodedata.category(ch)[0] != "C")
    return " ".join(kept.split())[:MAX_NAME]


def from_firewalla(fields: Sequence[str], suffix: str) -> ClientNames:
    """``ClientNames`` from ``[name, userLocalDomain, localDomain, dhcpName, leaseName, bname,
    bonjourName]`` (missing trailing fields count as empty)."""
    name, user_local, local, dhcp, lease, bname, bonjour = (
        clean(f) for f in (*fields, *([""] * 7))[:7]
    )
    suffix = suffix.strip().strip(".")
    suffix = suffix if _SUFFIX.fullmatch(suffix) else DEFAULT_LAN_SUFFIX
    host = next((h for h in (user_local, local) if _HOST_LABEL.fullmatch(h)), "")
    lan = f"{host}.{suffix}".lower() if host else ""
    # The Bonjour name rides in the last slot: it is only reached when nothing else is known.
    return ClientNames(name, lan, dhcp or lease or bname or bonjour)


def label(cfg: Config, client: str, names: Names | None = None) -> str:
    """Short name for a client value (see the module docstring for the order)."""
    special = _SPECIAL_LABELS.get(client)
    if special is not None:
        return special
    if client in LOOPBACK_CLIENTS:
        return BEFORE_LABEL if cfg.clients_enabled else client
    if client in cfg.client_names:
        return cfg.client_names[client]
    fw = (names or {}).get(client)
    if fw is not None:
        return fw.fw_name or fw.lan_name or fw.dhcp_name or client
    return client


def is_device(client: str) -> bool:
    """True for a real device (MAC or direct IP), false for the special values."""
    return (
        client not in {CLIENT_SEVERAL, CLIENT_UNKNOWN, CLIENT_FIREWALLA}
        and client not in LOOPBACK_CLIENTS
        and client not in PLACEHOLDER_MACS
    )


def network_of(cfg: Config, *ips: str) -> str:
    """``CLIENT_NETWORKS`` label of the first address that falls in a configured network."""
    for ip in ips:
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        for net_label, net in cfg.client_networks:
            if addr.version == net.version and addr in net:
                return net_label
    return ""


def addresses(client: str, addrs: Mapping[str, tuple[str, str]]) -> tuple[str, str]:
    """``(ip4, ip6)`` for a client: newest from the ACL log, or the value itself for an IP."""
    if client in addrs:
        return addrs[client]
    try:
        addr = ipaddress.ip_address(client)
    except ValueError:
        return "", ""
    return (client, "") if addr.version == 4 else ("", client)


def detail_rows(
    cfg: Config, client: str, addrs: Mapping[str, tuple[str, str]], names: Names | None = None
) -> list[tuple[str, str]]:
    """``(field, value)`` rows for the client screen; only fields that are known."""
    ip4, ip6 = addresses(client, addrs)
    fw = (names or {}).get(client)
    rows = [
        ("Name in blocktop (CLIENT_NAMES)", cfg.client_names.get(client, "")),
        ("Name in the Firewalla app", fw.fw_name if fw else ""),
        ("Firewalla .lan name", fw.lan_name if fw else ""),
        ("DHCP hostname", fw.dhcp_name if fw else ""),
        ("MAC", client if client in addrs else ""),
        ("IPv4", ip4),
        ("IPv6", ip6),
        ("Network", network_of(cfg, ip4, ip6)),
    ]
    return [(k, v) for k, v in rows if v]


def details(
    cfg: Config, client: str, addrs: Mapping[str, tuple[str, str]], names: Names | None = None
) -> list[str]:
    """``[name, mac, ip4, ip6, network]`` parts that are known (one-line summary, API)."""
    ip4, ip6 = addresses(client, addrs)
    name = label(cfg, client, names)
    parts = [name]
    if client in addrs and name != client:
        parts.append(client)
    parts += [ip for ip in (ip4, ip6) if ip and ip != name]
    net = network_of(cfg, ip4, ip6)
    if net:
        parts.append(net)
    return parts
