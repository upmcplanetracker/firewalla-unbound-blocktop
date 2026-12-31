# Configuration

Everything is set with environment variables (`.env` for compose, `~/.config/blocktop/blocktop.env` for the Quadlet). Any variable can instead be given as `<NAME>_FILE=/path`, in which case the file's contents are used. That keeps values out of `inspect` output. Put comments on a line of their own: Podman takes everything after the `=` as the value, a `# comment` too.

On/off settings accept `on`/`off`, `true`/`false`, `yes`/`no`, `y`/`n`, `1`/`0` and `enable`/`disable` (`enabled`/`disabled`), in any case. The same off words also turn off `LOOKUP_URL`, `HEARTBEAT_MINUTES` and `DEDUP_SECONDS`.

All values are checked at startup. Bad config stops the container with exit code 2 and a list of every problem; values are never printed. Run `blocktop check-config` to test a config without starting anything.

## Firewalla / SSH

| Variable | Default | Notes |
|---|---|---|
| `FW_HOST` | *(required)* | Firewalla LAN IP or hostname |
| `FW_NAME` | `Firewalla` | Label shown in the header as `name (FW_HOST)`. Up to 32 of letters, digits, spaces and `. _ ' ( ) -` |
| `FW_PORT` | `22` | |
| `FW_USER` | `pi` | |
| `FW_SSH_KEY` | `/run/secrets/fw_ssh_key` | Private key inside the container; must be mode 600 |
| `FW_KNOWN_HOSTS` | `/run/secrets/fw_known_hosts` | Pinned host key. `StrictHostKeyChecking=yes`: a changed key fails the pull |
| `FW_LOG_DIR` | `/log/blocktop` | Folder holding Unbound's block log on the Firewalla |
| `FW_LOG_NAME` | `blocks.log` | Active log file name |
| `FW_UNBOUND_DIR` | `/home/pi/.firewalla/run/unbound` | Firewalla's bundled Unbound (used for `unbound-control log_reopen`) |
| `SOURCE_NAME` | `firewalla` | Label stored with every hit |
| `SSH_CONNECT_TIMEOUT` | `10` | Seconds |

## Several Firewallas

`FW_HOST` is the first one. Add up to eight more with `FW2_HOST` to `FW9_HOST`:

```bash
FW_HOST=192.168.1.1
FW_NAME=Home
FW2_HOST=192.168.2.1
FW2_NAME=Office
```

