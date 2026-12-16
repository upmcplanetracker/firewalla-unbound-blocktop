# Architecture

```
Firewalla /log/blocktop/blocks.log
   │  ssh (BatchMode, pinned host key, ControlMaster), hourly / pull-now / follow
   ▼
blocktop daemon ──► /data/logs mirror (byte-exact copy, fsync)  [~/firewalla-logs]
   │  parse → dedup → aggregate per minute
   ▼
SQLite /data/db/blocktop.db (WAL, 0600) ◄── read-only ── Textual TUI (exec / web)
   ▲                                                      │
   └──────────── pull_requests row (pull now / follow) ───┘
```

One image, started by `blocktop supervise`:

- **daemon**: the only writer. It handles the schedule, pull-now requests (checked every 2 s), retries with backoff and jitter, the circuit breaker, retention, weekly `VACUUM`, and a heartbeat file for the healthcheck. The supervisor restarts it if it crashes.
- **web** (optional): `textual-serve`, which starts one TUI process per browser session. It listens on every address in `WEB_BIND` (`*` = IPv4 and IPv6 as separate sockets). The websocket URL is built from the request, not the bind address.
- **TUI**: `podman exec -it blocktop blocktop`. It opens the database read-only, plus a separate short-lived connection used only to add `pull_requests` rows.

## Ingest is exactly-once

Each remote file is tracked by inode: `offset`, a head hash (catches a reused inode), and the mirror path, start position and *committed* length. Each chunk goes through these steps:

1. `dd` reads `[offset, offset+chunk)` over SSH.
2. The bytes are cut at the last `\n`. A partial last line waits for the next pull, except in a rotated file that has been closed.
3. The mirror is truncated to its committed length, the bytes are appended, and the file is fsynced.
4. Lines are parsed. Lines older than retention are dropped, and garbage is counted and sampled to the log.
5. In **one** SQLite transaction: minute-bucket counts are upserted, live events inserted, and the file's offset and mirror length advanced.

A crash at any point replays cleanly. At startup, `reconcile_mirrors` cuts each mirror back to its committed length before the next pull.

## Lifecycle on the Firewalla

After draining the active log, a rotation is due every `REMOTE_ROTATE_HOURS`, or sooner once the file passes `REMOTE_MAX_MB`. A rotation goes:

rename to `blocks.log.<epoch>` → `log_reopen` → drain the rest (same inode, so the offset carries over) → compare sha256 of the remote range with the mirror → delete the remote copy.

Any `blocks.log.<epoch>` files left over from a crash are finished off by the next pull. A failed `log_reopen` undoes the rename. A checksum mismatch keeps the remote file and shows a warning in the Health view.

## Data model

| Table | Purpose |
|---|---|
| `hits(bucket, domain, zone, qtype, client, list, action, source, n)` | Minute buckets; top-N reads from here |
| `live_events(ts, domain, zone, qtype, client, list, source)` | Individual events, kept 24 h, for the Live window |
| `files(inode, …, offset, mirror_size, closed)` | Ingest position per remote file |
| `raw_blocks(bucket, n)` | Every block line per minute, dnsmasq duplicates included (block-% numerator) |
| `qstats(source, ts, queries, cachehits)` | One `unbound-control stats_noreset` sample per pull |
| `domains(domain, first_seen, last_seen)` | First/last block within retention; feeds the New view |
| `lists(file, name, source, entries, zones, mtime, size, indexed, removed, is_list, generated)` | Every `.conf` seen in `LIST_DIR`; `is_list=0` for files without block zones, `removed` once the file is gone |
| `list_zones(zone, file)` | Zone index of all lists, removed ones included until they age out |
| `zone_owner(zone, file)` | The list Unbound uses per zone (first current file by name); rebuilt when an index changes |
| `pulls` / `pull_requests` / `meta` | History, the UI→daemon queue, and status |
| `alerts_sent(key, last_sent_utc)` | Alerts currently active and when each was last sent (dedup, cooldown, resolve) |
| `acl_events(ts, domain, mac, ip)` | dnsmasq ACL log rows (`CLIENTS=on`), kept 3 h, joined to blocks by (domain, ts ± 1) |
| `clients(mac, ip4, ip6, first_seen, last_seen)` | Every device seen in the ACL log, newest addresses |

