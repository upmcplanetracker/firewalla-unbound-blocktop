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

- **daemon**: the only writer. It handles the schedule, pull-now requests (checked every 2 s), retries with backoff and jitter, the circuit breaker, retention, weekly `VACUUM`, and a heartbeat file for the healthcheck. A watchdog thread keeps the heartbeat fresh during a long pull, list index or `VACUUM`, for at most 3× `PULL_TIMEOUT_SECONDS`, so the healthcheck only fails when the loop is stuck. An unexpected error fails that pull (or loop iteration) and is logged; the loop carries on. The supervisor restarts the daemon if it exits.
- **web** (optional): `textual-serve`, which starts one TUI process per browser session. It listens on every address in `WEB_BIND` (`*` = IPv4 and IPv6 as separate sockets). The websocket URL is built from the request, not the bind address.
- **list manager** (only with `LIST_MANAGE=on`): a worker thread in the daemon with its own database connection, so a multi-minute update never stalls pulls or the heartbeat. The UI queues rows in `manage_jobs` (`refresh`, `check_url`, `edit`, `update`, `schedule`, `allow`; one update at a time); the worker runs them through `listmgr` over SSH, writes `##PROGRESS` events to `manage_events` (the run screen reads them), keeps `lm_status` / `lm_env` / `lm_error` / `lm_dirty` in `meta`, and wipes a job's parameters when it ends (they can hold a URL), leaving only a masked `detail` as the audit trail (30 days). A job still `running` after a restart is marked failed; for an edit, `lm_edit_inflight` (the new file's hash, held only during the swap) lets the worker check the Firewalla's file at start and turn it into done + pending if the swap had happened. `blocktop.envfile` edits `blocklists.env` line by line without touching other lines; `blocktop.runmodel` folds events into the run screen's state.
- **TUI**: `podman exec -it blocktop blocktop`. It opens the database read-only, plus a separate short-lived connection used only to add `pull_requests` and `manage_jobs` rows.

## Several Firewallas

Each has its own daemon process, database, log mirror, pull lock, heartbeat and ssh connection, so one that is off or slow never holds up another, and the schema knows nothing about it. The supervisor starts `blocktop daemon --fw N` for each. `config.load()` returns the first one's `Config` with the rest in `others`: a further one is loaded from the same environment with its `FW2_…` values on top, then gets `fw2/` folders. The TUI keeps a read-only connection per database and swaps `cfg` and `reader` on `w`; the API and the metrics open one per request.

## Ingest is exactly-once

Each remote file is tracked by inode: `offset`, a head hash (catches a reused inode), and the mirror path, start position and *committed* length. Each chunk goes through these steps:

1. `dd` reads `[offset, offset+chunk)` over SSH.
2. The bytes are cut at the last `\n`. A partial last line waits for the next pull, except in a rotated file that has been closed.
3. The mirror is truncated to its committed length, the bytes are appended, and the file is fsynced.
4. Lines are parsed. Lines older than retention, or more than a day ahead of the local clock, are dropped and reported in the pull's warnings; garbage is counted and sampled to the log. With `CLIENTS=on` each block gets its device here, before deduplication.
5. In **one** SQLite transaction: minute-bucket counts are upserted, live events inserted, and the file's offset and mirror length advanced.

A crash at any point replays cleanly. Mirror bytes beyond the committed length are overwritten when the next pull reads them again. They are not cut off at startup: with a restored, older database they can be the only copy left of blocks already deleted on the Firewalla, and `blocktop reimport` adds them. If the commit fails, the in-memory file position and the deduplicator are rolled back with it, so a retry in the same process counts the chunk again.

## Lifecycle on the Firewalla

After draining the active log, a rotation is due every `REMOTE_ROTATE_HOURS`, or sooner once the file passes `REMOTE_MAX_MB`. A rotation goes:

mark the rotation pending (`meta.rotate_pending`) → rename to `blocks.log.<epoch>` → `log_reopen` → clear the mark → drain the rest (same inode, so the offset carries over) → compare sha256 of the remote range with the mirror → delete the remote copy.

