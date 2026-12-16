"""Display names for the ``client`` column: device names, networks and the special values.

``client`` is a MAC (from the dnsmasq ACL log, :mod:`blocktop.acl`), ``*`` (several devices in
the same second), ``?`` (no ACL line found), dnsmasq's loopback address (blocks from before
client tracking, or with ``CLIENTS=off``) or the IP of a device that queried Unbound directly.
Names come only from ``CLIENT_NAMES``; callers escape them before Textual markup or HTML.
"""

from __future__ import annotations

import ipaddress

from blocktop.config import Config
from blocktop.store import CLIENT_SEVERAL, CLIENT_UNKNOWN, LOOPBACK_CLIENTS

SEVERAL_LABEL = "several clients"
UNKNOWN_LABEL = "unknown client"
BEFORE_LABEL = "before client tracking"


def network_of(cfg: Config, *ips: str) -> str:
    """``CLIENT_NETWORKS`` label of the first address that falls in a configured network."""
    for ip in ips:
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        for label, net in cfg.client_networks:
            if addr.version == net.version and addr in net:
                return label
    return ""


def label(cfg: Config, client: str) -> str:
    """Short name for a client value (``CLIENT_NAMES`` name, else the MAC/IP)."""
    if client == CLIENT_SEVERAL:
        return SEVERAL_LABEL
    if client == CLIENT_UNKNOWN:
        return UNKNOWN_LABEL
    if client in LOOPBACK_CLIENTS:
        return BEFORE_LABEL if cfg.clients_enabled else client
    return cfg.client_names.get(client, client)


def details(cfg: Config, client: str, addrs: dict[str, tuple[str, str]]) -> list[str]:
    """``[name, mac, ip4, ip6, network]`` parts that are known, for drill-downs and the API."""
    ip4, ip6 = addrs.get(client, ("", ""))
    if client not in addrs:  # a direct Unbound client: the value is its IP
        try:
            addr = ipaddress.ip_address(client)
        except ValueError:
            pass
        else:
            ip4, ip6 = (client, "") if addr.version == 4 else ("", client)
    name = label(cfg, client)
    parts = [name]
    if client in addrs and name != client:
        parts.append(client)
    parts += [ip for ip in (ip4, ip6) if ip and ip != name]
    net = network_of(cfg, ip4, ip6)
    if net:
        parts.append(net)
    return parts
