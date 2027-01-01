# plan.md — firewalla-unbound-blocktop (working name)

htop-style text dashboard for what Firewalla's Unbound blocks. Top-20 lists for last hour / 24h / 7d / 30d (never longer than retention). Hourly SSH pull, SQLite aggregate, Textual TUI, live 5-minute window. Container (1000:1000, hardened), MIT, all config via ENV.

## Prerequisites (README lists these only — no how-to)
- Firewalla reachable on LAN with SSH enabled.
- SSH key already authorized on the Firewalla; private key + pinned `known_hosts` mounted into the container.
- Unbound block logging already enabled, writing to a dedicated logfile (§2).
- `unbound-control` usable on the Firewalla (needed for `log_reopen`, §4).
- Docker or rootless Podman host; writable host dir for `~/firewalla-logs`.

## Scope
- **v1:** pull, parse, aggregate, TUI (1h/24h/7d/30d), pull-now + live 5-min window, retention, hardening, docs.
- **Future (§13):** per-blocklist attribution (RPZ, or pull lists + match locally on the server), notifications, Prometheus, extras (§7).

## 0. Verify on the Firewalla first (blocks design — do before coding)
Run on box, paste output into repo `docs/samples/`:
1. Where Unbound logs: `grep -rE 'logfile|use-syslog|log-' ~/.firewalla/run/unbound ~/.firewalla/config/unbound_local` and `journalctl -u unbound* | tail`.
2. Current blocklist mechanism: `local-zone: "x" always_nxdomain|always_null|refuse` lines vs RPZ. Which files, how many domains, one file or per-list.
3. Sample ~50 blocked-line log entries after enabling logging (§2). Confirm exact line format, whether client IP is present, timestamp format.
4. `sshd` has `sftp-server`? `which rsync`? (Plan assumes neither; **nothing is ever installed on Firewalla** — no apt/dpkg.)
5. Free space + logrotate behavior for the log path.

## 1. Architecture
```
Firewalla ──ssh (read-only key, hourly)──► /data/logs mirror (~/firewalla-logs)
                                              │ incremental, offset-tracked
                                              ▼
                              parser/aggregator ──► SQLite (WAL, /data/db)
                                              ▲                │
                         pull-now request ────┘                ▼
                                                    Textual TUI (tty + optional web)
```
Single image, two processes under a tiny supervisor (s6-less: Python entrypoint spawns both, restarts daemon on crash):
- `blocktop-daemon`: scheduler, puller, parser, retention, healthcheck file.
- `blocktop-ui`: Textual app. Read-only SQLite connection. "Pull now" = insert row in `pull_requests`; daemon polls every 2s. (Needed because `textual serve` spawns one UI process per browser session.)

Stack: Python 3.13, `textual`, `textual-serve` (optional web), `paramiko` or system `openssh-client` (prefer `ssh` exec: `stat` + `tail -c +N`, no remote deps), stdlib `sqlite3`, `zoneinfo`. No heavy deps.

## 2. Unbound-side logging (documented in docs/FIREWALLA.md; user applies once; tool never edits Unbound config)
§0 result (2026-12-15): no `logfile`, no `log-local-actions`, blocks = `always_null`, per-list files, box TZ America/New_York, rsync + sftp-server present.
New dedicated add-on `~/.firewalla/config/unbound_local/blocktop-logging.conf` (keeps DoT conf untouched):
```
server:
    use-syslog: no               # default yes → logfile would be ignored
    logfile: "/log/blocktop/blocks.log"   # /log = eMMC partition, 717M free; dir pi:pi 0750
    log-time-ascii: no           # epoch seconds: UTC, no year/DST ambiguity
    log-local-actions: yes       # local-zone hits only — NOT every query
```
- `verbosity: 1` already set in `unbound_local.conf`; not duplicated. Parser skips non-local-action lines.
- §0b result: Unbound runs as `pi`, no chroot, cwd `/home/pi/.firewalla/run/unbound`; remote-control on 127.0.0.1:9053, no certs; bundled `unbound-control` needs `LD_LIBRARY_PATH=$U` (libhiredis). → **no sudo anywhere at runtime.**
- One-time `sudo install -d -o pi -g pi -m 0750 /log/blocktop` (user), then one `systemctl restart unbound` to load conf. Rollback: delete conf, restart.
- Firewalla may restart Unbound itself (pid file 04:17) — append mode, harmless. If Firewalla's own /log cleanup removes our file, inode change → handled as rotation.
- Do **not** use `log-queries: yes`: logs every query, huge volume on Firewalla storage, privacy-heavy, and can't tell blocked from allowed anyway.
- Without `log-queries`, no total-query count → no "% blocked". Document as known limitation; optional `LOG_QUERIES_MODE` later.
- Client IP may be absent in `log-local-actions` lines (verify §0.3). If absent: "top clients" view disabled/greyed unless RPZ mode (below) supplies it.

## 3. Per-blocklist attribution — **FUTURE (v2), not in v1** (see §13)
v1 stores `list` = NULL and hides list tags/view. Notes kept for the later build:
Unbound's local-zone log does not name the list. Three modes, `ATTRIBUTION_MODE`:
1. `rpz` **(best, true attribution)** — Unbound ≥1.14 (Firewalla now on 1.26.1) supports RPZ with per-zone logging:
   ```
   rpz:
       name: "hagezi-pro"
       zonefile: ".../hagezi-pro.rpz"     # hagezi publishes RPZ format
       rpz-action-override: nxdomain
       rpz-log: yes
       rpz-log-name: "hagezi-pro"
   ```
   Log line names the zone (and client). Needs `respip` in `module-config` — **verify against Firewalla's templated conf**, and check RAM cost of RPZ vs local-zone for huge lists (Gold Plus has 16 GB). Parser extracts zone name directly.
2. `index` — no Unbound change. Daemon also pulls the blocklist files (`BLOCKLIST_GLOB`, mtime-checked), builds domain→[lists] map (list name = filename stem), and attributes each blocked domain by walking up labels (`a.b.ads.com` → `ads.com`) since local-zone matches subdomains. Domain in several lists → credit all, flag `multi`. Requires lists kept as separate files; if he merges into one file, split per list (his `firewalla-huge-blocklists` `blocklists.env` already has the names — reuse). Rebuild index only when remote mtime changes.
3. `none` — skip.
Store `list` column per hit; TUI view "Top blocklists" + per-domain list names.

## 4. Pull layer (robustness is the core requirement)
- Env-driven ssh: host, port, user, key path, pinned `known_hosts`, `StrictHostKeyChecking=yes`, `BatchMode=yes`, `ConnectTimeout`, `ServerAliveInterval`, hard wall-clock timeout per pull.
- Incremental: per remote file store `(inode, size, offset, sha256 of first 256 B)`. Pull only `tail -c +offset+1`. Detect rotation (inode/head-hash change or size < offset) → finish old rotated file (`*.1`, `*.gz` via `RESCAN_ROTATED`) then restart at 0. Live pulls (hourly / pull-now / follow) never write remote.
- **Remote lifecycle (tool owns it; revised 2026-12-15):** every `REMOTE_ROTATE_HOURS` (default 24) or when remote size > `REMOTE_MAX_MB`:
  1. pull active file to EOF; 2. `mv blocks.log blocks.log.<utc_epoch>` (same dir, Unbound keeps writing to old inode); 3. `LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf log_reopen` (as pi, no sudo) → fresh `blocks.log`; 4. pull rotated remainder, compare full sha256 remote vs mirror; 5. match → `rm` rotated; mismatch → keep, retry next cycle.
  - Startup sweeps leftover `blocks.log.<digits>` (crash mid-rotation) through steps 4–5.
  - Never SIGHUP/restart Unbound (full reload: cache flush + ~1M zone reparse). No `log_reopen` → rotation disabled, UI warns, live pulls continue.
  - Deletes restricted to regex `^blocks\.log\.[0-9]{10}$` inside `FW_LOG_DIR`; remote commands built from validated config only, no shell interpolation of remote data. Only coreutils + `unbound-control` used; nothing installed.
- Mirror to `/data/logs` (host `~/firewalla-logs`): append to temp → `fsync` → atomic rename/append; keep raw files for `DAYS_KEEP_DATA`.
- Ingest is **exactly-once**: parse + upsert counts + advance offset in ONE SQLite transaction. Crash anywhere → replay safe.
- Only consume complete lines (cut at last `\n`); partial tail waits for next pull.
- Bad lines: skipped, counted (`parse_errors`), first N samples logged. Never crash on garbage.
- Retry: exp. backoff + jitter, max attempts per cycle, then wait for next schedule. Circuit breaker after N consecutive failures (longer sleep, UI banner red). File lock prevents overlapping pulls.
- Disk guard: refuse to write if free space < `MIN_FREE_MB`; DB retention prune + `VACUUM` weekly.
- Clock: all storage UTC; display via `TZ`. Handle DST (zoneinfo), log timestamps parsed with `LOG_TZ` (Firewalla local vs UTC — verify §0.3) with explicit fallback.
- Healthcheck: daemon touches `/data/health` on each loop; Docker `HEALTHCHECK` fails if stale > 2× interval.
- State shown in UI: `last attempt`, `last success`, `next pull`, `status`, `lines ingested`, `parse errors`, `consecutive failures`, plus **stale warning** if last success > 2× interval.

## 5. Data model (SQLite WAL, `/data/db/blocktop.db`, chmod 600)
```
hits(bucket_utc INTEGER,   -- minute epoch
     domain TEXT, client TEXT, qtype TEXT, list TEXT, action TEXT,
     n INTEGER, PRIMARY KEY(bucket_utc,domain,client,qtype,list,action))
files(path, inode, size, offset, head_sha, updated_utc)
pulls(id, started_utc, finished_utc, ok, err, bytes, lines, parse_errors)
pull_requests(id, requested_utc, claimed_utc)
live_events(ts_utc INTEGER, client TEXT, domain TEXT, qtype TEXT, list TEXT)  -- raw per-event, pruned to min(24h, retention); feeds live window
meta(k,v)
```
Top-N = `SUM(n) GROUP BY domain WHERE bucket_utc >= now-window ORDER BY 2 DESC LIMIT 20`. Windows rolling: 1h / 24h / 7d / 30d (`WEEK_MODE=rolling|calendar` applies to 7d). Minute buckets keep DB tiny and queries fast.

**Retention — `DAYS_KEEP_DATA=30`** (default 30, min 1, max 365). Daily prune of `hits`, `live_events`, `pulls` and raw mirror files in `~/firewalla-logs` older than it; weekly `VACUUM`. Ingest also drops log lines older than the cutoff.
- **Window clamping:** shown windows = {1h, 24h, 7d, 30d} filtered to `window <= DAYS_KEEP_DATA`. `DAYS_KEEP_DATA=20` → 30d column not rendered (columns re-flow); `=3` → only 1h/24h. UI never shows a window longer than retention.
- **Coverage honesty:** if actual data is younger than a window (fresh install, short Firewalla history), column footer shows span, e.g. `30d (partial: 9d, since Dec 6)`.
- **Backfill:** first run (`BACKFILL_ON_FIRST_RUN=true`) ingests everything Firewalla still has (current + rotated `*.1`/`*.gz`) within the retention cutoff. Bounded by Firewalla's own log retention (documented); the local mirror is what lets us hold 30d afterwards.
- Lowering retention applies at next prune; raising it never fabricates older data.