Any `blocks.log.<epoch>` files left over from a crash are finished off by the next pull. A failed `log_reopen` undoes the rename. If blocktop dies between the rename and `log_reopen`, Unbound is still writing to the renamed file: the next pull finds the mark with `blocks.log` missing and renames the file back (or, if it is gone, runs `log_reopen`) before reading anything, so that file is never treated as finished and deleted. If neither works, the pull fails and nothing is deleted. If `blocks.log` is missing without that mark (deleted, or renamed by the log guard), the pull runs `log_reopen`; until that works no rotated file is treated as finished. A file that was missing from a listing and comes back (same inode, same start) continues at its old offset. A checksum mismatch keeps the remote file and shows a warning (with the mirror and expected sizes) in the Health view. Only the bytes already read are hashed, and the delete is skipped if the file has grown since; the new bytes are read on the next pull.

## Data model

| Table | Purpose |
|---|---|
| `hits(bucket, domain, zone, qtype, client, list, action, source, n)` | Minute buckets; top-N reads from here |
| `hits_daily(day, domain, n)` | The same per UTC day, so 7d and 30d stay fast |
| `live_events(ts, domain, zone, qtype, client, list, source)` | Individual events, kept 24 h, for the Live window |
| `files(inode, …, offset, mirror_size, closed)` | Ingest position per remote file |
| `raw_blocks(bucket, n)` | Every block line per minute, dnsmasq duplicates included (block-% numerator) |
| `qstats(source, ts, queries, cachehits, up)` | One `unbound-control stats_noreset` sample per pull; `up` is Unbound's `time.up` (v8, NULL before) |
| `domains(domain, first_seen, last_seen, zone)` | First/last block within retention and the zone of the newest; feeds the New view and list attribution |
| `lists(file, name, source, entries, zones, mtime, size, indexed, removed, is_list, generated)` | Every `.conf` seen in `LIST_DIR`; `is_list=0` for files without block zones, `removed` once the file is gone |
| `list_zones(zone, file)` | Zone index of all lists, removed ones included until they age out |
| `zone_owner(zone, file)` | The list Unbound uses per zone (last current file by name); rebuilt when an index changes (`meta.zone_owner_stale` is set with the change, so a restart in between does not skip it) |
| `pulls` / `pull_requests` / `meta` | History, the UI→daemon queue, and status |
| `alerts_sent(key, last_sent_utc)` | Alerts currently active and when each was last sent (dedup, cooldown, resolve) |
| `acl_events(ts, domain, mac, ip)` | dnsmasq ACL log rows (`CLIENTS=on`), joined to blocks by (domain, ts ± 1); kept 3 h past the start of the last successful pull, 2 days at most |
| `clients(mac, ip4, ip6, first_seen, last_seen, fw_name, lan_name, dhcp_name)` | Every device seen in the ACL log, newest addresses, names from Firewalla |
| `manage_jobs` / `manage_events` | List manager: queued jobs and their audit trail, and the progress of a run |

`list` is always `''`: list attribution is done at query time (below), not stored. `''` is used instead of NULL so the upsert key stays unique. Unused hooks: `blocktop.attribute.Attributor` (no-op), and the `source` column (several Firewallas have a database each instead).

Schema v2 adds `raw_blocks`, `qstats`, `domains`; v3 adds `domains.zone` and the list tables; v4 adds `acl_events` and `clients`; v5 adds the Firewalla name columns to `clients`; v6 removes the `ff:ff:ff:ff:ff:ff` placeholder from `clients`; v7 adds `manage_jobs` and `manage_events`; v8 adds `qstats.up`; v9 rebuilds `zone_owner` (the last file that defines a zone owns it). Upgrades backfill from `hits` once.

## Clients (`CLIENTS=on`)

