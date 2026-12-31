# firewalla-unbound-blocktop

htop-style terminal dashboard of what Unbound on a Firewalla blocks: top 20 blocked domains for the last hour, 24 hours, 7 days and 30 days, a heatmap by hour, plus a live 5-minute view for "why is this app broken right now?". It runs in a hardened container on another Linux host and pulls Unbound's block log over SSH every hour.

![Domains view: top blocked sites for the last hour, 24 hours, 7 days and 30 days](docs/screenshot.svg)

> [!WARNING]
> **AI warning:** this project was built heavily with Claude (Anthropic). Review it before you trust it with your network.

Hobby project, not for profit. No thanks needed.

## Views

`1` Domains · `2` Clients · `3` TLDs · `4` Health · `5` New (first blocked in the last 24 hours) · `6` Lists · `7` Hours · `L` Live. [All keys](docs/CONFIG.md#keys)

**`7` Hours** shows when things get blocked. Enter on an hour shows what was blocked then, and from which devices (`CLIENTS=on`):

![Hours view: a heatmap with a row per day and a column per hour](docs/screenshot-hours.svg)

<details>
<summary>Clients and Lists</summary>

![Clients view: blocks per device](docs/screenshot-clients.svg)

![Lists view: blocks per blocklist](docs/screenshot-lists.svg)

</details>

The pictures show made-up data, with `TOP_N=12`.

## Works with firewalla-huge-blocklists

[firewalla-huge-blocklists](https://github.com/upmcplanetracker/firewalla-huge-blocklists) builds big Unbound blocklists on the Firewalla; blocktop shows what they block and **which list blocked it** (`6 Lists`, drill-down, `/api/summary`). blocktop only reads the list files, needs no setup for them, and works without that repo too. Details: [Blocklists](docs/BLOCKLISTS.md).

Optional: add, edit, enable, reorder and update those lists, preview an update before applying it, set the daily schedule, and allow a domain from its drill-down, all from the TUI (`LIST_MANAGE=on`, off by default). See [Managing lists](docs/BLOCKLISTS.md#managing-lists-from-blocktop-v200).

Optional: which device each block came from (`CLIENTS=on`, read from Firewalla's dnsmasq ACL log). See [Clients](docs/CONFIG.md#clients).

Optional: alerts through ntfy or a webhook when pulls stop working, a list update fails, or a device is blocked far more than usual (`NOTIFY_URL`). See [Alerts](docs/CONFIG.md#alerts).

Optional: several Firewallas in one blocktop (`FW2_HOST`, …); `w` switches between them. See [Several Firewallas](docs/CONFIG.md#several-firewallas).

## Prerequisites

- Firewalla reachable on your LAN with SSH enabled
- An SSH key already authorized on the Firewalla
- Unbound block logging turned on (`log-local-actions: yes` to a dedicated logfile)
- Docker, or rootless Podman with Quadlet, on the host that runs blocktop

## Quick start

```bash
mkdir -p ~/firewalla-logs secrets && cp .env.example .env   # set FW_HOST, TZ
cp ~/.ssh/firewalla_blocktop secrets/fw_ssh_key && chmod 600 secrets/fw_ssh_key
ssh-keygen -F 192.168.1.1 -f ~/.ssh/known_hosts | grep -v '^#' > secrets/known_hosts
docker compose up -d
docker exec -it blocktop blocktop
```

Rootless Podman: use [`blocktop.container`](blocktop.container) (install steps are in its header).

No container: [run it from a Python venv](docs/CONFIG.md#running-without-a-container) (`blocktop daemon` plus `blocktop`).

Optional browser UI (no login, so LAN or proxy only): set `WEB_ENABLED=true` and `WEB_BIND=*:8080`, then publish the port. See [Web UI](docs/CONFIG.md#web-ui-on-your-lan). It also serves a [JSON API](docs/CONFIG.md#json-api) and [Prometheus metrics](docs/CONFIG.md#prometheus-metrics).

## Docs

- [Configuration (all ENV variables)](docs/CONFIG.md)
- [Blocklists and firewalla-huge-blocklists](docs/BLOCKLISTS.md)
- [Firewalla side](docs/FIREWALLA.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security](SECURITY.md)
- [Changelog](CHANGELOG.md): breaking changes

MIT licensed.