## 6. TUI (all text, htop feel)
Header: title · local time+TZ · **last pull: 2026-12-15 11:02 EST (23m ago) ✔** · next pull · status.
Body: up to 4 columns (Last hour | Last 24h | Last 7d | Last 30d — clamped by `DAYS_KEEP_DATA`, §5), each Top 20: rank, domain, count, bar. Domain truncation w/ full-name on select. Stack columns on narrow terminals.
Views (Tab / number keys): `1 Domains` · `2 Clients` · `3 TLDs` · `4 Pull history/health` · `5 Blocklists` (v2).
Keys: `r` **pull now** → pulls, then opens the Live window (below) ·`L` open Live window without pulling · `/` filter domain substring · `Enter` drill-down (hourly sparkline, clients, lists for that domain) · `c` toggle client names (via `CLIENT_NAMES_FILE`) · `p` pause refresh · `e` export CSV/JSON of current view · `?` help · `q` quit.
Auto-refresh UI every `UI_REFRESH_SECONDS` (reads DB only). Terminal-size adaptive (stack columns if < 120 cols).
**Live window (last 5 min)** — separate pane/screen, for diagnosing "why is X broken right now":
- Reverse-chronological table of individual blocks in last `LIVE_WINDOW_MINUTES=5`: local time `HH:MM:SS`, client (mapped name if `CLIENT_NAMES_FILE`), domain, qtype, consecutive duplicates collapsed to `×N`.
- Filter box (client/domain substring) to watch one device. `Esc` returns to dashboard.
- `f` follow mode: auto-pull every `LIVE_POLL_SECONDS=10` (floor 5) while pane is open; auto-stops after `LIVE_FOLLOW_MAX_MINUTES=15` or on close, so it can't hammer the Firewalla. Pull-now and follow share the same lock/backoff as the scheduled pull.
- Header: `pulled Ns ago`. Distinguishes "no blocks in last 5 min" from "log stale / pull failed" (newest log line age shown).
- Source: `live_events`. Latency bounded by how fast Unbound flushes its log (document).
Access: `podman exec -it blocktop blocktop` (TTY) and optional `textual serve` on `WEB_BIND=127.0.0.1:8080` (`WEB_ENABLED=false` default).

## 7. Extra ideas (ranked; all post-v1 — see §13)
1. **"Why blocked?" lookup** — type a domain → which lists contain it (works in `index` mode even for domains with zero hits). Great for false-positive triage.
2. First-seen-blocked highlighting (new domains in 24h vs prior 6 days).
3. Noisy-device detection (client with outsized share).
4. Trend arrow vs previous equal window (▲▼).
5. Prometheus `/metrics` (opt-in) → Grafana/homepage widget.
6. ntfy/webhook alert on block spike or pull stale > N hours.
7. Allowlist hint: copy-ready `local-zone: "x" transparent` line for a selected domain (display only, never applied).
8. Multi-source: `SOURCES=` list to support several Firewalla boxes later (design `source` column now; cheap).

## 8. ENV (all config; `.env.example` + docs/CONFIG.md table)
`TZ` · `FW_HOST` `FW_PORT` `FW_USER` `FW_SSH_KEY` `FW_KNOWN_HOSTS` · `FW_LOG_DIR=/log/blocktop` `FW_LOG_NAME=blocks.log` `FW_UNBOUND_DIR=/home/pi/.firewalla/run/unbound` `REMOTE_ROTATE_HOURS=24` `REMOTE_MAX_MB` `REMOTE_DELETE=true` · `PULL_INTERVAL_MINUTES=60` `PULL_TIMEOUT_SECONDS` `PULL_MAX_RETRIES` `PULL_BACKOFF_BASE` `PULL_STARTUP_DELAY` · `LOG_DIR=/data/logs` `DB_PATH` · `LOG_TZ` `LOG_FORMAT=auto|local-actions|rpz` · `DAYS_KEEP_DATA=30` `MIN_FREE_MB` `BACKFILL_ON_FIRST_RUN=true` · `LIVE_WINDOW_MINUTES=5` `LIVE_POLL_SECONDS=10` `LIVE_FOLLOW_MAX_MINUTES=15` · `TOP_N=20` `WEEK_MODE` `UI_REFRESH_SECONDS` `CLIENT_NAMES_FILE` · `WEB_ENABLED` `WEB_BIND` `WEB_BASIC_AUTH_USER/PASS` · `LOG_LEVEL`. Validate all at startup; fail fast with clear message; never print secrets.

## 9. Container / deploy
- Multi-stage slim image runs as **1000:1000** (`USER 1000:1000`; compose `user: "1000:1000"`; Quadlet `User=1000` `Group=1000` + `UserNS=keep-id:uid=1000,gid=1000` so bind mounts owned by host UID 1000 stay writable under rootless Podman; `/data` pre-chowned 1000:1000 in image; no shell-time chown/entrypoint root step), `read_only: true` rootfs + tmpfs `/tmp`, `cap_drop: [ALL]`, `no-new-privileges`, pinned deps + digest-pinned base, `HEALTHCHECK`.
- Mounts: `~/firewalla-logs:/data/logs`, `blocktop-db:/data/db`, key + known_hosts `:ro`.
- Ship `compose.yaml` **and** a rootless Podman Quadlet `blocktop.container` example (he runs Podman/Quadlet on the server).
- CI: GH Actions → GHCR, multi-arch amd64+arm64 (pure Python, no untested workarounds), tests + ruff + mypy + Trivy; Dependabot; CodeQL; immutable releases on.

## 10. Repo layout
```
blocktop/ {config.py, pull.py, parse.py, store.py, attribute.py, daemon.py, ui/}
tests/ {fixtures/ (real sample logs), test_parse, test_rotation, test_pull_failures, test_store_idempotent}
docs/ {CONFIG.md, FIREWALLA.md, ARCHITECTURE.md}
README.md  SECURITY.md  LICENSE(MIT)  Dockerfile  compose.yaml  blocktop.container  .env.example
```
- README (short, per his style): title, one-paragraph summary, screenshot, **AI warning (built heavily with Claude)**, quick start (5 lines), hobby/not-for-profit note, "no thanks needed", links to docs. Everything else in docs/.
- SECURITY.md: threat model (DNS logs = browsing history; client IPs), dedicated key with `from="<server IP>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding` (no forced command: would need a script on the box), pinned host key, remote writes limited to rename/delete of rotated block logs + `unbound-control log_reopen`, container hardening, UI bind 127.0.0.1 by default + basic auth if exposed, DB 0600, secrets via files not env where possible (`*_FILE` variants), vuln reporting via GitHub private advisories.

## 11. Test plan (concrete verification)
- Unit: parser vs real fixtures (both formats, missing client, garbage lines, DST boundary).
- Rotation: truncate/rotate/gz mid-ingest → no double count, no loss.
- Failure injection: ssh timeout, auth fail, host-key mismatch, disk full, kill -9 mid-transaction → state consistent; UI banner correct.
- Idempotence: ingest same file twice → counts unchanged.
- Retention: `DAYS_KEEP_DATA=20` → no 30d column; `=3` → 1h/24h only; lowering prunes DB + raw files; partial-coverage footer correct on fresh DB; backfill respects cutoff.
- Live window: events outside 5 min excluded; `×N` collapse; follow mode auto-stops; pull-now during running pull doesn't double-run.
- Runs as 1000:1000 with read-only rootfs + cap_drop ALL (compose and rootless Podman keep-id) and can write `/data`.
- Perf: 10M-line fixture ingests < N min; top-20 query < 100 ms.
- E2E: compose up against a local sshd container serving fixture logs.

## 12. Build order (tasks)
- [ ] §0 sample capture → commit fixtures
- [ ] config.py + env validation
- [ ] parse.py + tests
- [ ] store.py (schema, idempotent ingest)
- [ ] pull.py (ssh incremental, rotation, retries, breaker)
- [ ] retention/prune + window clamping + coverage logic
- [ ] daemon.py (schedule, pull-now, health)
- [ ] TUI (4-column → views → drill-down → pull-now → live 5-min window + follow)
- [ ] Dockerfile/compose/Quadlet/CI
- [ ] README, SECURITY.md, CONFIG.md, FIREWALLA.md, MIT LICENSE
- [ ] Branch → PR; never push to main

## 13. Future (post-v1) — leave hooks in v1
1. **Per-blocklist attribution** (§3). v1: `list` column NULL, parser calls a pluggable `Attributor` (no-op in v1). Two options:
   - (a) **RPZ** zones with `rpz-log-name` — needs Firewalla conf change (`respip` module, RAM check).
   - (b) **Index/match locally on the server**: container pulls blocklist files over the same SSH link (`FW_BLOCKLIST_GLOB`, mtime-checked), builds domain→lists map, label-walk match, multi-list credit. No Firewalla change; needs per-list files.
   - Unlocks: list tag in Top-20, Blocklists view (`5`), "why blocked?" lookup, per-list counts. Env: `ATTRIBUTION_MODE=none|index|rpz`.
2. **Notifications**: ntfy, generic webhook, SMTP email. Triggers: pull stale > N h, N consecutive pull failures, block spike vs 7d baseline, first-seen-blocked domain, noisy client. Dedup + cooldown + TZ-aware quiet hours. `NOTIFY_*` env; v1 schema gets an empty `alerts_sent(key, last_sent_utc)` table.
3. Prometheus `/metrics` (opt-in).
4. Multi-source (several Firewallas): add `source` column now.
5. Remaining §7 ideas.

## 14. v1 build decisions (2026-12-15, from real samples)
- Format verified: `[epoch] unbound[pid:tid] info: <zone>. <action> <client>@<port> <qname>. <qtype> IN`. Epoch → `LOG_TZ` not needed.
- Client is always `127.0.0.1` (dnsmasq forwards) → Clients view disabled; client still stored.
- dnsmasq double-forwards every query → `DEDUP_SECONDS=1` (same name+type within 1 s counted once).
- Matched `zone` stored per hit; drill-down shows it; v2 index attribution becomes an exact zone→list lookup (no label walk).
- `list` stored as `''` (not NULL) so the hits upsert key stays unique.
- Own rotation replaces logrotate/`*.gz` handling; truncation + inode reuse still detected.
- Remote reads use single-process `dd` (no SIGPIPE ambiguity); hash pipes use `pipefail`.
- Web UI: no built-in basic auth (textual-serve has none) → loopback bind + reverse proxy; `WEB_BASIC_AUTH_*` dropped.
- Health = daemon heartbeat (not pull freshness), so a Firewalla outage doesn't restart-loop the container; staleness shown in UI.

## 15. v1.1: query stats, newly blocked, allow helper (2026-12-15)
Branch `feat/qstats-newly-allow`. Verified on the box: `unbound-control stats_noreset` returns `total.num.queries` / `total.num.cachehits`; `extended-statistics` is off (no rcode counters, not needed). PSL grouping (§7 idea) checked against real data: 0 misgrouped domains → dropped. Parse fixtures for other Unbound versions → dropped.

### 15.1 Block ratio + query rate (`QSTATS_ENABLED=true`)
- Each pull runs `LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf stats_noreset` **before** `find`, so every block logged before the sample is drained by the same pull. Read-only; same ControlMaster session.
- New `qstats(source, ts, queries, cachehits)` table, one row per pull.
- Counters are monotonic until Unbound restarts: a sample lower than the previous one is a reset, so that step's delta is the new value (never negative).
- dnsmasq double-forwards → Unbound's query total is ~2× real. Ratio = **raw** block lines (before dedup) ÷ Unbound queries, so the doubling cancels whatever its exact factor. New `raw_blocks(bucket, n)` minute table counts every block line incl. duplicates. Estimated real queries = Unbound queries × counted ÷ raw.
- Interval per window = last sample before `since` → newest sample. Column title shows `· N.N% of queries` only when samples cover ≥ 90% of the window; Health shows ratio, cache-hit %, query rate since the first sample, and the last stats error.
- A stats failure never fails the pull: connectivity errors (`hostkey`, `auth`, `network`, `timeout`) propagate as before; anything else is stored in `meta.qstats_status` and shown in Health.

### 15.2 Newly blocked view (`5`, `NEW_WINDOW_HOURS=24`)
- New `domains(domain, first_seen, last_seen)` table maintained in the ingest transaction (exactly-once like everything else). Schema v2 migration backfills it from `hits` once.
- View lists domains whose first block within retention is inside the last `NEW_WINDOW_HOURS`, ranked by blocks in that window, with first-seen time. Footer states the baseline (history length); warns when history < 2× the window, since everything looks new on a fresh DB.
- Enter → drill-down; `e` exports it; `/` filter applies.
- Retention prunes `domains` by `last_seen`, so a domain that comes back after falling out of retention counts as new again.