1. Prepare each Firewalla as in [Firewalla side](FIREWALLA.md#one-time-setup-you-apply-it), and authorize the SSH key on it.
2. Add its host key to the same known-hosts file: `ssh-keyscan -t ed25519 192.168.2.1 >> known_hosts` (verify it!).
3. **Raise the container's memory limit by 256 MB for each further Firewalla**, e.g. `--memory=512m` (Quadlet) or `mem_limit: 512m` (compose) for two. Every Firewalla has a daemon of its own. In a test, one needed 235 MB during a large first pull and 110 MB afterwards. From four Firewallas on, also raise the size of the `/tmp` tmpfs (16 MB for each).
4. Restart, and check with `blocktop check-config`: it lists every Firewalla.

`w` shows the next one in the same view. The header warns when one that is not on screen is stale or failing. `r`, Live, exports and list management act on the one on screen. There is no combined view.

All settings are shared, except these. One that is not set is taken from the first Firewalla, but the host is required and the name is `Firewalla 2` and so on:

| For the second Firewalla | Overrides |
|---|---|
| `FW2_HOST`, `FW2_NAME`, `FW2_PORT`, `FW2_USER`, `FW2_SSH_KEY`, `FW2_KNOWN_HOSTS`, `FW2_LOG_DIR`, `FW2_LOG_NAME`, `FW2_UNBOUND_DIR` | the `FW_` setting of the same name |
| `FW2_ALLOW_FILE`, `FW2_LIST_DIR`, `FW2_LIST_PATTERN`, `FW2_LIST_MANAGE`, `FW2_LIST_SCRIPT`, `FW2_LIST_ENV_FILE` | `ALLOW_FILE`, `LIST_DIR`, … |
| `FW2_CLIENTS`, `FW2_ACL_LOG`, `FW2_CLIENT_NAMES`, `FW2_CLIENT_NETWORKS`, `FW2_NOTIFY_CLIENTS`, `FW2_NOTIFY_CLIENT_LISTS` | `CLIENTS`, `ACL_LOG`, … |

`_FILE` works here too (`FW2_CLIENT_NAMES_FILE`). Any other `FW2_` variable, the same host twice, or the same name twice stops startup.

- **Data:** the first Firewalla keeps its files where they are. The others get a folder named after their number: `fw2/` in the database folder and in `LOG_DIR`. Don't change a number later, or that Firewalla starts with an empty history. Removing its settings leaves its folders; delete them yourself.
- **Commands:** `blocktop --fw 2` opens the TUI on the second one. `forget-clients` and `reimport` do all of them, or one with `--fw 2`.
- **API, metrics, alerts:** `/api/summary?fw=2`; a `firewalla` label on every metric; the name in the title of every alert.
- **Healthcheck:** fails when the daemon of any Firewalla is stuck. A Firewalla that can't be reached doesn't count: its pulls fail, and the others go on.

## Running without a container

Needs Python 3.13+ and the OpenSSH client (`ssh`) on the host. Tested with a plain venv.

```bash
git clone https://github.com/upmcplanetracker/firewalla-unbound-blocktop && cd firewalla-unbound-blocktop
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.txt   # pinned, hash-checked dependencies
pip install --no-deps .                            # installs the `blocktop` command
cp .env.example .env
```

Edit `.env`: set `FW_HOST` and `TZ`, and replace the container paths with real ones, for example:

```bash
FW_SSH_KEY=/home/you/.ssh/firewalla_blocktop
FW_KNOWN_HOSTS=/home/you/.ssh/known_hosts
LOG_DIR=/home/you/blocktop/logs
DB_PATH=/home/you/blocktop/db/blocktop.db
```

blocktop reads only environment variables (there is no `.env` loader), so load the file in every shell that runs it:

```bash
set -a; . ./.env; set +a
blocktop check-config      # prints "configuration OK" or what is wrong
blocktop daemon            # terminal 1: pulls and ingests (Ctrl+C stops it)
blocktop                   # terminal 2: the TUI (same env loaded)
```

`python -m blocktop <command>` does the same as `blocktop <command>`. `blocktop supervise` runs the daemon and, with `WEB_ENABLED=true`, the web UI together and restarts them if they crash; that is what the container runs. Use it instead of `blocktop daemon` when you want the browser UI too. The TUI only reads the database, so it works while the daemon runs elsewhere on the same files. The SSH key and known-hosts file are set up as in the [Quick start](../README.md#quick-start); `chmod 600` the key (ssh refuses one that others can read). Sourcing `.env` is shell syntax, so put values that contain spaces in quotes.

## Pulling

| Variable | Default | Notes |
|---|---|---|
| `PULL_INTERVAL_MINUTES` | `60` | Scheduled pull interval (5–1440) |
| `HEARTBEAT_MINUTES` | `15` | How often the daemon logs the next scheduled pull and minutes left; skipped within a minute of a pull (`0` or `off` = off). With `CLIENTS=on` the same line also says when the client log was last read, its status, and when the next read is due |
| `PULL_TIMEOUT_SECONDS` | `300` | Hard limit for one pull and for each SSH command. The healthcheck stays green during a long pull, list index or `VACUUM`, but fails once one daemon loop has run longer than 3× this |
| `PULL_MAX_RETRIES` | `3` | Retries per scheduled pull. Auth and host-key failures are never retried |
| `PULL_BACKOFF_BASE` | `5` | Retry wait is `base × 2^attempt` plus random jitter (seconds) |
| `PULL_STARTUP_DELAY` | `10` | Seconds before the first pull |
| `PULL_CHUNK_MB` | `16` | Largest read per SSH command (1–32: each chunk is staged in the container's 64 MB `/tmp` and held in memory a few times over) |
| `BREAKER_THRESHOLD` | `5` | Failures in a row before the circuit breaker opens |
| `BREAKER_COOLDOWN_MINUTES` | `60` | While the breaker is open, scheduled and follow pulls wait; `r` (pull now) still tries |

## Query stats and allow helper

| Variable | Default | Notes |
|---|---|---|
| `QSTATS_ENABLED` | `true` | Sample `unbound-control stats_noreset` on every pull for the block % and query rate. A failure is shown in Health and never fails the pull |
| `ALLOW_FILE` | `/home/pi/.firewalla/config/unbound_local/00-blocktop-allow.conf` | Path used in the drill-down's persistent allow command. A file of its own in `unbound_local/`. Without update_dns.sh 3.2.7+ it must sort after your blocklists |
| `ALLOW_LIST_ENABLED` | `true` | Read `ALLOW_FILE` on every pull (first 64 KiB, read-only) and list its allows in Health. A missing file means nothing is allowed |

## Blocklists

Which list blocked each domain. Built for [firewalla-huge-blocklists](https://github.com/upmcplanetracker/firewalla-huge-blocklists) output; works with any Unbound `local-zone` files. How it works and how the two repos fit together: [BLOCKLISTS.md](BLOCKLISTS.md).

| Variable | Default | Notes |
|---|---|---|
| `LISTS_ENABLED` | `true` | Read and index the list files on each pull (only files whose mtime/size changed are copied). A failure shows in Health and never fails the pull |
| `LIST_DIR` | `/home/pi/.firewalla/config/unbound_local` | Folder with the list files (update_dns.sh writes here) |
| `LIST_PATTERN` | `*.conf` | `find -name` pattern. Dot files are always skipped; files without block zones are ignored |
| `LIST_MAX_MB` | `256` | Larger files are skipped and reported |
| `LISTS_UNLISTED_MIN_PCT` | `1` | The `(unlisted)` row shows in the Lists view only when it is at least this % of a window's blocks (0 = whenever it has any) |
| `LIST_MANAGE` | `off` | Add, edit, enable, reorder and update lists from the Lists view through `update_dns.sh` on the Firewalla (`update_dns.sh` v3.2.0 or newer, `sudo -n`). The daemon then also checks the script's status every 5 min. See [Managing lists](BLOCKLISTS.md#managing-lists-from-blocktop-v200) |
| `LIST_MANAGE_WEB` | `off` | Also allow management in the web UI (no login: use an authenticating proxy) |
| `LIST_SCRIPT` | `/home/pi/update_dns.sh` | Where the script is on the Firewalla |
| `LIST_ENV_FILE` | `/home/pi/.firewalla/config/blocklists.env` | The list definitions file |
| `LIST_UPDATE_TIMEOUT` | `900` | Seconds blocktop waits for one update run (`60`–`21600`); a normal update takes a few minutes. After that blocktop stops waiting (also while the run is still printing), but the run keeps going on the Firewalla and still logs to `/var/log/unbound_update.log` to the end: the job says so, and the Lists status shows when it finishes |
| `LIST_ENV_BACKUPS` | `10` | `blocklists.env.bak.<epoch>` copies kept (`1`–`100`) |

## Clients

Which device each block came from. Off by default. Unbound only sees Firewalla's dnsmasq (`127.0.0.1`). With `CLIENTS=on`, blocktop also reads Firewalla's own dnsmasq ACL log (read-only: `stat` + `dd`, nothing is changed on the Firewalla). That log has the device's MAC and IP for every query dnsmasq passes to Unbound, with the same epoch second as the Unbound block line. A block is matched to the ACL line for the same domain in the same second (±1 second only if there is none).

| Variable | Default | Notes |
|---|---|---|
| `CLIENTS` | `off` | `on` reads the ACL log and stores per-device block counts (see Privacy below) |
| `CLIENT_PULL_MINUTES` | `10` | 1–20. How often the ACL log is read between Unbound pulls; it is also read right before every pull. Firewalla rotates it by size (about 270 KB, every 15 to 30 minutes normally, much faster during a burst of queries), so a shorter interval narrows the window in which a burst can rotate lines away unread |
| `ACL_LOG` | `/alog/dnsmasq-acl.log` | The ACL log on the Firewalla (`.1` next to it is read after a rotation; the gzipped `.N.gz` files are read only to close a gap) |
| `CLIENT_NAMES` | (none) | `mac=name` entries, separated by commas or newlines; `#` lines are comments. MACs are case-insensitive, `:` or `-`. Names: 1–32 of `A-Z a-z 0-9 space . _ ' ( ) -`. A bad or duplicate entry stops startup with its entry number (never its value). `CLIENT_NAMES_FILE` reads them from a file. Always wins over Firewalla's names |
| `CLIENT_NAMES_FIREWALLA` | `on` | Read device names from Firewalla's own device list (Redis `host:mac:<MAC>`, read-only `HMGET`) with every client-log read, so a rename in the Firewalla app shows up within `CLIENT_PULL_MINUTES`. A failure shows in Health and never fails the pull |
| `CLIENT_NETWORKS` | (none) | `label=cidr` entries, e.g. `LAN=192.168.1.0/24,IoT=192.168.20.0/24,VPN=10.89.5.0/24`. Labels each client by its newest IP; the first match wins |

What the Clients view shows:

- The device's name, first match wins: `CLIENT_NAMES`; the name you gave it in the Firewalla app; Firewalla's `<host>.lan` name (its local-domain suffix, `lan` unless you changed it); its DHCP hostname; the name Firewalla learned from Bonjour (`bname` / `bonjourName`); the MAC. The Bonjour name is the last resort because it can be wrong, e.g. a host sharing a printer shows as "Generic PCL Laser Printer"; any other name wins over it. Long names wrap.
- Enter on a client, or a click on a client name in a domain's drill-down: every name it has, MAC, IPv4, IPv6 and network, per-window counts and top blocked domains.
- **several clients**: two or more devices asked for the same name in the same second (a device one second off no longer counts when another asked in that exact second).
- **this Firewalla**: the Firewalla's own lookups. dnsmasq logs them without a MAC (`ff:ff:ff:ff:ff:ff`); blocktop recognises its addresses (`ip -o addr show`, read-only).
- **An IP instead of a name**: dnsmasq logged the query without a MAC (often a phone's temporary IPv6 address). blocktop first asks Firewalla's device list which device has that address (`CLIENT_NAMES_FIREWALLA=on`) and shows that device; only if Firewalla doesn't know it either is the bare address shown. Name the network with `CLIENT_NETWORKS`.
- **unknown client**: no ACL line matched. Usually a gap: the lines were rotated away before blocktop read them (Health counts gaps). Firewalla rotates the ACL log by copying it to `.1` and emptying it in place; blocktop reads the rest from `.1` (before v1.2.5 those lines were lost, which made many blocks unknown). A burst of queries can rotate the file more than once between two reads; blocktop then reads the lines back from the gzipped `.2.gz`, `.3.gz`, … files (`zcat`, read-only) if they reach back to its last read, and only counts a gap when they do not. A lower `CLIENT_PULL_MINUTES` makes that rarer. It can also mean the ACL log could not be read.
- **before client tracking**: blocks from before the first ACL line blocktop read.
- An IP: a device that queried Unbound directly, not through dnsmasq.

**Counts are blocks that reached Unbound, not every attempt.** A repeat query that dnsmasq answers from its cache (your lists answer with a 1-hour TTL) is in neither log. So a device shows roughly one block per domain per TTL, the same as the rest of blocktop.

**Privacy:** this records which device was blocked from which domain, for `DAYS_KEEP_DATA`. Raw ACL rows are kept only until they are matched: 3 hours past the start of the last successful pull, never more than 2 days (so rare or failing pulls don't leave blocks as **unknown client**). `blocktop forget-clients` deletes every stored client at once (MACs, IPs, per-device counts) and keeps the totals; turning `CLIENTS` off stops collecting, and old client rows then age out.

Check that the SSH user can read the log, on the Firewalla: `tail -n1 /alog/dnsmasq-acl.log` (no sudo).

## Alerts

Off until `NOTIFY_URL` is set. Checked once a minute from the daemon's own status; nothing extra contacts the Firewalla.

| Variable | Default | Notes |
|---|---|---|
| `NOTIFY_URL` | _(empty)_ | ntfy topic URL (`https://ntfy.sh/my-topic`, or your own server) or a webhook URL. `http(s)://` only. The startup summary shows only the server, as the path works like a password |
| `NOTIFY_KIND` | `ntfy` | `ntfy` (text POST with `Title`/`Priority`/`Tags`) or `webhook` (JSON `{key, title, message, state, source}`, with several Firewallas also `firewalla`: the same `key` can then come from each of them) |
| `NOTIFY_TOKEN` | _(empty)_ | Sent as `Authorization: Bearer …`. Masked in the startup summary; prefer `NOTIFY_TOKEN_FILE` |
| `NOTIFY_STALE_HOURS` | `3` | Alert when no pull has succeeded for this long (counted from daemon start if it never succeeded) |
| `NOTIFY_COOLDOWN_HOURS` | `6` | Re-send an alert that is still active at most this often |
| `NOTIFY_CLIENTS` | `off` | Also alert per device. Needs `CLIENTS=on`. See [Alerts per device](#alerts-per-device) |
| `NOTIFY_CLIENT_MIN` | `300` | Blocks in an hour below which a device is never reported as unusually busy (10-1000000) |
| `NOTIFY_CLIENT_LISTS` | _(empty)_ | Blocklists to watch, comma separated, by the name in the Lists view or the file name: a device blocked from a domain on one of them is reported, e.g. `hagezi_tif` |
| `NOTIFY_LISTS` | `true` | Also alert on blocklist problems. Needs `LIST_MANAGE=on`, which is what reads `update_dns.sh`'s status |

Conditions: `stale`, `breaker` (circuit breaker open), `rotation` (checksum mismatch, `log_reopen` failed, or an interrupted rotation that could not be undone), `disk` (`MIN_FREE_MB` reached). Each sends once, reminds after the cooldown while still active, and sends one "resolved" message when it clears. A failed send is retried a minute later.

With `LIST_MANAGE=on` also:

| Key | When |
|---|---|
| `lists_stale` | A list has had no successful update for longer than the script's `STALE_DAYS` (8) |
| `lists_update` | The last run failed its config test, was rolled back, or was interrupted while installing |
| `lists_env` | `blocklists.env` has lines the script skips |
| `lists_status` | The script has not answered for `NOTIFY_STALE_HOURS` |

`NOTIFY_URL` must be the final address: a redirect (http to https) is not followed and the log says where it points.

`update_dns.sh` 3.3.0 and newer can send the first three itself, straight from the Firewalla after its nightly run. If you turn that on, set `NOTIFY_LISTS=off` here so you don't get them twice. With several Firewallas, also give each a `NOTIFY_NAME` there (3.5.0 and newer), so its messages say which one it is.

### Alerts per device

With `CLIENTS=on` and `NOTIFY_CLIENTS=on`, checked after every pull:

- **Unusually busy** (`client_busy:<MAC>`): a device had at least `NOTIFY_CLIENT_MIN` blocks in an hour, and at least twice as many as in its busiest hour of the 7 days before. That is often an app that keeps retrying, or something new on the device. A device needs a day of history first.
- **On a list you watch** (`client_list:<MAC>`): a device asked for a domain on one of `NOTIFY_CLIENT_LISTS`, even once. Meant for threat lists; on an ad list, every device would do it. It counts whether or not Unbound credits that list with the block. A list that `update_dns.sh` writes with `DEDUPE=true` leaves out what an earlier list already has, so put threat lists first in `blocklists.env`.

Each comes at most once per device and `NOTIFY_COOLDOWN_HOURS`, and there is no "resolved" message. The Health view shows whether they are on, and names a watched list that doesn't exist.

The message names the device and the domains. On a public server like ntfy.sh, anyone who knows the topic can read it.

One failed download is not an alert: the list keeps its previous version, and `lists_stale` follows if it goes on.

## Re-importing from the raw logs

`LOG_DIR` holds exact copies of the block log for `DAYS_KEEP_DATA`. If the database was lost, restored from an old backup, or is missing blocks, add what it lacks:

```bash
podman exec blocktop blocktop reimport --dry-run   # only says how many
podman exec blocktop blocktop reimport
```

It only ever adds, and running it again adds nothing. With a new or restored database, let one pull finish first. A month of logs (265 MB) took about 30 seconds in a test; pulls wait meanwhile. Re-imported blocks have no device (**unknown client**), and the live view is not refilled. Leave `DEDUP_SECONDS` as it was when the blocks were stored.

## Log handling on the Firewalla

| Variable | Default | Notes |
|---|---|---|
| `REMOTE_DELETE` | `true` | Rotate, verify and delete the log on the Firewalla. `false` = only read, never write; the local mirror of the active log is then kept for as long as that file exists on the Firewalla |
| `REMOTE_ROTATE_HOURS` | `24` | How often to rotate |
| `REMOTE_MAX_MB` | `100` | Rotate early if the active log gets bigger than this |

## Storage and retention

| Variable | Default | Notes |
|---|---|---|
| `LOG_DIR` | `/data/logs` | Local raw mirror (mount `~/firewalla-logs` here) |
| `DB_PATH` | `/data/db/blocktop.db` | SQLite database (WAL mode, file mode 600) |
| `DAYS_KEEP_DATA` | `30` | 1–365. Database rows and mirror files older than this are pruned daily. Dashboard windows longer than this are hidden. Block lines already older than this when pulled are skipped and counted in the pull's warnings (Health); so are lines more than a day ahead of this host's clock |
| `MIN_FREE_MB` | `500` | Pulls stop while the mirror volume or the database volume has less free space than this |
| `BACKFILL_ON_FIRST_RUN` | `true` | On the first run, ingest everything already on the Firewalla (still limited by retention). `false` skips only what is in the log at the very first pull; a log file that appears later is always read from the start |

## Parsing

| Variable | Default | Notes |
|---|---|---|
| `DEDUP_SECONDS` | `1` | Firewalla's dnsmasq sends each query to Unbound twice, so every block is logged twice. Repeats of the same name and type from the same client within this many seconds count once (with `CLIENTS=on`, the device is matched first, so two devices are never merged). `0` or `off` turns this off |
| `BLOCK_ACTIONS` | `always_null,always_nxdomain,always_refuse,always_deny,refuse,deny,inform_deny` | Which local-zone actions count as a block. Others, such as `redirect` for split DNS, are ignored |

## Live window

| Variable | Default | Notes |
|---|---|---|
| `LIVE_WINDOW_MINUTES` | `5` | |
| `LIVE_POLL_SECONDS` | `10` | Follow-mode pull interval (minimum 5). Follow starts when the Live window opens |
| `LIVE_FOLLOW_MAX_MINUTES` | `15` | Follow mode turns itself off after this, so it can't keep hitting the Firewalla |

## UI

| Variable | Default | Notes |
|---|---|---|
| `TZ` | `UTC` | Time zone for display and log timestamps. Storage is always UTC |
| `TOP_N` | `20` | |
| `LOOKUP_URL` | `https://www.talosintelligence.com/reputation_center/lookup?search={domain}` | Reputation lookup for `o` and the drill-down links. Any `http(s)` URL with `{domain}`, e.g. `https://www.virustotal.com/gui/domain/{domain}`; `off` (or any off word, or `none`) disables |
| `NEW_WINDOW_HOURS` | `24` | New view: domains first blocked within this many hours (1–168) |
| `WEEK_MODE` | `rolling` | `calendar` = this week, starting Monday 00:00 local time |
| `UI_REFRESH_SECONDS` | `5` | The UI only reads the database; it never contacts the Firewalla |
| `WEB_ENABLED` | `false` | Serve the TUI over HTTP (textual-serve) |
| `WEB_BIND` | `localhost:8080` | `host:port`. `*` = all interfaces on IPv4 **and** IPv6 (one socket per family), `localhost` = `127.0.0.1` + `::1`, or a single IPv4/IPv6 literal. In a container use `*:8080` and limit exposure with `PublishPort` / `ports` (publish `127.0.0.1` and `[::1]`). A family the container can't bind (IPv6 off) is skipped with a warning; a single explicit address that fails stops startup. No built-in login: put an authenticating reverse proxy in front if you expose it |
| `METRICS_ENABLED` | follows `API_ENABLED` | With `WEB_ENABLED=true`, also serve Prometheus `GET /metrics` on the web port (same exposure, no login). See [Prometheus metrics](#prometheus-metrics) |
| `API_ENABLED` | `true` | With `WEB_ENABLED=true`, also serve `GET /api/summary` on the web port (same exposure, no login). See [JSON API](#json-api) |
| `WEB_PUBLIC_URL` | _(empty)_ | Only for a fixed external URL (e.g. `https://blocktop.example` behind a TLS proxy). Normally unset: the page builds its websocket URL from the address the browser used (`X-Forwarded-Proto` honoured) |
| `WEB_ALLOWED_HOSTS` | _(empty)_ | Other names the web port may be reached by, comma separated: `blocktop.example.org`, `*.example.org`. Always allowed: IP addresses, names without a dot, private endings (`.lan`, `.local`, `.home.arpa`, `.internal`, `.home`, `.corp`, `.localdomain`, `.localhost`) and the name in `WEB_PUBLIC_URL`. `*` turns the check off |
| `WEB_MAX_SESSIONS` | `3` | Browser pages that may be open at once, 1-50. Each is a process of its own of about 50 MB (measured with a month of history), next to the daemon in the same container, so three fit in the 256 MB of the example files; raise both together. One page more shows a notice that tries again every 5 seconds. The terminal UI, the JSON API and the metrics are not limited |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |

## Keys

The header's `next:` is the next scheduled pull with a countdown, e.g. `next: 11:00 (12 m)`; on another day it says `tomorrow 00:15 (45 m)` or `Dec 19 04:00 (42 h 0 m)`, and `(due)` once it is overdue. A key shown in the footer lights up for a moment when you press it. Toggles stay lit while they are on: **Pause** (the header also shows `⏸ PAUSED`), **Group** (grouped by site, the default) and **Expand** (every site expanded; only while grouped).

| Key | Action |
|---|---|
| `1` … `7` | Domains · Clients (blocks per device, `CLIENTS=on`) · TLDs · Health · New (first blocked in the last `NEW_WINDOW_HOURS`) · Lists (blocks per blocklist) · Hours (heatmap: a row per day, a column per hour) |
| `Tab` | Next column of the view (last hour, 24 h, 7 d, 30 d) |
| `o` | Look up the highlighted site or domain (`LOOKUP_URL`, default Cisco Talos). Web UI: opens a new tab. Terminal: copies the link (OSC 52) and shows it, since the container has no browser. Off in the TLDs view |
| Drill-down: links / `o` | One clickable lookup link per level (`a.b.nytimes.com` · `b.nytimes.com` · `nytimes.com`); `o` opens the full name |
| `t` | Blocklist tag on each domain in the flat Domains view (`g`) |
| `r` | Pull latest blocks now; stays on the current view and refreshes when the pull finishes. Extra presses are ignored while it is pending (and for 5 s) |
| `L` | Open the Live window (last 5 minutes); pulls at once and follows. `f` stops or restarts, `r` pulls now |
| `/` | Filter by domain substring; the footer shows `esc Back`, which closes and clears it |
| `^k` | Show / hide the keys panel on the right (lit while shown); same as command palette → Keys |
| `^f` | Maximize the focused panel / restore it (lit while maximized; `esc Back` also restores). Not `^m`: terminals send Ctrl+M as Enter |
| `^p` | Command palette (Theme, Keys, Maximize/Minimize). Quit is `q`; Screenshot is removed (it doesn't work in the container) |
| Trend marks (legend under the columns; `?` explains every symbol) | Next to each count: `▲` at least 25% more than the previous period of the same length, `▼` at least 20% fewer, `★` none before. Shown only once the database holds that whole previous period |
| `x` | Expand / collapse every site into a subdomain tree (default: collapsed to the registrable site, e.g. `doubleclick.net`) |
| `g` | Group by site / flat list of full domains |
| `Enter` | On a site row: expand or collapse it. On a domain row: drill down: per-window counts, 24 h hourly sparkline, matching blocklist zone, query types, clients (`CLIENTS=on`), allow commands. On a client row: name, MAC, IPs, network, per-window counts, its last 7 days by hour and its top blocked domains (Enter on one drills down). On an hour in the Hours view: its devices (`CLIENTS=on`) and top domains |
| Drill-down: `a` | Copy the allow commands (OSC 52). See [Allowing a domain](FIREWALLA.md#allowing-a-domain) |
| `w` | Next Firewalla, same view and filter (only with [several](#several-firewallas)) |
| `p` / `e` / `?` / `q` | Pause · export CSV+JSON of Domains/Clients/TLDs/New/Lists/Hours to `/data/db/exports` (`blocktop-<view>-<local time><UTC offset>`, so the repeated hour when DST ends never reuses a name) · help · quit |
| Live window: `f` / `/` / `Esc` | Follow off / on · filter · back |
| Drill-down, client and help screens: `Esc` (or `q`) | Exit, back to the screen underneath (shown as `esc Exit` in the footer) |

### Hours view

Blocks per hour, in your time zone, for up to 31 days (no more than `DAYS_KEEP_DATA`). The first row is the average per hour of the day. From 164 columns on, each cell also shows the count; narrower terminals show only shades.

- The brightest shade starts at the 95th percentile, so one burst doesn't make every other hour look alike.
- `·` means no data: before the history starts, or still to come.
- `/` filters by domain, as everywhere: which hours does a site show up in?
- When summer time ends, the repeated hour is counted into one cell; when it starts, the skipped hour stays empty.

## Web UI on your LAN

Off by default. The UI has **no login**: anyone who can reach the port sees your block history.

1. In the env file: `WEB_ENABLED=true`, `WEB_BIND=*:8080` (all interfaces, IPv4 and IPv6, inside the container).
2. Publish the port on the host:
   - Quadlet: `PublishPort=8080:8080` in `blocktop.container`
   - Compose: `ports: ["8080:8080"]`
3. Restart, check `podman logs blocktop` for `IPv4: http://0.0.0.0:8080 listening`, then open `http://<host-ip>:8080`.
4. Firewall (if enabled): `sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp`.

Loopback only: publish `127.0.0.1:8080:8080` and `[::1]:8080:8080` instead (the default examples). Behind a reverse proxy with authentication, also set `WEB_PUBLIC_URL=https://blocktop.example`.

Only the UI's own page may connect to it, so another website open in your browser cannot. If the page stays blank and the log says `refused a connection from the page …`, open the UI at the address the log names, or set `WEB_PUBLIC_URL` to the one you use.

If the page says it was opened under a name it does not know, add that name to `WEB_ALLOWED_HOSTS`. The check covers the JSON API and the metrics too, and stops DNS rebinding: a website that points its own name at this host, so that your browser takes blocktop for a part of that site.

## JSON API

`GET /api/summary?top=N` (top-N per window, default 5, capped at `TOP_N`), served with the web UI. Read-only. Flat keys for dashboards: `status`, `stale`, `last_success`, `next_pull`, `newest_event`, `blocked_<window>`, `block_pct_<window>` (`null` until there are two query-stat samples), `new_domains`, `new_window_hours`, `generated`, `version`; plus `windows[]` (`key`, `title`, `since`, `blocked`, `block_pct`, `top[]`, `lists[]` with `name`/`file`/`removed`/`blocked`/`share_pct`, and with `CLIENTS=on` `clients[]` with `client`/`name`/`count`) and `query_stats`. Windows hidden by `DAYS_KEEP_DATA` are left out.

With [several Firewallas](#several-firewallas) this is the first one; `?fw=2` returns the second. Two more keys: `firewalla` (its name) and `firewallas[]` (`fw`, `name`, `status`, `stale`, `last_success` of each).

gethomepage `customapi` example:

```yaml
- blocktop:
    href: http://pihole1.lan:8083
    widget:
      type: customapi
      url: http://pihole1.lan:8083/api/summary
      refreshInterval: 60000
      mappings:
        - { field: blocked_24h, label: Blocked 24h, format: number }
        - { field: block_pct_24h, label: Blocked, format: percent }
        - { field: new_domains, label: New, format: number }
```

## Prometheus metrics

`GET /metrics` on the web port (`METRICS_ENABLED`, default follows `API_ENABLED`; needs `WEB_ENABLED=true`). Aggregates only: no domains, clients or addresses, and the only labels are `window` and list names, so the series count is bounded by your number of lists. With [several Firewallas](#several-firewallas) every metric also has the label `firewalla` with the name. The body is cached for 15 s, so scraping more often costs nothing extra. Like the JSON API it has no login; keep the port on the LAN or behind your authenticating proxy.

```yaml
scrape_configs:
  - job_name: blocktop
    scrape_interval: 30s
    static_configs:
      - targets: ["pihole1.lan:8083"]
```

| Metric | Meaning |
|---|---|
| `blocktop_blocks{window}` | Blocked queries in the window (`1h`, `24h`, `7d`, `30d`; windows hidden by `DAYS_KEEP_DATA` are left out) |
| `blocktop_block_ratio{window}` | Blocked share of all Unbound queries (0 to 1) |
| `blocktop_list_blocks{window,list}` | Blocks credited to a list (`(unlisted)` is a list name here too) |
| `blocktop_list_zones{list}`, `blocktop_list_updated_timestamp_seconds{list}` | Size and file time of each list |
| `blocktop_duplicate_zones` | Zones in more than one list |
| `blocktop_queries_per_minute`, `blocktop_cache_hit_ratio` | Unbound query stats |
| `blocktop_pull_stale`, `blocktop_pull_failures`, `blocktop_pull_last_success_timestamp_seconds`, `blocktop_pull_last_attempt_timestamp_seconds`, `blocktop_newest_event_timestamp_seconds` | Daemon freshness |
| `blocktop_lists_last_run_ok`, `blocktop_lists_last_run_timestamp_seconds`, `blocktop_lists_running`, `blocktop_lists_pending_install`, `blocktop_lists_rolled_back`, `blocktop_lists_env_errors`, `blocktop_lists_schedule_enabled`, `blocktop_lists_edits_pending` | `update_dns.sh` state (from the daemon's last status snapshot; missing until list management has read it) |
| `blocktop_up`, `blocktop_build_info{version}` | Database readable; version |

Example alerts:

```yaml
groups:
  - name: blocktop
    rules:
      - alert: BlocktopPullStale
        expr: blocktop_pull_stale == 1
        for: 10m
        annotations: { summary: "blocktop has not pulled from the Firewalla recently" }
      - alert: BlocklistUpdateFailing
        expr: blocktop_lists_last_run_ok == 0
        for: 5m
        annotations: { summary: "update_dns.sh's last run did not succeed" }
      - alert: BlocklistFilesOld
        expr: time() - blocktop_list_updated_timestamp_seconds > 3 * 86400
        for: 1h
        annotations: { summary: "list {{ $labels.list }} has not changed in 3 days" }
      - alert: BlocktopBlockingDropped
        expr: blocktop_blocks{window="1h"} == 0 and blocktop_queries_per_minute > 1
        for: 30m
        annotations: { summary: "queries are flowing but nothing has been blocked for 30 minutes" }
```

`BlocklistFilesOld` fires for lists the source has not changed, since a file's time is when it last changed; raise the threshold for slow sources.

## Startup summary

On every container start `blocktop supervise` logs (`podman logs blocktop`): version, image ref and commit, architecture (`amd64`/`arm64`), Python/Textual/OpenSSH versions, uid/gid, **every variable with its effective value** (`*` = set, blank = default, `f` = read from a `*_FILE`; secret-looking names are masked and file contents are never printed), and, when `WEB_ENABLED=true`, each web address with whether it bound, e.g. `IPv4: http://0.0.0.0:8080 listening` / `IPv6: http://[::]:8080 SKIPPED (…)`. Host-side exposure is whatever `PublishPort` / `ports` says; the container can't see that.