`blocktop.acl` reads Firewalla's dnsmasq ACL log, read-only, with `stat` + `dd`; the `dd` runs only if the file is still the inode just listed. The position is (inode, offset) in `meta`. After a rotation the rest of the tracked inode is read from `.1`; if it is already past `.1` the missing lines are a gap (counted, shown in Health). Each Unbound pull reads the ACL log right after listing the block log, so the ACL lines for every block it drains are already local. Lines logged without a MAC (`ff:ff:ff:ff:ff:ff`) get one before they are stored: `fw` for the Firewalla's own addresses, else the device Firewalla's Redis has for the address (`host:ip4|ip6:<ip>`), else the address itself; only real MACs go into `clients` (schema v6 drops the placeholder stored before). If Firewalla rotates the file between two reads, the position already committed is kept and the next poll resumes it from `.1`. Firewalla rotates it with `copytruncate` (copied to `.1`, emptied in place, same inode): blocktop keeps a hash of the file's first 256 bytes, so when the inode is the same but the start changed it finishes the old content from `.1` at its saved offset, then reads the current file from 0. At ingest, a block whose client is loopback gets the MAC that asked for that domain in the same second (±1 s if none did), `*` for several, `?` for none (before deduplication); blocks older than the first ACL line keep `127.0.0.1`. The result goes into the existing `hits.client` / `live_events.client` columns, in the same transaction as today. After each ACL read, `CLIENT_NAMES_FIREWALLA` refreshes every known MAC's names from Firewalla's Redis (`HMGET host:mac:<MAC> name userLocalDomain localDomain dhcpName dnsmasq.dhcp.leaseName bname bonjourName`, plus `GET local:domain:suffix`) into `clients.fw_name` / `lan_name` / `dhcp_name` (schema v5; the Bonjour name, used only when nothing else is known, is stored in `dhcp_name` when there is no DHCP name); names are picked at display time, so a rename applies to all history.

## Blocklist attribution

After each pull, `blocktop.lists` lists the files in `LIST_DIR`, copies those whose mtime/size changed, streams their `local-zone` block lines into SQLite in batches (memory stays flat however big the list) and replaces that file's zones in one transaction, then rebuilds `zone_owner`. A failed copy (disk full …) shows in Health and does not fail the pull. Attribution happens at query time: window counts per domain → `domains.zone` → `zone_owner` → `lists`, so history needs no rewrite. Details: [BLOCKLISTS.md](BLOCKLISTS.md).

## Block % and query rate

Each pull samples Unbound's counters *before* listing the log, so every block logged up to the sample is drained by the same pull. Counters only go up until Unbound restarts. A restart is known from `time.up`: Unbound's start time (sample time − uptime) moved forward by more than 60 s; the interval then counts the later sample's value (queries since the restart). Samples without an uptime (before v8) fall back to "a counter went down". Queries between the previous sample and the restart are lost with the old process. dnsmasq forwards every query to Unbound twice, so the ratio is raw block lines ÷ Unbound queries (both doubled; the factor cancels) and real queries are estimated as Unbound's total × counted ÷ raw blocks. A window's interval runs from the last sample before it starts to the newest sample; its column shows the % only when samples cover at least 90% of it.

## Trends, alerts, API

- **Trends:** each count is compared with `[since − span, since)`, the previous period of the same length, via `counts_between` (daily rollup for whole UTC days, minute buckets at the ends). Skipped unless the DB covers that whole period.
- **Alerts:** the daemon evaluates its own `meta` once a minute (`blocktop.alerts`); sending is stdlib `urllib` with a 10 s timeout. Alerts per device (`alerts.DeviceWatch`) read `hits`, once per pull; they are events, so their `alerts_sent` rows stay until the cooldown is over instead of being resolved.
- **Hours view:** `hits` summed per quarter of an hour (some time zones are not whole hours off UTC) and arranged in local days by `blocktop.heatmap`; read again only after a pull or in a new hour.
- **API:** `blocktop web` adds `/api/summary` to textual-serve's aiohttp app; each request opens its own read-only connection in a worker thread. `/metrics` (Prometheus, `blocktop/metrics.py`) is registered the same way and cached for 15 s.
- **Allow list:** each pull reads `ALLOW_FILE` and stores the parsed names in `meta.allow_list`.

## Windows

1h, 24h, 7d and 30d are filtered to those no longer than `DAYS_KEEP_DATA`. If the database holds less history than a window covers, that column's footer says so, e.g. `partial: 9d, since Dec 6`.

## Considered and dropped

- One view that adds up several Firewallas: the counts would add up, but block %, list credit, trends and drill-down differ per box.
- Native RPZ: no real advantage over the converted `local-zone` files.