### 15.3 Allow helper (drill-down, `a`)
- Drill-down shows two copy-ready commands for the domain; `a` copies them (OSC 52). **Display only: blocktop never runs them** (Firewalla stays read-mostly).
  1. Now, no restart: `unbound-control local_zone <domain>. transparent` (updates an existing zone's type too; lost when Unbound restarts).
  2. Persistent: idempotent append of `local-zone: "<domain>." transparent` to `ALLOW_FILE` (default `.../unbound_local/00-blocktop-allow.conf`, creates it with `server:`). The more specific zone wins over the blocking parent; for an exact duplicate Unbound keeps the first definition, so the file must sort before the blocklist files (`00-`).
- Commands are built only for names matching `^[a-z0-9_.-]+$`; anything else shows "no safe command" (names come from the log, i.e. untrusted).
- Follow-up note for docs: if lists are rebuilt by `firewalla-huge-blocklists`, allows in `ALLOW_FILE` survive (separate file).

### 15.4 Verification
- Tests: stats parse, reset handling, ratio math (incl. duplicate cancellation), stats failure doesn't fail a pull, connectivity error still does, v1→v2 migration, `domains` maintenance + prune, newly-blocked query, unsafe-name guard, UI smoke for view 5 and drill `a`.
- Live: `podman exec firewalla-blocktop blocktop` → Health shows `Queries`/`Blocked` lines after the first pull; `5` lists new domains; drill `a` → paste runtime command on the Firewalla, `dig @127.0.0.1 -p 8953 <domain>` resolves.

## 16. v1.2: JSON API, trends, last seen, alerts, allow list (2026-12-15)
Branch `feat/api-trends-alerts`.

### 16.1 JSON API (`API_ENABLED=true`, needs `WEB_ENABLED=true`)
- `GET /api/summary` on the web port (route added to textual-serve's aiohttp app). Read-only DB, queries run in a worker thread. No auth, same as the web UI.
- Body: status (last success, next pull, stale), per window `{key, title, since, blocked, block_pct, top[]}`, flat keys for gethomepage `customapi` (`blocked_1h`, `blocked_24h`, `block_pct_24h`, `new_domains`, `status`), query stats. `?top=N` (0..TOP_N, default 5).

### 16.2 Trend arrows
- Each count is compared with the previous period of the same length (`[since - len, since)`), aggregated the same way (site / domain / TLD). `▲` ≥ +25%, `▼` ≤ −20%, `★` nothing before. Only when the DB holds that whole previous period; otherwise no arrows (no false "new").
- New `store.counts_between(start, end, view)`: minute buckets at the ragged ends, daily rollup for whole UTC days in between.

### 16.3 Last seen
- New view gets a "Last blocked" column (`domains.last_seen`). Drill-down already shows last seen.

### 16.4 Alerts (`NOTIFY_URL`, `NOTIFY_KIND=ntfy|webhook`, `NOTIFY_TOKEN`, `NOTIFY_STALE_HOURS=3`, `NOTIFY_COOLDOWN_HOURS=6`)
- Daemon checks once a minute. Conditions: `stale` (no successful pull for `NOTIFY_STALE_HOURS`, also counted from daemon start when it never succeeded), `breaker` (circuit breaker open), `rotation` (checksum mismatch / `log_reopen` failed), `disk` (`disk-low`).
- `alerts_sent(key, last_sent_utc)` dedups: re-sent at most every `NOTIFY_COOLDOWN_HOURS` while active; one "resolved" message when it clears.
- ntfy: POST text with `Title`/`Priority`/`Tags`; webhook: POST JSON `{key, title, message, state, ts}`. Bearer `NOTIFY_TOKEN` if set (masked in the startup summary, `_FILE` supported). Stdlib `urllib`, 10 s timeout; send failures are logged and retried next minute, never break the loop.

### 16.5 Allow list in Health (`ALLOW_LIST_ENABLED=true`)
- Each pull reads `ALLOW_FILE` (`test -f … && head -c 65536 …`), read-only, failures isolated like query stats. Parsed `local-zone: "<name>" transparent|always_transparent|typetransparent` lines are stored in `meta` and listed in Health with undo hints; the drill-down says when a domain is already allowed.

### 16.6 Verification
- Tests: `/api/summary` via aiohttp test client; `counts_between` vs brute force across midnight; arrow thresholds and coverage guard; alert lifecycle (fire, cooldown, resolve) with a fake sender plus one real local HTTP round-trip for ntfy and webhook; allow-file parse and read; New view last-seen column.

## 17. RPZ (next): local-zone, RPZ and mixed blocklists
Goal: one build handles **local-zone only** (today), **RPZ only**, and **mixed** (some lists as local-zone files, some as RPZ zones), with no mode switch needed.

- **Parser:** accept both line kinds always. Local-zone: current regex. RPZ: `info: rpz: applied [<rpz-log-name>] <client>@<port> <action> <qname>. <qtype> IN` (**format to confirm from a real sample**; older Unbound omits client/action, so the regex treats them as optional). `RPZ_ACTIONS` (default `nxdomain,nodata,drop,local-data`) decides which RPZ actions count as blocks; `passthru` / `cname` never do.
- **Attribution:** RPZ lines carry the list name (`rpz-log-name`) → stored in the existing `list` column (true attribution). Local-zone lines stay `''` unless the planned index attributor (zone → list file) is on. Mixed state therefore shows a real list name for RPZ hits and `local-zone` for the rest.
- **Dedup / counting:** unchanged key (domain, qtype, client), so a query logged twice by dnsmasq's double-forward still counts once whichever path blocked it. Need to confirm Unbound logs only one action per query when a name is in both a local-zone list and an RPZ zone (expected: local-zone answers first).
- **UI:** list tag in the drill-down, a `6 Lists` view (top lists per window, share of blocks), `list` in exports and `/api/summary`.
- **Allow helper:** RPZ hits get an RPZ-native allow (`<name> CNAME rpz-passthru.` in a local allow RPZ zone listed first) alongside the local-zone form; local-zone hits keep today's commands.
- **Firewalla side (docs only, user applies):** `rpz:` clauses in an add-on conf under `unbound_local/` with `rpz-log: yes` and `rpz-log-name`; `module-config` must include `respip` (check Firewalla's template); compare RAM for large lists as RPZ vs local-zone on the Gold Plus.
- **Before coding:** enable one small RPZ zone and capture ~20 real `rpz: applied` lines into `docs/samples/` (+ a mixed-hit check).

## 18. v1.3: blocklist attribution (2026-12-15)
Branch `feat/list-attribution`. Compatible with firewalla-huge-blocklists `update_dns.sh` (verified against its real `build_outputs` output, committed in `tests/fixtures/lists/`).
- Discover `LIST_DIR/LIST_PATTERN` every pull; copy only files whose mtime/size changed; size re-checked after copy (atomic replace by update_dns.sh → discard, retry next pull).
- Parse `local-zone` block lines + `# List/Source/Entries` header (name falls back to file stem); files without block zones remembered as non-lists.
- Tables `lists`, `list_zones`, `zone_owner`; `domains.zone` (v3 migration). Attribution at query time → history attributed at once and follows list changes. Owner = first current file by name (Unbound keeps first definition); removed lists kept until `DAYS_KEEP_DATA`.
- UI: `6 Lists` (per-window blocks + share, Overlap 24h, zones, file time; DEDUPE note), drill-down lists, `t` tags (flat view), Health lines; API `windows[].lists`; export.
- Benchmark (1.2M zones): parse 2 s, insert 5 s, owner rebuild 0.7 s, ~90 MB DB (no `list_zones(file)` index: delete-by-file scan is 0.2 s).
- Docs: README section, docs/BLOCKLISTS.md (how the two repos work together), CONFIG/FIREWALLA/ARCHITECTURE/SECURITY.

## 19. Wrap long names
Branch `fix/wrap-long-domains`. Left truncation (`…name`) hid the start of long names with no way to read it in a narrow column.
- `ui/data.wrap()` replaces `truncate()`; rows get an explicit `height`. Applies to Domains (site, subdomain, flat), TLDs and New.
- Always on, no setting. Cost: fewer rows visible when names wrap.

## 20. v1.1.4: narrow screens
Branch `fix/narrow-hide-bar`. Below `BAR_MIN_WIDTH` (90 columns) Domains / TLDs drop the bar so names get its space.
- Also fixes layout using the pre-resize width (e.g. after rotating a phone): take it from the `Resize` event.

## 21. Heartbeat log line
Branch `feat/heartbeat-log`. Daemon logs time, next scheduled pull and minutes left every `HEARTBEAT_MINUTES` (default 15, 0 = off), in `TZ`. No line while a pull or its retries are running.

## 22. First paint with header-width columns
Same branch. `DataTable` sizes auto columns when idle, so the first paint could show names cut and no bar for seconds. `_Rows` sets explicit widths (Domains, TLDs, New).

## 23. Live follows on open
Branch `fix/live-auto-follow`. `L` only showed what was already pulled until `f` was pressed. It now starts follow (same poll interval and auto-stop); `L` on the Live screen is a no-op.

## 24. Release gate: stale apt layer, Trivy 0.77.0
- Cause: `apt-get upgrade` layer restored from the GHA cache, so fixed `login.defs`/`passwd` (CVE-2026-150246) never installed.
- Fix: `APT_REFRESH` build arg (per run) on both builds; Trivy pinned to v0.77.0.

## 25. No lookup on TLD rows
Branch `fix/no-lookup-on-tlds`. TLD rows reused the `d:` row key, so `o` sent a bare TLD (`com`) to `LOOKUP_URL`. TLD rows now use `t:`, and `o` there shows a warning instead.

## 26. Client attribution from Firewalla's dnsmasq ACL log
Branch `feat/client-attribution`. Unbound only sees `127.0.0.1`. Firewalla's patched dnsmasq already writes `/alog/dnsmasq-acl.log` with the real client for every query it forwards. Nothing changes on the Firewalla: blocktop only reads that file.

**Verified on the box (2026-12-16):**
- Line: `Dec 16 14:10:44 localhost dnsmasq[2897729]: [ACL][Allowed]ts=1797448244 mac=02:00:5e:00:53:01 sh=192.0.2.20 sh6= dn=0-0-2day.vercel.app pid=0`. `sh` = IPv4, `sh6` = IPv6, one of them can be empty.
- The ACL `ts=` equals the Unbound block line epoch for the same query (same second).
- A repeat query answered from dnsmasq's cache appears in **neither** log. So clients are added to blocks blocktop already counts, never extra blocks.
- `syslog:adm 0644` (readable as `pi`). Firewalla's logrotate rotates it about every 10 min, `.1` plain, `.2`–`.5` gzip: about 50 min of history.
- rsyslog collapses repeats: `message repeated N times: [ [ACL][Allowed]ts=… ]`.
- `[ACL][Blocked]` = Firewalla's own rules, not Unbound. Ignored.
- One DNS dnsmasq per network (`dnsmasq.dns.<iface>.conf`). All of them log to the same file.

**Off by default (privacy).** `CLIENTS=off|on`. Off: no ACL commands run, the Clients view keeps its "disabled" message, and `hits.client` stays `127.0.0.1` as today.

### Pull
- `CLIENT_PULL_MINUTES=10` (1–20; >20 is rejected because rotation leaves about 50 min). A separate ACL poll runs on its own schedule and **always right before every Unbound pull and follow poll**, so ACL rows for a block are local before the block is ingested.
- Remote command (read-only, coreutils only, the path validated like `FW_LOG_DIR`): `stat -c '%i %s'` on `ACL_LOG` and `ACL_LOG.1`, then `tail -c +<offset+1> | head -c <size-offset> | grep -F '[ACL]['`. No writes, deletes or renames: the file belongs to Firewalla.
- Offset tracked by inode, like `files`. If the inode changes, finish the old inode from `.1` (match by inode), then start the new file at 0. If the old inode is already in `.2.gz` or gone, there's a **gap**: log a warning once, count `acl_gaps`, show it in Health. Blocks in the gap get client `?`.
- First run with `CLIENTS=on`: read `.1` + current only (no gz backfill; older Unbound blocks have no ACL lines left).
- `ACL_LOG=/alog/dnsmasq-acl.log` env, for other Firewalla models.

### Parse (`blocktop/acl.py`)
- Keep `[ACL][Allowed]` only, with `ts mac sh sh6 dn`. `message repeated N times` → N copies. Lowercase the domain, strip the trailing dot. The MAC must match `^([0-9a-f]{2}:){5}[0-9a-f]{2}$`, and IPs are checked with `ipaddress`. Bad lines are counted, never raised.
- Store `acl_events(ts, domain, mac, ip4, ip6)`, pruned to 3 h (fixed). The index on `(domain, ts)` makes the join cheap.

### Join (at Unbound ingest, same transaction as today)
- For each block line: ACL rows with the same domain and `|ts_acl − ts_block| ≤ 1`.
  - 1 distinct MAC → `client = mac`.
  - More than 1 → `client = '*'` (shown as "several", count kept). Rare: same name, same second, different devices.
  - 0 → `client = '?'` (gap, or ACL poll failed).
- The dnsmasq duplicate block line matches the same MAC, so `DEDUP_SECONDS` still applies unchanged.
- `clients(mac PRIMARY KEY, ip4, ip6, first_seen, last_seen)` is upserted from every ACL row, to show the last IP.
- `hits`/`live_events` already have `client`: no schema change except the new tables. Old rows keep `127.0.0.1`, shown as "before client tracking".

### Names (this PR) — automatic lookup later
- `CLIENT_NAMES` = `mac=name` entries, separated by commas or newlines. `CLIENT_NAMES_FILE` comes free from the existing `*_FILE` handling. MACs are case-insensitive, and `-` is accepted as a separator.
- Validation: a bad MAC or empty name gives a startup warning naming the entry (not the whole value) and skips it. Names are ≤ 32 characters, escaped before Textual markup and HTML (no markup injection). A duplicate MAC means the last one wins, with a warning.
- Display: `name` if mapped, else the MAC. The drill-down shows `name · mac · ip`.
- Automatic names from Firewalla (redis host keys): **separate later section**, only after checking it on the box.

### Networks (optional)
- `CLIENT_NETWORKS=LAN=192.168.1.0/24,VPN=10.89.5.0/24`: label by the client IP's subnet (the first match wins). Unset → no network column.

### UI / API
- `2 Clients`: top clients per window (name/MAC, network, count, bar), `*` and `?` rows last. Enter → that client's top domains. `o` is off (no domain). `e` export.
- Domain drill-down: a "Clients" block listing the top clients for that domain.
- Live view: a client column when on.
- API: `/api/clients?window=`, and `client` in the existing domain/live JSON. Names come from config, never from the request.
- Health: ACL last poll, lines, gaps, unmatched %.

### Retention / privacy
- `hits.client` follows `DAYS_KEEP_DATA`, `acl_events` 3 h, `clients` pruned with `last_seen` > retention.
- Switching to `off` stops collection. Existing client data ages out. `blocktop --forget-clients` sets `client = '127.0.0.1'` in `hits`/`live_events` and empties `clients`/`acl_events` right away.
- SECURITY.md and CONFIG.md say plainly that this records which device was blocked from which domain.

### Tests (fixtures with documentation-range IPs and fake MACs, never real ones)
- Parser: normal, repeated ×N, IPv6-only, `[Blocked]` skipped, bad MAC/IP/garbage counted.
- Join: exact, ±1 s, 2 s miss → `?`, two MACs → `*`, dnsmasq duplicate → one client.
- Pull: offset resume, inode change with `.1` read, rotated-past-`.1` gap, `CLIENTS=off` issues no ACL command (fake remote records commands).
- Config: `CLIENT_NAMES` parse (comma, newline, `-`, uppercase, bad entry skipped, duplicate), `_FILE`, `CLIENT_PULL_MINUTES` > 20 rejected, `CLIENT_NETWORKS` overlap/bad CIDR.
- UI: Clients view rows and names, markup in a name rendered literally, drill-down clients block, the `o` warning.
- Retention and `--forget-clients`.
- Manual on the box: `dig` a listed domain from a LAN host and a WireGuard client, check both clients and the networks.

### Docs
CONFIG.md (new vars, the cache-hit note: "counts blocks that reached Unbound, not every attempt"), FIREWALLA.md (replace the "always 127.0.0.1" quirk), ARCHITECTURE.md (ACL poll + join), README (one line), SECURITY.md (privacy), `.env.example`.

### Built (2026-12-16): changes from the plan above
- Bad `CLIENT_NAMES` / `CLIENT_NETWORKS` entries **stop startup** (entry number named, value never echoed), like every other setting, instead of warn-and-skip.
- Heartbeat: one line covers both pulls (`…; client log read N min ago (ok), next in M min`).
- API: `clients[]` per window inside `/api/summary` instead of a separate `/api/clients`.
- Blocks older than the first ACL line keep `127.0.0.1`, shown as "before client tracking".
- A block whose Unbound client is not loopback (a device querying Unbound directly) keeps its IP.
- Version 1.2.0, schema v4.

## 27. One set of on/off words everywhere
Branch `feat/flexible-booleans`. Every on/off setting accepts `on/off`, `true/false`, `yes/no`, `y/n`, `1/0`, `enable(d)/disable(d)`, any case (`config.TRUE_WORDS` / `FALSE_WORDS`). The off words also turn off `LOOKUP_URL` and the "0 = off" numbers (`HEARTBEAT_MINUTES`, `DEDUP_SECONDS`). The error lists the spellings, never the value.

## 28. Device names from Firewalla
Branch `feat/firewalla-names`. Verified on the Gold Plus (2026-12-16): Redis `host:mac:<UPPER MAC>`; `name` = the name set in the app (differs from `dhcpName` exactly for renamed devices); `localDomain` = host part of Firewalla's `.lan` name; `bname`/`bonjourName`/`detect` come from Bonjour and are wrong for the server ("Generic PCL Laser Printer") → never used.
- `CLIENT_NAMES_FIREWALLA` (default **on**): one read-only `redis-cli` per 200 MACs with every ACL read (`HMGET … name userLocalDomain localDomain dhcpName dnsmasq.dhcp.leaseName`, `GET local:domain:suffix`, suffix falls back to `lan`). Renames show up within `CLIENT_PULL_MINUTES`.
- Order: `CLIENT_NAMES` › app name › `<host>.lan` › DHCP name › MAC. Picked at display time.
- Names are network data: control characters stripped, 64 chars max, plain text only; only validated MACs/IPs go into click actions.
- UI: names wrap (Clients view, Live); client screen lists every name, MAC, IPv4/IPv6, network; client names in the domain drill-down are clickable.
- Schema v5 (three columns on `clients`), version 1.3.0.

## 29. Esc on drill-downs
Branch `fix/drill-esc-footer`. Enter on a domain in the client screen opened **two** drill-downs: the `RowSelected` event bubbled from the client screen to the app, whose handler opened a second one. The client screen now stops the event, and the app only handles tables on its own screen. Drill-down, client and help screens get a footer showing `esc Exit`.

## 30. Docker Hub login for release builds
Branch `ci/dockerhub-login`. Release builds failed twice with `429` from `auth.docker.io` while pulling `moby/buildkit` (anonymous pulls are limited per runner IP, shared with other repos). The image job logs in to Docker Hub first when the `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` secrets exist (read-only token); without them it behaves as before.

## 32. Boundary hardening (v1.2.4)
Branch `fix/boundary-hardening`. Audit of every external boundary (SSH/remote files, network replies, timestamps, ENV, container restarts) for silent data loss, crashes and duplicate work on retry.

- **Interrupted rotation (data loss):** a kill between `mv blocks.log blocks.log.<epoch>` and `log_reopen` left Unbound writing to the renamed file; the next pull drained it as final, verified it and **deleted it while Unbound still wrote to it**, and never re-opened the log (`blocks.log not found`). Now `meta.rotate_pending` is set before the rename; the next pull sees the active log missing and renames the file back (Unbound's fd never moved), or runs `log_reopen` if the file is gone. Rotated files are never finalised while that is unresolved.
- **Retry after a failed commit (data loss):** the deduper remembered a chunk's events before its commit; a retry in the same daemon dropped them as duplicates. The deduper now journals and rolls back with the transaction.
- **Dedup before client:** dedup keyed on dnsmasq's `127.0.0.1`, so with `DEDUP_SECONDS` > 1 two devices blocked from the same name inside the window counted once. The client is resolved first, then deduplicated.
- **First run interrupted:** with `BACKFILL_ON_FIRST_RUN=false`, a first pull that rotated and then failed left `initialized` unset, so the next pull skipped the new log's existing bytes. First run now means no file was ever tracked, and `initialized` is set right after the first sync.
- **Rotation race:** `StopIteration` when the renamed file had an untracked inode (crashed the daemon). Now a warning; the next pull handles the file.
- **Timestamps:** lines older than `DAYS_KEEP_DATA` were dropped without a word; lines more than a day ahead of the local clock were stored and counted in every window. Both are now counted, logged and kept out (`clock?` warning).
- **ACL re-read:** an ACL file rotated mid-read reset the position to offset 0 of the tracked inode, so the next poll re-read (duplicated) everything already committed. The committed position is kept.
- **ACL rows pruned before the join:** raw ACL rows were kept 3 h from *now*; with `PULL_INTERVAL_MINUTES` > 180 or Unbound pulls failing for hours, blocks were joined after their ACL rows were gone (all `?`). Rows are now kept 3 h past the start of the last successful pull (at most 2 days).
- **Daemon crash loops:** any exception other than `OSError`/`sqlite3.Error` (and `http.client` errors from a misbehaving alert endpoint) killed the daemon; the supervisor restarted it into the same failure. Pulls record unexpected errors as failed pulls; the loop logs and continues.
- **Healthcheck kill mid-pull:** the heartbeat was only touched between pulls; a pull, list index or weekly `VACUUM` longer than ~2 min made the Quadlet (`HealthOnFailure=kill`) kill the container mid-pull. A watchdog thread keeps the heartbeat fresh while a loop iteration runs, for at most `3 × PULL_TIMEOUT_SECONDS`.
- **Breaker after restart:** a stored `breaker_until` (clock change, lower `BREAKER_COOLDOWN_MINUTES`) is clamped to one cooldown from start.
- **Disk:** only the mirror volume was checked; the DB volume (list copies, SQLite) is checked too. A list copy failing on a full disk no longer fails the pull.
- **Memory:** list indexing held every zone in a Python set (~2× the file size) under a 256 MB container limit with `LIST_MAX_MB=256`; zones are now streamed to SQLite in batches. `PULL_CHUNK_MB` is capped at 32: larger chunks did not fit the 64 MB `/tmp` tmpfs (`ENOSPC` on every pull) or memory.
- **Config:** a `*_FILE` that is not UTF-8 crashed with a traceback; it is now a config error.
- **Stop:** Podman's 10 s stop timeout was shorter than the supervisor's 15 s child wait; `StopTimeout=30` / `stop_grace_period: 30s`.
- **No-MAC ACL rows:** (v1.2.5, after the v1.2.4 release) dnsmasq logs `FF:FF:FF:FF:FF:FF` for the Firewalla's own lookups (`sh=192.168.1.1`, `sh=10.217.234.1` on `wg_ap`) and for IPv6 addresses it hasn't tied to a device (verified 2026-12-17: a phone's temporary `2600:4041:…` address; Redis `host:ip6:<ip>` has its MAC). blocktop stored all of them as one fake device. Now: Firewalla's own addresses → `fw` ("this Firewalla"), else Redis `host:ip4|ip6:<ip>` → the real MAC, else the IP. Schema v6 drops the placeholder from `clients`; old rows show as "unknown client".
- **ACL copytruncate:** (v1.2.5, after the v1.2.4 release) Firewalla rotates `/alog/dnsmasq-acl.log` by copy + truncate (current file keeps inode 2, `.1` is new; verified 2026-12-17). blocktop only handled rename rotation: lines written between its last read and the rotation were never read ("unknown client"; a block at 1797518440 had its ACL line, with MAC, in `.1`), and once the emptied file regrew past the old offset its start was skipped. Now a 256-byte head hash detects it and the rest is read from `.1`.
- **Exact second first:** (v1.2.5, after the v1.2.4 release) a block matches the device that asked in the same second; ±1 s only as fallback (fewer "several clients").
- **Docs:** stale "v2" notes (lists and Firewalla names exist), missing ACL/Redis commands in FIREWALLA.md, schema v5, ACL retention wording, RPZ note aligned with firewalla-huge-blocklists (RPZ lists are converted to local-zone files, so they are attributed today).

## 33. Header countdown, footer key flash (v1.2.5)
Branch `feat/next-countdown-key-flash`; also carries the §32 client fixes that landed after the v1.2.4 merge (no-MAC rows, copytruncate, exact second).
- Header `next:` showed only `HH:MM`, so a pull after midnight looked like today. Now `HH:MM (12 m)`, `tomorrow HH:MM (…)`, `Dec 19 HH:MM (…)`, `(due)` when overdue; minutes round up (never `0 m`), `h m` from an hour on.
- Footer feedback: every key binding runs through `App.run_action`; the matching `FooterKey` on the current screen gets `-pressed` (accent background) for 0.6 s. Hidden bindings (`1`–`6`, Tab) have no footer entry and don't flash.

## 34. Toggle state in the footer (v1.2.6)
Branch `feat/pause-indicator`. Pause, Group and Expand gave no lasting sign of their state (only a small `PAUSED` in the view bar). Now their footer entries stay lit (`-on`, yellow) while on; Expand only while grouped. A `ToggleFooter` re-applies it whenever the footer rebuilds its entries (otherwise the highlight was lost after mount). The header gets a `⏸ PAUSED (p)` badge after the name.

## 35. Filter `esc Back`, palette shortcuts (v1.2.7)
Branch `feat/filter-esc-back`. The `/` filter box gave no hint how to leave it (Esc worked, but its binding was hidden). The box is now a `FilterInput` whose own `escape` binding (`app.clear_filter`, "Back") shows first in the footer while it has focus, like Help's `esc Exit`. The Live window's filter already showed `esc Back`.
- Maximize (palette) had no visible way back: while a widget is maximized the footer shows `esc Back` first (`check_action` hides it otherwise, so Esc still clears the filter).
- `^k` toggles the keys panel (palette → Keys), first in the footer, lit while shown. `^f` toggles maximize, lit while maximized; `^m` is impossible (Ctrl+M is Enter in terminals).
- Palette: Screenshot removed (writes an SVG inside the container; in the web UI it opened a blank tab and printed terminal codes), Quit removed (`q`).

## 36. Manage blocklists from the Lists view (v2.0.0, 2026-12-17)
Branch `feat/list-management`. Needs firewalla-huge-blocklists `update_dns.sh` v3.2.0 (branch `feat/machine-interface`, §36.2). Goal: from `6 Lists`, see every list's state, add / edit / enable / disable / delete / reorder lists in `blocklists.env`, and pull new copies (all, or one list) with live progress, without SSHing in by hand.

### 36.1 Decisions
| Question | Decision |
|---|---|
| Where does the logic live? | **On the Firewalla, in `update_dns.sh`.** blocktop is a remote control. Porting convert/dedupe/test/install/rollback to Python would duplicate ~1,800 lines of root-side safety code, and the Unbound test + atomic install + rollback must run on the box anyway |
| Who owns the `blocklists.env` grammar? | The script. blocktop edits lines but asks the script to parse and validate (`--list-env`, `--validate`). Light client-side prechecks (name, `http(s)://`, `.conf`) are for instant feedback only |
| Scope | Day-2 operations only. **Out of blocktop:** installing/downloading the script, creating the first `blocklists.env`, DoT config, Unbound cache sizing. Those stay in firewalla-huge-blocklists docs; blocktop's prerequisite line says "update_dns.sh installed" |
| Default | `LIST_MANAGE=off`. Read-only status (§36.5 P1) works without it |
| Edits vs running | Edits write `blocklists.env` at once (no effect on DNS until a run). Header shows "N pending" = env differs from installed files. No staged buffer to lose |
| Priority | Order in `blocklists.env` = DEDUPE priority = attribution credit (BLOCKLISTS.md). Reorder is a first-class action with that explained in the UI |
| Web UI | Management keys **hidden in the web UI** unless `LIST_MANAGE_WEB=on` (web has no login and the LAN can reach it; this feature writes config and runs a root script). `/api/summary` stays read-only |
| Root | `sudo -n /home/pi/update_dns.sh …` as `pi`. `-n` fails fast if sudo wants a password. The pull key is already `pi`, so the key gains no new power; the new exposure is the UI, hence the web gate |

### 36.2 Contract: firewalla-huge-blocklists v3.2.0 (separate PR there)
All new modes reuse existing functions (`parse_env_file`, `normalise_to_domains`, `load_state`, `show_status`). No new grammar, no behaviour change without a flag. JSON has `"schema":1`; blocktop refuses unknown major schema and `--version` < 3.2.0 (list view stays read-only with "update update_dns.sh").
| Flag | Root | Output / effect |
|---|---|---|
| `--version` | no | `firewalla-huge-blocklists update_dns.sh v3.2.0` (exists) |
| `--status --json` | no | `{schema, version, unbound{running,port,rss_mb}, last_run{ts,result}, pending_install, rolled_back, running, schedule{cron,in_user_crontab,live,old_root_entry}, stale_days, lists[{name,url,output,enabled:true,last_success,entries,age_days,stale,result}]}`. `running` = flock probe of `LOCK_FILE` |
| `--list-env [--env F]` | no | One object per env line: `{line, kind: list\|disabled\|comment\|blank\|error, name,url,output, description, error}`. `disabled` = a commented line that parses as a list (the template's catalog). `description` = directly preceding `# …` line |
| `--validate [--env F]` | no | Same checks as a real run (duplicates, outputs inside `unbound_local/`, reserved names); JSON errors; exit 0 ok / 2 invalid. Never touches state |
| `--check-url URL` | no | Download (cap `CHECK_MAX_MB`, default 64, retries as a run), HTML check, format detection per line, valid/rejected counts, `MIN_ENTRIES` verdict, first 5 domains. Writes nothing outside a temp dir |
| `--only NAME[,NAME]` | yes | Re-download only these lists; the others come from `cache/*.domains` (`previous_domains` already falls back to it). Dedupe, config test, install, verify, rollback unchanged. Unknown name → exit 1 before any change |
| `--install-cron` / `--remove-cron` | yes | exist (P4) |
Tests there (`tests/run_tests.sh`): each flag against a fake tree; `--list-env` on the shipped `blocklists.env` (catalog entries = `disabled`); `--only` leaves other lists' files byte-identical; `--validate` accepts exactly what `parse_env_file` accepts (same function). Docs: CONFIGURATION.md "Machine-readable interface"; README stays short (one line).

### 36.3 blocktop design
**Config** (all ENV, `_FILE` variants as elsewhere, on/off words per §27, paths through `_SAFE_REMOTE_PATH`)
| Variable | Default | |
|---|---|---|
| `LIST_MANAGE` | `off` | Show manage mode, allow edits and runs |
| `LIST_MANAGE_WEB` | `off` | Allow the above in the web UI |
| `LIST_SCRIPT` | `/home/pi/update_dns.sh` | |
| `LIST_ENV_FILE` | `/home/pi/.firewalla/config/blocklists.env` | |
| `LIST_UPDATE_TIMEOUT` | `900` | s; the UI gives up waiting, the run on the Firewalla continues |
| `LIST_ENV_BACKUPS` | `10` | `blocklists.env.bak.<epoch>` kept next to it (outside `unbound_local/`, so Unbound never loads them) |
`check-config` verifies the paths are well formed; it does not contact the Firewalla.

**New module `blocktop/listmgr.py`** (keeps `remote.py` read-mostly; it calls `Remote._run`, extended with `data: bytes | None` for stdin).
- `status()`, `env_lines()`, `check_url(url)`, `validate(candidate)`, `apply_env(new_text, expect_sha)`, `run_update(only, dry_run, force, on_line)`.
- **User text never goes in a command string.** URLs/names/outputs travel only as file bytes on stdin; the script validates them. Only integers, `NAME` lists (`[A-Za-z0-9_.-]+`, re-checked, `shlex.quote`d) and fixed flags reach argv.
- Edit flow (`apply_env`): `sha256sum` live file at open → edit lines in memory → `cat > ENV.new.<pid>` (stdin) → `--validate --env ENV.new.<pid>` → `[ "$(sha256sum < ENV)" = <sha> ] && cp -p ENV ENV.bak.<epoch> && mv -f ENV.new.<pid> ENV` → prune backups (strict name pattern). A changed sha (you edited with nano meanwhile) aborts with "changed on the Firewalla, reload". Failure removes the temp file. New file is `pi`-owned like the script's own (`set_owner`).
- **Line editor** (`blocktop/envfile.py`, pure Python): keeps every line byte-for-byte (comments, CRLF, BOM, blank lines, unknown text) except the touched one. Toggle = add/remove leading `# `. Delete = list line plus its directly preceding description comment when that comment is not itself list-shaped and is preceded by a blank line/file start. Move = swap with neighbouring *list* line (enabled or disabled) carrying its description. Add = append after the last list line, or before the cursor row. Name already present as `disabled` → offer Enable instead. Output defaults to `<name>.conf`.
- **Run flow**: `ssh … sudo -n <script> [--dry-run] [--force] [--only A,B]` (no `--quiet`, so progress is on stdout, no PTY, `-T` as today). Lines stream to the UI. Exit 0 ok, 2 partial (previous versions kept), 1 error/rolled back. A dropped SSH session cannot stop the run (script traps HUP/PIPE and logs to its own file). Concurrent run: script's flock says so; UI shows "update already running (started by cron or another session)" from `status().running` and disables run keys. After any run: force a pull so the list index and `6 Lists` refresh at once.
- **Audit**: new table `manage_events(ts, action, target, detail, ok)` (schema v+1, migration like earlier ones), shown in Health (last 10) and `GET /api/summary` is unchanged. URLs are stored and shown with the query string masked (`?…`), because list URLs can embed tokens; env backups on the Firewalla hold the real text.
- **Pending**: compare `--list-env` enabled set (+order, +URL) with installed list files/`# Source:` headers: added, disabled/deleted (file will be removed), renamed (shows old as removed), URL changed (shrink check skipped), reordered (credit shifts).

**UI (Lists view, key `6`; existing block-count columns unchanged)**
- `m` toggles Manage mode (footer entry lit while on, §34). Only when `LIST_MANAGE=on` and, in web, `LIST_MANAGE_WEB=on`; otherwise the key shows why.
- Manage table: `#` priority · on/off · name · domains · updated · age (⚠ stale) · last result · host/path of URL. Disabled lists dim (the catalog), env errors red with the script's message, description line in the detail strip. Summary line: Unbound state, schedule, last run + result, "N pending", total enabled domains, rolled-back / interrupted warnings (script flags).
- Keys: `space` enable/disable · `a` add (form: name, URL, output; **Check** runs `--check-url` and shows format, domains, verdict before Save) · `e` edit · `d` delete (confirm lists consequence: file removed next run) · `J`/`K` move · `c` check URL now · `u` update all · `U` update selected only · `D` dry run · `F` force · `R` reload from Firewalla · `Esc` back.
- Update screen (modal, §23/§29 conventions): confirm step states "Unbound restarts only if something changed; cache is kept otherwise" and offers Dry run / Update; then streams output; `Esc` detaches (run continues remotely); on finish shows exit meaning, per-list result from `status()`, and "new vs previous domains" per list from the script's own log lines.
- Help screen, footer and `docs/CONFIG.md` key table updated. Narrow screens (§20): manage columns collapse to name · on · age · result.

### 36.4 Safety & failure cases
| Case | Behaviour |
|---|---|
| Script missing / < 3.2.0 / `sudo -n` fails | Manage mode shows the exact reason; reading still works |
| `blocklists.env` has invalid lines | Shown red; **edits to other lines still allowed**; a run is allowed (script then removes no lists, exit 2) with a banner saying so |
| Edited by hand meanwhile | sha check refuses, reload offered, nothing lost |
| Candidate fails `--validate` | Not installed; script's message shown; temp file removed |
| Download fails / HTML / shrinks > 50% | Script keeps the previous version of that list; run ends 2; UI says which list |
| Unbound fails after install | Script rolls back (exit 1); UI shows it and `rolled_back` banner; retry needs a change or Force |
| Two runs (cron + UI) | flock; second reports busy, no queue |
| Web session | Keys hidden unless `LIST_MANAGE_WEB=on`; every write is audited |
| `REMOTE_DELETE=false` | Unrelated to logs; blocktop never deletes list files itself (the script does) |
| Allow-file / DoT conf / `unbound_custom.conf` | Never touched; `OUTPUT_FILE` reserved names enforced by the script |

### 36.5 Phases
- **P0 (firewalla-huge-blocklists PR)**: §36.2 flags, tests, docs. Release v3.2.0.
- **P1 read-only, no `LIST_MANAGE` needed**: `status()` in the Lists view (age, result, domains, schedule, running/rolled-back, disabled catalog, env errors) and Health; JSON `lists[]` gains `last_success`/`result`/`stale`. Script absent → today's behaviour.
- **P2 edit**: `envfile.py`, `apply_env`, add/edit/toggle/delete/move, Check URL, backups, audit, web gate.
- **P3 run**: update/only/dry-run/force, progress screen, post-run pull, pending indicator.
- **P4 extras (v1.5)**: schedule modal (`--install-cron`/`--remove-cron`, 5 fields `[0-9*/,-]`), "apply allow" in the drill-down (runs the two commands `allow.py` already builds, same gate), dry-run diff view (planned changes per file).
Release v2.0.0 = P1–P3 (renamed from v1.4.0).
**P4 built (2026-12-19, branch `feat/p4-schedule-allow-diff`):** `T` schedule dialog is a front-end for the script's own cron (`--install-cron`/`--remove-cron`; one schedule, no second scheduler; `schedule.py` validates, minute must be a single number). `A` in the drill-down queues an `allow` job (add: file entry first, then live `unbound-control local_zone`; remove: file only, never `local_zone_remove`). Dry-run preview on the run screen (`RunModel.preview()`: grown/shrunk/same/failed, net, file adds/removes, moves of 10%+) with `A` to apply the same run for real. Job kinds `schedule` and `allow` are gated like edits (`LIST_MANAGE_WEB`).

**Built differently from the design above (2026-12-18):**
- The UI never opens SSH. It queues jobs in `manage_jobs`; a worker thread in the daemon (own DB connection) runs them via `listmgr` and stores progress in `manage_events` and a status snapshot in `meta` (`lm_*`). Reason: an update takes minutes (longer than PULL_TIMEOUT_SECONDS) and must not block pulls or trip the watchdog; the UI stays database-only.
- Edits are small ops (toggle/add/edit/delete/move) applied by the worker against the live file, so the compare-and-swap happens where the file is read; no env text or URL travels through the UI.
- No separate "audit" table: finished jobs keep a masked `detail` (30 days) and wipe their parameters. Pending = `meta.lm_dirty` (set by a saved edit, cleared by a full non-dry update).
- All of it needs `LIST_MANAGE=on`, including the read-only status (P1), because the status comes from the daemon's snapshot. Default behaviour is unchanged.
- "Apply now / Later" prompt became a notice plus the pending line and `u`. Check URL cannot be cancelled mid-download; changing the URL discards the result.

### 36.6 Tests
- `tests/fixtures/script-3.2.0/*.json`: real output of the v3.2.0 script (status, list-env, validate ok/bad, check-url ok/html/short), regenerated by a documented command; blocktop never downloads the script in CI.
- `tests/fake_update_dns.sh`: stub implementing the CLI contract (flags, exit codes, streaming lines, flock-like busy) run through `local_prefix()` against a fake Firewalla tree, like `test_pull.py`.
- `envfile.py`: round-trip identity for every shipped `blocklists.env`; CRLF/BOM; toggle/delete/move/add golden cases; delete keeps unrelated comments; add duplicate → enable offer.
- `listmgr.py`: sha-conflict abort, temp cleanup on every failure, backup prune only matches `blocklists.env.bak.<10 digits>`, injection table (names/URLs with `;`, `$()`, newline, quotes never reach argv), `--only` name validation, timeout/detach leaves remote run alone, masked URLs in logs/audit.
- UI (Textual pilot, as `test_ui.py`): mode toggle, key flows, confirm modals, update screen stream and Esc, web gate hides keys, narrow layout.
- ruff, mypy strict, pytest; `test_boundaries.py` extended: nothing outside `listmgr.py` can reach the write commands.

### 36.7 Docs
README: one line under "Works with firewalla-huge-blocklists" (optional list management, off by default) + link. `docs/BLOCKLISTS.md`: "Managing lists" (keys, priority = credit, pending). `docs/CONFIG.md`: the six variables, keys. `docs/FIREWALLA.md`: new rows in "What blocktop runs" (only with `LIST_MANAGE=on`), `sudo -n true` check. `SECURITY.md`: threat-model rows (config write + root script, web gate, URL masking, audit) and the changed statement "installs nothing / never edits its configuration" → "with `LIST_MANAGE=on` it edits `blocklists.env` and runs your `update_dns.sh`". `docs/ARCHITECTURE.md`, `.env.example`, help text.

### 36.8 Verify on the box (before release)
`ssh pi@fw 'sudo -n true && /home/pi/update_dns.sh --version'` · P1 view matches `--status` · add a bad URL (HTML) → Check rejects, run keeps previous · disable a list → pending shows removal → Dry run lists it → Update removes the file, `6 Lists` shows `(removed)` · kill the UI mid-update (run finishes, log complete) · start cron-style run + UI run (busy) · edit with nano during an open editor (sha abort) · web UI without `LIST_MANAGE_WEB` has no manage keys.

### 36.9 Defaults chosen (change before building if wrong)
Edits apply immediately, runs are manual · delete and disable are separate · no auto-run after an edit · web gate default off · schedule editing deferred to P4 · `--only` re-downloads just that list but the whole set is still deduped, tested and installed.

### 36.10 Progress feedback during add / change / enable / delete / update (supersedes the update-screen bullet in §36.3)
Every list change only takes effect through a run, and a run is slow (downloads, conversion of hundreds of thousands of domains, dedupe, throwaway-Unbound test, install, restart, verify; minutes on a big set). The UI must never look idle.

**Script side: `--progress` (add to §36.2 / v3.2.0).** With it, the script also prints stable machine lines next to the normal log: `##PROGRESS {"phase":"fetch","list":"oisd_big","i":2,"n":5,"state":"start|ok|failed|kept","domains":251234,"prev":249870}`. Phases, in order: `lock` → `recover` → `fetch` (per list) → `build` (convert/dedupe) → `plan` (files to add/replace/remove, with counts) → `test` (throwaway Unbound) → `install` → `restart` → `verify` → `done` (`result`, exit code). blocktop never parses the human log text for state; it only shows it. Without `--progress` support (older script) the screen degrades to the raw log with a timer.

**Run screen (modal, opens automatically after Save when you choose "Apply now"; also from `u`/`U`/`D`/`F`)**
- Phase stepper across the top: `✓ fetch  ✓ build  ● test  ○ install  ○ restart  ○ verify`, current phase highlighted with a spinner and its own elapsed time.
- Per-list table, one row per list in env order: state (`waiting` · `downloading` spinner · `converting` · `✓ ok` · `✗ failed, kept previous` · `removed` for deleted/disabled lists), domains now vs previous with delta (`251,234 (+1,364)`), source host. Rows for lists being added, changed (URL) or removed are tagged `new` / `changed` / `removing`, so the edit you just made is visibly the thing being processed.
- Overall bar: determinate during `fetch` (lists done / total), then phase steps; indeterminate pulse inside long phases (`build`, `test`, `verify`) so it visibly moves. Total elapsed timer and "typical: Nm" from the last run's duration, kept in `manage_events`.
- Heartbeat: the script's output is the liveness signal. If no line for 20 s the status line says `still working in <phase> (no output for 20 s)`, in yellow after 60 s, never a frozen screen. SSH loss is shown as `connection lost - the update continues on the Firewalla`, then blocktop polls `--status --json` (`running`, `last_run`) until it finishes and shows the result.
- Impact banners at the right moment: before `restart` "Unbound restarting - DNS cache is cleared"; during `verify` "checking that a blocked domain returns 0.0.0.0"; on rollback a red banner "rolled back - previous lists restored".
- Raw log pane toggled with `l` (follows the tail), so nothing is hidden.
- Finish: green/yellow/red result banner (ok / partial: some lists kept previous / failed or rolled back), per-list result, total domains, duration, then an automatic pull so `6 Lists` shows the new counts. `Esc` detaches (run continues remotely, header shows `⟳ list update: <phase>` until done); `Enter` closes when finished.
- Terminal bell/notification is not used; if `NOTIFY_URL` is set, a finished run optionally sends one status line (no domains, no URLs), `NOTIFY_ON_UPDATE=off` by default.

**Smaller waits**
- `Check URL`: spinner, bytes downloaded, then format/domains/verdict; cancellable with `Esc`.
- Save to `blocklists.env`: steps shown as `validating → saving → backup` (sub-second normally).
- After Save of an add/change/delete/enable/disable: footer toast and a prompt `Apply now (u) · Later`; choosing Later leaves the `N pending` badge (changed rows marked `+ new`, `~ changed`, `- removing`) on the manage table.
- Manage-table rows being processed by a detached run show a live spinner and state.

**Tests**: stub script emits `##PROGRESS` sequences (normal, one list failing, rollback, slow/no output, connection drop mid-run, old script without `--progress`); Textual pilot asserts stepper/row states, stall banners (fake clock), detach/reattach, result banners; script repo tests assert the phase order and that `--progress` leaves normal output unchanged.

## 37. Boundary hardening, round 2 (both repos, 2026-12-19)
Branches `fix/boundary-hardening-2` here and in firewalla-huge-blocklists. Second audit of every external boundary (SSH/remote files, script output, timestamps, ENV, container restarts), this time covering what §32 predates: list management (§36), the allow helper and update_dns.sh v3.2.x. Scope: silent data loss, crashes/stalls, duplicate work on retry. No style changes.

### blocktop
- **Failed COMMIT (stall/data loss):** `store.transaction` left the connection inside the open transaction when `COMMIT` itself failed (disk full, I/O error, deferred constraint). Every later write on that connection either failed ("cannot start a transaction within a transaction") or joined a transaction that never committed, until a restart; the `ROLLBACK` in the error path could also hide the real error. Now a failed `COMMIT` is rolled back, and `ROLLBACK` only runs while a transaction is open.
- **Maintenance blocks pulls (stall):** an exception in daily retention, the weekly `VACUUM` (needs ~DB size free) or the alert check aborted `tick()` before the scheduled pull, and nothing was stamped, so it repeated every 2 s: no pulls, a full DB rewrite attempted every tick, heartbeat still healthy. Each step is now isolated; a failed prune/VACUUM is retried after an hour.
- **Partial `blocklists.env` (data loss, cross-repo):** the staged candidate was not checked before the swap and not flushed. A candidate cut short at a line boundary still validates, and update_dns.sh then removes the generated `.conf` of every list missing from it. The swap now checks the staged file's sha256 against what blocktop sent and `sync`s it before `mv`; a failed stage removes its temp file.
- **Lost edit acknowledgement:** when the swap succeeded but its reply was lost (SSH drop/timeout) the job failed and `lm_dirty` was never set: the edit was live but nothing showed as pending, and a retry was a no-op. On a failed apply the worker re-reads the file; if it already holds the new text the edit counts as saved.
- **ALLOW_FILE rewrite (data loss/broken config):** removing an allow truncated `ALLOW_FILE` in place (`cat tmp > file`, temp in `/tmp`); an interrupted or disk-full write left a partial file inside `unbound_local/`, losing other entries and breaking Unbound's config (every list update then fails its config test). A grep read error (`|| true`) wrote an empty file. Now: hidden temp beside the file + `mv`; grep errors fail the command.
- **ALLOW_FILE without trailing newline:** appending glued the new entry to a hand-edited last line (invalid config). A newline is added first (apply job and copy-paste command).
- **Mirror durability:** `_heal_mirror` replaced the mirror without fsync right before the Firewalla copy is deleted; new mirrors were created without a directory fsync, so a power cut could drop the file while the DB had committed it, after which that rotated file could never be verified (kept on the Firewalla forever, permanent alert). Now: fsync file + directory; a missing or short mirror is rebuilt from the Firewalla copy (the original; counts are already committed). Leftover `*.heal` files are removed at start.
- **Update outlives `LIST_UPDATE_TIMEOUT`:** ssh is killed but the script keeps running (it ignores HUP); the job raised before requesting the post-run pull and the status refresh. Both now always run, and the job says the run may still finish on the Firewalla (also for jobs cut off by a restart).
- **Job stuck "running":** if `job_finish` still failed after its retries, the job stayed `running` and every later update was coalesced into it until a restart. The finish is kept and retried on the next worker step.
- **Same-second env backup:** two edits in one second overwrote `blocklists.env.bak.<epoch>` (the pre-edit original). A taken name gets a `.<pid>` suffix; the result reports the real path.
- **Pull cut off by a restart:** its `pulls` row kept `finished` empty forever. Closed as failed ("interrupted by a restart") at daemon start.

### firewalla-huge-blocklists (update_dns.sh 3.2.4)
- **`--only` after a URL change (wrong data):** an unselected list whose URL changed reused the cache of the *old* URL and was installed under the new `# Source:` header, recorded as ok. It is now downloaded.
- **Cache temp leak:** cache files are written via `.<name>.domains.tmp.<pid>`; recovery only removed `*.tmp`, so a run killed while updating the cache leaked a full domain list per list. Recovery now removes them.
- **`--check-url` work dirs:** a killed check left `unbound_check.*` (up to `CHECK_MAX_MB`) forever. Recovery removes ones older than 60 min (a running check is never touched).
- **Journal window across DST:** `journalctl --since` got local wall time (ambiguous at the fall-back hour); now `@epoch`.

### Tests
Each finding gets a test that fails before the fix (blocktop `tests/test_boundaries.py`, script `tests/run_tests.sh`).

### Docs
FIREWALLA.md (edit + allow commands), CONFIG.md (`LIST_UPDATE_TIMEOUT` wording), CONFIGURATION.md (recovery list) in the other repo.

## 38. Boundary hardening, round 3 (both repos, 2026-12-20)
Branches `fix/boundary-hardening-3` here and in firewalla-huge-blocklists. Third pass over every external boundary (file I/O, SSH/script output, timestamps, ENV, container restarts), looking only for what §32/§37 left: silent data loss, crashes/stalls, duplicate work on retry. No style changes. Each finding was reproduced before it was fixed.

### firewalla-huge-blocklists (update_dns.sh 3.2.6)
- **Log lost when the caller goes away (silent data loss):** `log()` piped every line through `tee`, which writes stdout first. Once the reader of stdout is gone (blocktop's `LIST_UPDATE_TIMEOUT`, a container restart, a dropped SSH session), `tee` dies of SIGPIPE before it writes the log file. The run carries on (it ignores HUP/PIPE by design) but install, restart, verify and rollback never reach `/var/log/unbound_update.log`. Reproduced: a run read through `| head -n1` installed its list and logged 1 line. Fix: append to the log file first, then echo to stdout; each can fail on its own.
- **Numeric settings unchecked (wrong rollback / skipped test / crash):** every number setting is used raw in `(( ))`. `VERIFY_TIMEOUT=2m` or `1.5` is an arithmetic error, so the wait loop never runs and **every good update is rolled back**. `CONFIG_TEST_TIMEOUT=2m` skips the config test silently. A word (`abc`) is an unbound variable under `set -u`; the script then dies wherever it is first used, including after Unbound was restarted with the new lists (the next run rolls that install back). `MAX_SHRINK_PERCENT=150` disables the shrink check. Fix: `normalise_ints` validates every number (and its range) before anything runs, like `normalise_bools`.
- **`--check-url` outlives its caller (duplicate work):** each attempt may take `--max-time 600`, three attempts. blocktop gives up after 180 s, but the check keeps downloading on the Firewalla, and a retry starts a second one next to it. Fix: `CHECK_MAX_TIME` (seconds per attempt, default 600 as before) that blocktop sets so the whole check ends inside its timeout.
- **JSON cut short (crash):** `--status --json` dies mid-object under `set -e` when a list file disappears between `-f` and `stat` (a concurrent run removing it); `--check-url` printed nothing when its work dir could not be created. Both now degrade (mtime unknown / a JSON error object).

### blocktop
- **Non-UTF-8 byte in `blocklists.env` (stuck edits):** `read_env` decoded with `replace` and hashed the *decoded* text, so the compare-and-swap hash never matched the file: every edit failed with "changed on the Firewalla: reload and retry", forever. Fix: decode/encode with `surrogateescape`, so the bytes round-trip exactly and the hashes match; the bytes blocktop does not edit are written back unchanged.
- **Non-UTF-8 in the script's JSON (crash of list management):** `json.loads(bytes)` raises on invalid UTF-8 (a Latin-1 comment in `blocklists.env` reaches `--list-env` descriptions), reported as "not JSON (is update_dns.sh v3.2.0 or newer?)"; the Lists view snapshot then failed on every refresh. Fix: decode with replacement before parsing.
- **`LIST_UPDATE_TIMEOUT` never fires while output flows (stall):** the stream deadline was only checked after 0.5 s of silence. Fix: check it on every line.
- **ACL `.1` rotated mid-read (silent data loss):** when the tracked `.1` rotated to `.2.gz` during its read, the poll still moved its position to the current file before stopping, so the rest of `.1` was skipped with no gap recorded, and `acl_read_ts` advanced past it (gap recovery would not reach back). Fix: stop before moving on, and only advance `acl_read_ts` after a complete poll; the next poll sees a gap and reads the rest from the gzipped rotation.
- **Corrupt/partial ACL archive accepted (silent data loss):** `zcat | head -c` without a pipe status check returned exit 0 for a truncated or corrupt `.N.gz` (one being written by logrotate), so recovery stored part of it and declared the gap closed. Fix: check `zcat`'s status (`PIPESTATUS`; SIGPIPE from the size cap is fine); a bad archive leaves the gap in place and counted.
- **UI crash on a busy database (crash):** `queue_job` / `request_pull` open a write transaction with a 5 s busy timeout. Indexing a large list holds the write lock longer, so `r`, follow mode's timer or any list action during it raised `database is locked` and the TUI (or web session) exited. Fix: both return "not queued" and the UI says the database is busy.
- **Export name repeats in the DST fall-back hour (overwrite):** `blocktop-<view>-%Y%m%d-%H%M%S` is local wall time; an export at 01:30:00 EDT was overwritten by one at 01:30:00 EST. Fix: the UTC offset is part of the name.
- **List copy left after a crash (disk):** `.list.tmp` (up to `LIST_MAX_MB`) in the DB volume stayed after a kill mid-index. Removed at daemon start.

### Not changed (noted)
- Unbound counter resets: a restart (every applied update) is detected when the counter goes down; a restart after which more queries were counted than before is not. Fixing it needs `time.up` per sample (schema change); the error is a slightly low query rate for that interval only.
- A job cut off by a restart after its edit landed shows as failed and the "pending" marker is not set; retrying is a no-op ("already exists"/"nothing to change") and the next update applies the file.

### Tests
Each finding gets a test that fails before the fix (blocktop `tests/test_boundaries.py`; script `tests/run_tests.sh`).

### Docs
CONFIG.md (`LIST_UPDATE_TIMEOUT`, export names), BLOCKLISTS.md / FIREWALLA.md (check-url limits) here; CONFIGURATION.md (number settings, `CHECK_MAX_TIME`, log file) in the other repo.

## 39. Restart-proof query rate and edit recovery (2026-12-20)
Branch `fix/qstats-uptime-edit-recovery`. The two items §38 left open.

### Unbound restart detection (qstats)
- Today a restart is assumed only when a counter goes down. If Unbound restarted and has already counted more than at the previous sample, the delta `q1 - q0` silently drops everything counted before the restart.
- `unbound-control stats_noreset` also prints `time.up` (seconds since start, with decimals; `parse_stats` drops it because it keeps whole numbers only). Store it per sample: schema v8 adds `qstats.up REAL` (NULL for old rows, `ALTER TABLE … ADD COLUMN`).
- Restart test: Unbound's start time (`ts - up`) moved forward by more than `RESTART_SLACK` (60 s: sampling latency; the Firewalla/host clock offset cancels out). Then the interval counts `q1` (queries since the restart). Without `up` on either sample, the old "counter went down" rule applies.
- Not recoverable by any means: queries between the previous sample and the restart (Unbound loses them).

### Edit cut off by a restart
- Before the swap, `_edit` records `lm_edit_inflight` = `{job, name, sha}` (the new file's hash) in `meta`; cleared when the edit's outcome is known (also on an ordinary failure).
- Found at worker start (a kill skipped the clear): the job was already marked failed by `job_recover`. The worker re-reads `blocklists.env`: equal hash → the edit landed: job `done` ("saved; confirmed after a restart") and pending marked, exactly as a normal edit. Otherwise the job stays failed, saying the edit did not reach the Firewalla.
- A hash, not re-applying the edit: "move" is not repeatable, so "already applied" can't be told from "never applied" that way.
- If the Firewalla can't be reached at start, the check is retried every `INFLIGHT_RETRY` (60 s); a new edit resolves it first with the text it reads anyway, so a marker is never overwritten unresolved.
- Not attempted: comparing the live file with the last applied one in general (hand edits). A cron run applies the file without blocktop knowing, so that would show "pending" falsely after every cron run.

### Tests
Uptime parsing, restart with a higher counter, old rows without `up`, migration v7→v8; edit landed then killed → done + pending; not landed → failed; Firewalla unreachable at start → resolved later; a new edit resolves an old marker first.

## 40. Boundary hardening, round 4 (both repos, 2026-12-22)
Branches `fix/boundary-hardening-4` here and in firewalla-huge-blocklists. Fourth pass over every external boundary, for what §32, §37, §38 and §39 left. Each finding was reproduced first; every test fails on the old code unless noted.

### blocktop
- **Wrong local clock (silent data loss, both ways):** retention and the too-old/future checks trust this host's clock. A host that started with a wrong date skipped every pulled line (offset committed, Firewalla copy later deleted) and, with a date in the future, the daily prune emptied the database and the mirrors. Fix: `Remote.now()` (`date +%s`); a pull, a client-log poll and the prune refuse to run while the clocks are more than a day apart (`RemoteError("clock")`). An unreachable Firewalla also postpones the prune.
- **Clock set back (stall):** `next_pull`, client-log, alert, maintenance, rotation and list-snapshot timers were absolute times, so after a step back nothing ran until the old time came round again; `_wait` could sleep for the size of the step. Fix: no timer lies further ahead than its own interval.
- **Clock steps in the query count:** a restart hidden by a step back gave a negative count; a step forward counted every query since Unbound started as new. Fix: a counter that went down is always a restart, and a new process must be younger than the interval.
- **Weekly VACUUM never worked above 64 MB:** SQLite puts its temp copy in `/tmp`, a 64 MB tmpfs in the container (`database or disk is full`, retried hourly). Fix: `SQLITE_TMPDIR` = the database directory.
- **List-management worker gone after a locked start:** if the database was locked for over 5 s while the thread opened it, the thread died and every job stayed queued until a restart. Fix: retry.
- **Edit lost track of when the connection stays down:** §37's re-read after a lost reply fails if the connection is still gone; the in-flight marker was cleared anyway, so a live edit never showed as pending. Fix: keep the marker until the file could be read.
- **Refused log rename:** failed the whole pull although its blocks were stored, and stamped `last_rotate`. Now a rotation problem (warning and alert).
- **Schedules cron refuses:** `17 3/2 * * *` passed; cron rejects the whole crontab for it.
- **Wrong list credited (`DEDUPE=false`):** a zone in several files was credited to the first file by name; Unbound uses the last one (tested on the Firewalla's 1.26.1, 2026-12-22). Fixed; schema v9 rebuilds `zone_owner`, so history is corrected.
- **UI/API during the first start:** a database file without tables yet raised; now "no daemon".

### firewalla-huge-blocklists (update_dns.sh 3.2.7)
- `user_crontab`, the live crontab and `unbound_custom.conf` could be replaced by a cut-short copy (`grep … || true`).
- `--install-cron` accepted any five words; one bad line makes cron refuse the whole merged crontab after a reboot.
- Update downloads had no size limit: `MAX_LIST_MB`, also enforced after decompression.
- Names defined in the user's own files are left out of the generated lists (an allow for a listed name was ignored or failed every later update, depending on file order).
- Ctrl-C/TERM mid-install is undone at once; restored files are always loaded (`restart.pending`); a run killed after verification is not undone.
- Files are flushed before a rename (not tested: needs a power cut); future state times count as unknown.

### CI
- blocktop: tests also run on the Python version the image ships (read from the Dockerfile). The image moved to 3.15 while CI only tested 3.13.
- firewalla-huge-blocklists: new CI (ShellCheck, full suite with a real Unbound) and Dependabot.

### Not changed (noted)
- `test_move_delete_and_confirm` failed once in a full run (`ScreenStackError`): see §41.

## 41. List alerts, re-import, log guard (v2.4.0, 2026-12-22)
Branch `feat/alerts-reimport-log-guard`, stacked on §40.

- **List alerts:** `alerts._lists` reads the worker's `lm_status` snapshot: `lists_stale`, `lists_update`, `lists_env`, `lists_status`. "partial" alone is no alert (one failed download keeps the old copy). `NOTIFY_LISTS=off` turns them off; without `LIST_MANAGE` there is no snapshot, so none.
- **`blocktop reimport`:** parses the mirrors into temp tables beside the database (a month: 83 MB RSS, under the 256 MB limit) and adds the difference per (minute, name, zone, type, action), summed over clients, in one transaction. Additive instead of a rebuild because devices and clients exist only in the database. A tracked mirror counts up to its committed length; a second mirror of the same file (lost database) is recognised by its bytes. Runs under the pull lock.
- **Log guard:** a script for the Firewalla, installed by the user, not by blocktop. It uses blocktop's own part names, so they are imported later. Two rotations at once would make blocktop re-read a file, so it only acts on a log blocktop would have rotated long ago (over 48 h old, or over twice `REMOTE_MAX_MB`).
- **Shutdown race:** the flaky `test_move_delete_and_confirm`. Textual removes the screens before the app's timers stop; a refresh in between raised `ScreenStackError`. Refreshes now stop once the app is closing.

## 42. Boundary hardening, round 5 (both repos, 2026-12-23)
Branches `fix/boundary-hardening-5` here and in firewalla-huge-blocklists. Each finding was reproduced on the released code first (v2.4.1 / 3.2.7); every fix has a test that fails there.

### blocktop (v2.4.2)
- **Restored database destroys the mirrors (data loss):** at start, mirrors were cut back to the length in the database. After restoring an older one that deleted the only copy of blocks already gone from the Firewalla, which `reimport` is documented to restore. Fix: no cut (`_append_mirror` overwrites an uncommitted tail anyway); `reimport` reads all of a mirror whose Firewalla file is gone.
- **Alert "sent" but never delivered:** urllib follows a 301/302 with a GET, so a `NOTIFY_URL` redirected from http to https got a web page and counted as sent; the token went along to the new host. Fix: a redirect fails the alert and names the new server.
- **Block log deleted or renamed (data loss):** Unbound goes on writing to the file it has open. Pulls stayed "ok" with no blocks until Unbound restarted, and a file renamed by the log guard, not reopened yet, was drained and deleted under Unbound. Fix: `log_reopen` when the active log is missing; until it works no rotated file is final, and the rotation alert is raised. The log guard does the same.
- **Counted twice:** a file missing from one listing was closed, and read from 0 when it came back. Fix: same inode and same start continue at the old offset.
- **`LIST_ENV_FILE` ignored by updates:** edits went to that file, the update and the schedule used the script's default one, and the edits were shown as applied. Fix: `--env`.
- **Commented copy of a list:** with `# name|old url` above `name|new url`, edits changed the comment and reported success, and manage mode ended the TUI (duplicate row key). Fix: the active line wins, one row per name.
- **Edit saved, nothing pending:** a locked database right after the swap failed the job and dropped the in-flight marker. Fix: retry, and keep the marker until it is recorded. A finished update is no longer marked failed for the same reason.
- **Restart between list index and owner rebuild:** `zone_owner` stayed old until a list file changed again. Fix: `zone_owner_stale`, set in the same transaction.
- **Client log rotated twice around a poll of an empty file:** `.1` was skipped without a gap. Fix: `acl_done` remembers the last `.1` read.
- **Smaller:** "removed" for an allow written in another form; `status` stuck at "pulling" after a lock conflict; a heartbeat in the future counted as healthy; `meta_set` with several keys is one transaction.

### firewalla-huge-blocklists (update_dns.sh 3.2.8)
- **Missing `blocklists.env` (data loss):** a lost file or a typo in `--env` counted as a first run: the template was written and every other installed list and its cache removed, exit 0. Fix: stop if lists are installed.
- **`--install-cron` dropped `--env`**, which led to exactly that every night.
- **`OUTPUT_FILE` naming the user's own file** (allow, logging, DoT) replaced it. Fix: an invalid line, in `--validate` too.
- **Allowed parent:** allowing `example.com` also unblocked `evil.example.com` although a list names it (`DEDUPE=true` only).
- **Closed terminal:** HUP goes to the whole process group and killed curl (list failed) or systemctl (good update rolled back). Fix: ignored, which children inherit.
- **Crontab matching:** another job containing the name was deleted, a renamed script was added again each time and never removed, a commented-out entry was reported as the schedule.
- **dnsmasq lists:** only the first name of a line was used; `server=/x/#` (allow) and `server=/x/10.0.0.1` (forward) were blocked.
- **Cache URL marker** is renamed into place.

### Checked, no change
- Disk full while the lists are built: awk reports it and the run stops. CI and Dependabot exist in both repos.

## 43. Security review (Dec 24 2026, branch `fix/websocket-origin`, v2.4.3)
- **Cross-site websocket:** textual-serve accepts `/ws` from any page. Reproduced with `Origin: http://evil.example`: full screen received, input accepted. Fix: `blocktop/origin.py`, the page must be at the request's `Host` or `WEB_PUBLIC_URL`; no `Origin` (not a browser) is still accepted.
- **`NOTIFY_URL` in the startup summary:** the path is the credential. Fix: only the server is shown.
- **Actions** in the job that publishes the image were pinned by tag. Fix: by commit.
- **Not covered here:** DNS rebinding (the page then has the UI's own `Host`). Fixed in §45.

## 44. Zombie processes (Dec 25 2026, branch `fix/zombie-processes`, v2.4.4)
- **Reported:** 1,173 zombies under `blocktop supervise` on the server.
- **Which kind:** not blocktop's own children, all of which are waited for, also after a timeout, a kill or an exception. They are left by ssh: `ControlPersist` keeps a background process, which PID 1 of the container inherits. blocktop was PID 1 and only waits for what it started. Reproduced with a real sshd and the supervisor as PID 1 of a PID namespace: two `[ssh] <defunct>` per connection.
- **Fix:** `tini` as PID 1, in the image rather than as `RunInit=true`, so no Quadlet has to change. No `SIGCHLD`/`waitpid(-1)` in Python: either can take the exit status `subprocess` is waiting for.
- **Tests:** `tests/zombie_cycles.py` runs 96 commands (working, failing, timing out, interrupted) and counts what is left: under the image's init in `pytest`, with a control that has none, and in the finished image. Pull requests now build the image to run it; before, a Dockerfile change ran for the first time in a release.

## 45. DNS rebinding (Dec 28 2026, PR #70, v2.5.0)
- **Failure:** a website that points its own name at blocktop's LAN address passes the origin check of §43, because page and `Host` agree. It could read the history and, with `LIST_MANAGE_WEB=on`, change blocklists.
- **Fix:** every request on the web port must use an IP address, a private name, or a name from `WEB_ALLOWED_HOSTS` / `WEB_PUBLIC_URL`. Anything else gets 403, the JSON API and the metrics included.

## 46. Page limit (Dec 28 2026, branch `feat/session-limit`, v2.6.0)
- **Failure:** textual-serve starts one process per page without a limit. Past the container's 256 MB the kernel kills a process, and that can be the daemon.
- **Measured** with a 127 MB database: 36 MB for the web server and 50 MB per page, next to the daemon and supervisor. Three fit, so `WEB_MAX_SESSIONS` = 3.
- **Where:** `/ws` is the real limit. textual-serve covers the screen with "Session ended" when the websocket closes, so a refusal sent there would not be seen; `/` therefore answers 503 with a page that reloads itself.
- **Reloads** take the new page before the old process has ended, so both wait up to 3 s for a place. A page that vanished is dropped by textual-serve's heartbeat (15 s).
- `blocktop/sessions.py` is the same file as in nts-top.

### firewalla-huge-blocklists (branch `feat/uninstall-and-alerts`, script 3.3.0)

**`--uninstall`.** Removing everything took a page of manual steps, and a forgotten cron job brought the lists back at night.
- Order: lock, recover an interrupted run, **schedule first**, then the lists through the normal test / install / restart / verify / rollback path, then the script's own state. A stopped uninstall can then never be undone by the nightly run.
- Deletes only files it knows. Folders only when empty. `blocklists.env`, the alert settings, the log, the script and the user's own Unbound files stay, and are listed at the end.
- Asks first. Without a terminal it needs `--yes`. `--dry-run` shows what would go.

**Alerts from cron.** Without blocktop's `LIST_MANAGE=on` nobody learns that the nightly run fails.
- Settings in a file of their own, read line by line and never executed: `blocklists.env` treats other lines as errors, and cron keeps no environment.
- Only scheduled runs (`--quiet`) send. Someone who runs it by hand sees the result.
- Same keys, JSON and "resolved" messages as blocktop. Sent at the very end, after any undo, so the message says how the box was left.
- URL and token go to curl through stdin, not the command line, which every user on the box can read.
- A problem with the alerts never changes the result of the update.

## 48. Hours view and alerts per device (Dec 30 2026, branch `feat/heatmap-and-device-alerts`, v2.7.0)
- **Hours view:** a row per local day, a column per hour. Counted per quarter of an hour, because some time zones are not whole hours off UTC. The brightest shade is the 95th percentile, or one burst would flatten everything else. Read once per pull: it scans up to 31 days of `hits`.
- **What is unusual for a device?** Compared with its own busiest hour of the last 7 days, not with an average: a TV that is only used in the evening would exceed its average every evening. No exceptions list needed, because a noisy device raises its own bar.
- **Watched lists** look at every list that has the zone, not only at the one Unbound credits.
- **Events, not conditions:** no "resolved", and at most one per device, kind and cooldown.
- Several Firewallas: considered and dropped, there is no second one to use it with.

## 50. Several Firewallas (Dec 31 2026, branch `feat/multiple-firewallas`, v2.8.0)
Reverses the last line of §48: asked for after all.
- **One database and one daemon process per Firewalla.** Nearly everything in the schema (`meta`, `files`, `lists`, `zone_owner`, `clients`, `alerts_sent`, `manage_jobs`) belongs to one box. Adding `source` to every key would mean a migration of a month of history and a change to every query. Separate files need neither, and a box that is off, slow or failing cannot hold up the other.
- **Config:** `FW_*` stays the first box. `FW2_HOST` … `FW9_HOST` add more; `FW2_<NAME>` overrides a setting that belongs to a box (SSH, paths, clients, list management), everything else is shared. The number names the folder (`db/fw2/`, `logs/fw2/`), so it must not change later. A shared setting with a prefix, a missing host, the same host twice (two daemons would rotate each other's log) and the same name twice stop startup.
- **`load()` still returns one `Config`**, with the rest in `others`: with one Firewalla nothing changes, paths, argv, API, metric labels and log lines included.
- **UI:** `w` shows the next Firewalla. The header warns when another one is stale or failing. View, filter and grouping stay. `w` only on the main screen: the screens on top hold a reader of their own.
- **API / metrics:** `/api/summary?fw=2`; label `firewalla` on every metric, only with several.
- **Not included:** a combined view. The counts would add up, but block %, list credit, trends and drill-down differ per box.
- **Measured** (real supervisor, two simulated boxes, each 32 MB of log and a list of 500,000 zones): a daemon peaks at about 235 MB in that first pull and holds about 110 MB afterwards. Two first pulls at once do not fit in the 256 MB of the example files, so the docs ask for 256 MB more per further Firewalla.
- **firewalla-huge-blocklists:** runs per box and needs nothing to work with several. One gap: its own alerts all said "Firewalla: …", whichever box sent them. `NOTIFY_NAME` in script 3.5.0.
