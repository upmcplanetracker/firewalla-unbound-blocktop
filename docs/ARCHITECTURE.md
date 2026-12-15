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
| `pulls` / `pull_requests` / `meta` | History, the UI→daemon queue, and status |
| `alerts_sent` | Hook for v2 notifications (unused) |

`list` is `''` (unattributed) in v1. `''` is used instead of NULL so the upsert key stays unique. v2 hooks: `blocktop.attribute.Attributor` (no-op today), and the `source` column for more than one Firewalla.

## Windows

1h, 24h, 7d and 30d are filtered to those no longer than `DAYS_KEEP_DATA`. If the database holds less history than a window covers, that column's footer says so, e.g. `partial: 9d, since Dec 6`.

## Out of scope for v1

Per-blocklist attribution (RPZ, or pulling the lists and matching locally), notifications, Prometheus metrics, multiple Firewallas, and the Clients view (Unbound only ever sees dnsmasq as the client).
