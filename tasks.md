# tasks.md — firewalla-unbound-blocktop

Done: v1 (§12/§14), v1.1 (§15), v1.2 (§16). Current: plan.md §18. Branch: `feat/list-attribution`. Never push to `main`.

- [x] Fixtures: real update_dns.sh output (DEDUPE true/false)
- [x] config `LISTS_ENABLED`, `LIST_DIR`, `LIST_PATTERN`, `LIST_MAX_MB`
- [x] remote: list + read list files (strict names)
- [x] lists.py parser + indexer; pull hook (failures isolated)
- [x] store v3: `lists`, `list_zones`, `zone_owner`, `domains.zone`; queries; prune
- [x] UI: `6 Lists`, drill lists, `t` tags, Health; API; export
- [x] tests + ruff/mypy; benchmark
- [x] docs: README, BLOCKLISTS.md, CONFIG, FIREWALLA, ARCHITECTURE, SECURITY, .env.example
- [ ] PR → `main`
- [ ] §17 RPZ: needs real `rpz: applied` sample lines

## §19 wrap long names
- [x] `wrap()` + row heights in Domains/TLDs/New
- [x] help text, tests, ruff/mypy
- [ ] PR → `main`

## §20 narrow screens (v1.1.4)
- [x] hide bar below 90 columns, test, version bump
- [ ] PR → `main`

## §21 heartbeat
- [x] config, daemon, docs, tests
- [ ] PR → `main`

## §22 first paint
- [x] explicit column widths, test

## §23 live follow
- [x] follow on open, no stacked screens, test, docs
- [ ] PR → `main`

## §24 release gate
- [x] `APT_REFRESH` cache bust, Trivy v0.77.0
- [ ] PR → `main`
- [ ] tag release; Trivy gate passes

## §25 no lookup on TLDs
- [x] `t:` row key, warning, help + CONFIG.md, test
- [ ] PR → `main`

## §26 client attribution (dnsmasq ACL log)
- [x] plan (§26)
- [x] config: `CLIENTS`, `CLIENT_PULL_MINUTES`, `ACL_LOG`, `CLIENT_NAMES(_FILE)`, `CLIENT_NETWORKS` + validation
- [x] `acl.py` parser + `acl_events`/`clients` tables
- [x] remote: read-only ACL stat/dd, inode tracking, gap detection
- [x] daemon: ACL schedule + poll before every Unbound pull/follow; heartbeat covers both
- [x] join at ingest (`mac` / `*` / `?`)
- [x] UI: Clients view, client screen, drill clients, live column; API; Health
- [x] retention + `blocktop forget-clients`
- [x] tests (fake MACs, doc-range IPs) + ruff/mypy
- [x] docs: CONFIG, FIREWALLA, ARCHITECTURE, README, SECURITY, .env.example
- [ ] manual check on box (LAN + WireGuard client)
- [ ] PR → `main`
- [x] later: automatic names from Firewalla → §28

## §27 on/off words
- [x] `TRUE_WORDS`/`FALSE_WORDS`, `int_(zero_is_off=)`, `LOOKUP_URL`, tests, CONFIG.md
- [ ] PR → `main`

## §28 Firewalla device names
- [x] remote `firewalla_names` (read-only), refresh with every ACL read, schema v5
- [x] name order, cleaning, `.lan` suffix; UI wrap, client screen, clickable drill names; Health; API
- [x] tests (fake redis-cli) + ruff/mypy, docs
- [ ] PR → `main`

## §29 Esc on drill-downs
- [x] stop `RowSelected` bubbling (double drill-down), footer `esc Exit`, test, CONFIG.md
- [ ] PR → `main`

## §30 Docker Hub login (CI)
- [x] optional `docker/login-action` before QEMU/Buildx, actionlint
- [ ] secrets `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` (Eric)
- [ ] PR → `main`

## §31 narrow header + wording
- [x] header/live header wrap only between `│` items (`join_parts`, width-aware), tests
- [x] New view: "until there are more"
- [ ] PR → `main`

## §32 boundary hardening (v1.2.4)
- [x] audit: SSH/remote files, network replies, timestamps, ENV, restarts
- [x] rotation: pending marker + recovery, no finalise while unresolved, no StopIteration
- [x] deduper journal/rollback; client before dedup; first-run detection
- [x] timestamps: too-old / future counted + warned
- [x] ACL: keep committed offset on "moved"; ACL floor anchored to last successful pull
- [x] daemon: catch-all, watchdog heartbeat, breaker clamp; alerts `HTTPException`
- [x] disk check on DB volume; list OSError isolated; streamed list index; `PULL_CHUNK_MB` ≤ 32
- [x] `*_FILE` decode error; `StopTimeout=30`
- [x] tests + ruff/mypy
- [x] docs (this repo + firewalla-huge-blocklists)
- [x] PR → `main` (#40, released v1.2.4)

## §33 v1.2.5: client fixes + header countdown + key flash
- [x] no-MAC ACL rows: this Firewalla / Redis IP→MAC / IP; schema v6
- [x] ACL copytruncate rotation (head hash, rest from `.1`); exact-second client match
- [x] `fmt_next` (date when not today, countdown), header
- [x] footer flash via `run_action`, CSS
- [x] tests, CONFIG.md
- [x] PR → `main` (#41, merged)

## §34 toggle state in the footer (v1.2.6)
- [x] Pause/Group/Expand lit while on (`ToggleFooter`), header `⏸ PAUSED`
- [x] tests, CONFIG.md
- [x] PR → `main` (#42, merged)

## §35 filter `esc Back`, palette shortcuts (v1.2.7)
- [x] `FilterInput` with visible `escape` binding, test, CONFIG.md
- [x] `esc Back` while maximized; `^k` keys panel; `^f` maximize; palette without Screenshot/Quit
- [ ] PR → `main`

## §36 manage blocklists from the Lists view (v1.4)
- [x] plan (§36)
- [ ] firewalla-huge-blocklists v3.2.0: `--status --json`, `--list-env`, `--validate`, `--check-url`, `--only`, tests, docs (P0, other repo)
- [ ] P1: `listmgr.status()` → Lists view + Health (read-only, no `LIST_MANAGE`)
- [ ] P2: config (`LIST_MANAGE`, `LIST_MANAGE_WEB`, `LIST_SCRIPT`, `LIST_ENV_FILE`, `LIST_UPDATE_TIMEOUT`, `LIST_ENV_BACKUPS`), `Remote._run` stdin, `envfile.py`, `apply_env` (sha check, validate, backup, prune), `manage_events` table
- [ ] P2: manage mode (`m`): toggle / add + Check URL / edit / delete / move; web gate
- [ ] script: `--progress` (`##PROGRESS` JSON lines, phases lock..done) in v3.2.0
- [ ] P3: run screen (§36.10): phase stepper, per-list rows with deltas, bar + elapsed, stall banners, impact banners, raw log `l`, detach/reattach, result banner, post-run pull, pending indicator
- [ ] Apply-now prompt after Save; Check URL spinner/cancel
- [ ] fixtures from real v3.2.0 output, fake script, tests, ruff/mypy, boundary test
- [ ] docs: README line, BLOCKLISTS, CONFIG, FIREWALLA, SECURITY, ARCHITECTURE, `.env.example`, help
- [ ] verify on the box (§36.8)
- [ ] P4 (v1.5): schedule modal, apply-allow from drill-down, dry-run diff view
- [ ] PR → `main`