`list` is `''` (unattributed) in v1. `''` is used instead of NULL so the upsert key stays unique. v2 hooks: `blocktop.attribute.Attributor` (no-op today), and the `source` column for more than one Firewalla.

Schema v2 adds `raw_blocks`, `qstats`, `domains`; v3 adds `domains.zone` and the list tables; v4 adds `acl_events` and `clients`. Upgrades backfill from `hits` once.

## Clients (`CLIENTS=on`)

`blocktop.acl` reads Firewalla's dnsmasq ACL log, read-only, with `stat` + `dd`; the `dd` runs only if the file is still the inode just listed. The position is (inode, offset) in `meta`. After a rotation the rest of the tracked inode is read from `.1`; if it is already past `.1` the missing lines are a gap (counted, shown in Health). Each Unbound pull reads the ACL log right after listing the block log, so the ACL lines for every block it drains are already local. At ingest, a block whose client is loopback gets the one MAC that asked for that domain within ±1 s, `*` for several, `?` for none; blocks older than the first ACL line keep `127.0.0.1`. The result goes into the existing `hits.client` / `live_events.client` columns, in the same transaction as today. After each ACL read, `CLIENT_NAMES_FIREWALLA` refreshes every known MAC's names from Firewalla's Redis (`HMGET host:mac:<MAC> name userLocalDomain localDomain dhcpName dnsmasq.dhcp.leaseName`, plus `GET local:domain:suffix`) into `clients.fw_name` / `lan_name` / `dhcp_name` (schema v5); names are picked at display time, so a rename applies to all history.

## Blocklist attribution

After each pull, `blocktop.lists` lists the files in `LIST_DIR`, copies those whose mtime/size changed, parses `local-zone` block lines and replaces that file's zones in one transaction, then rebuilds `zone_owner`. Attribution happens at query time: window counts per domain → `domains.zone` → `zone_owner` → `lists`, so history needs no rewrite. Details: [BLOCKLISTS.md](BLOCKLISTS.md).

## Block % and query rate

Each pull samples Unbound's counters *before* listing the log, so every block logged up to the sample is drained by the same pull. Counters only go up until Unbound restarts; a lower sample is treated as a restart and counted from zero. dnsmasq forwards every query to Unbound twice, so the ratio is raw block lines ÷ Unbound queries (both doubled; the factor cancels) and real queries are estimated as Unbound's total × counted ÷ raw blocks. A window's interval runs from the last sample before it starts to the newest sample; its column shows the % only when samples cover at least 90% of it.

## Trends, alerts, API

- **Trends:** each count is compared with `[since − span, since)`, the previous period of the same length, via `counts_between` (daily rollup for whole UTC days, minute buckets at the ends). Skipped unless the DB covers that whole period.
- **Alerts:** the daemon evaluates its own `meta` once a minute (`blocktop.alerts`); sending is stdlib `urllib` with a 10 s timeout.
- **API:** `blocktop web` adds `/api/summary` to textual-serve's aiohttp app; each request opens its own read-only connection in a worker thread.
- **Allow list:** each pull reads `ALLOW_FILE` and stores the parsed names in `meta.allow_list`.

## Windows

1h, 24h, 7d and 30d are filtered to those no longer than `DAYS_KEEP_DATA`. If the database holds less history than a window covers, that column's footer says so, e.g. `partial: 9d, since Dec 6`.

## Out of scope for v1

RPZ (plan.md §17), Prometheus metrics, multiple Firewallas, automatic client names from Firewalla.
