# Security

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: **Security → Report a vulnerability** on this repository. Please don't open a public issue.

## Threat model

DNS block logs are browsing history: they show which apps and sites your household uses, and when. Treat the mirror and the database as sensitive.

| Asset | Protection |
|---|---|
| SSH key to the Firewalla | Use a dedicated key, mounted read-only, mode 600. Restrict it on the Firewalla (below). Several Firewallas share it unless you give one its own (`FW2_SSH_KEY`) |
| Firewalla host identity | Pinned `known_hosts`, `StrictHostKeyChecking=yes`, `BatchMode=yes`, `UpdateHostKeys=no`. A changed key fails the pull and is never retried |
| Block history | DB file 0600, mirror files 0600, folders 0750. Nothing is sent anywhere, except the alerts you turn on (below) |
| The Firewalla itself | Nothing is installed by blocktop. With `LIST_MANAGE=off` (default) the only writes are renaming and deleting its own `blocks.log.<epoch>` files (strict name check), renaming one back after an interrupted rotation, plus `unbound-control log_reopen`, and `REMOTE_DELETE=false` turns even those off. `unbound-control stats_noreset` is read-only (`QSTATS_ENABLED=false` skips it). `/api/summary` and `/metrics` expose aggregates only (no domains or clients in `/metrics`) and have no login, like the web UI; keep the port on the LAN or behind an authenticating proxy. The drill-down's allow commands are displayed (`a`) and, only with `LIST_MANAGE=on`, run by the daemon after a confirmation (`A`): they are built only for names made of `a-z 0-9 . _ -` because names come from the log, and only touch `ALLOW_FILE` and the running Unbound. The schedule dialog runs `update_dns.sh --install-cron` / `--remove-cron` with a validated 5-field expression |
| Blocklist files | Read-only: `find` + `dd` in `LIST_DIR`. File names from `find` are used only if they match a strict pattern, and are quoted |
| List management | Off by default (`LIST_MANAGE`). When on, blocktop edits `blocklists.env` and runs `sudo -n update_dns.sh`, which runs as root: treat the blocktop SSH key as root-equivalent for that script, and restrict `sudo` to it if you can. The file is replaced only after the script's own `--validate` passes and only if it did not change meanwhile; the previous copy is kept. User text (names, URLs) goes to the Firewalla as file bytes on stdin; command lines hold only the configured paths, names matching `[A-Za-z0-9_.-]+`, integers and fixed flags. URLs are shown, logged and audited without their query string. The web UI has no login, so management there needs `LIST_MANAGE_WEB=on` (and a proxy that authenticates); the daemon refuses web-queued jobs without it |
| Per-device history | `CLIENTS` is off by default. When on, blocktop records which device (MAC, IP, optional name) was blocked from which domain, for `DAYS_KEEP_DATA`; raw ACL rows are kept only until matched (3 h past the last successful pull, 2 days at most). `blocktop forget-clients` deletes it all at once. The ACL log is only read (`stat`, `dd`), never changed. Device names, and the device behind an address dnsmasq logged without a MAC, come from Firewalla's Redis with `redis-cli` `HMGET`/`HGET`/`GET` only (`CLIENT_NAMES_FIREWALLA=off` skips it); MACs are checked before they go into the command, and names are cleaned (control characters removed, 64 characters max) and shown as plain text, never markup |
| Alerts | Off by default. Only status text is sent, no domains, unless you turn on `NOTIFY_CLIENTS`: those messages name the device and the blocked domains. `NOTIFY_TOKEN` and the path of `NOTIFY_URL` are masked in logs; use `NOTIFY_TOKEN_FILE` |
| The UI | Reads the database only. `/api/summary` has the same exposure as the web UI (top domains included), so the same rule applies. The web UI is off by default (`WEB_BIND` defaults to loopback), and it has no built-in login. If you publish it to your LAN, only trusted networks should reach it; otherwise put an authenticating reverse proxy in front. The websocket is accepted only from the UI's own page (or `WEB_PUBLIC_URL`), and the whole port answers only under an IP address, a private name or a name in `WEB_ALLOWED_HOSTS`, so other websites cannot use it through your browser, also not by DNS rebinding |

## Recommended authorized_keys entry on the Firewalla

```
from="<blocktop host IP>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA… blocktop
```

A forced `command=` would need a wrapper script on the Firewalla, which goes against "install nothing". The options above limit where the key can be used from and what the session can do.

## Container hardening

- Runs as `1000:1000`; there is no root step at startup (`/data` is owned by 1000 in the image)
- `read_only: true` root filesystem; `/tmp` is a `noexec,nosuid,nodev` tmpfs
- `cap_drop: [ALL]`, `no-new-privileges`, pids and memory limits
- Rootless Podman: `UserNS=keep-id:uid=1000,gid=1000`
- Python dependencies are hash-pinned (`requirements.txt`, `--require-hashes`, wheels only)
- CI: ruff, mypy (strict), pytest on every PR; the image is built only when a `v*` tag is pushed: smoke test, Trivy (fails on fixable HIGH/CRITICAL), then multi-arch images with provenance and SBOM; actions pinned by commit; CodeQL weekly; Dependabot

## Secrets

Any setting can be read from a file with `<NAME>_FILE`. Config errors name the variable, never its value. Remote command strings contain no secrets.
