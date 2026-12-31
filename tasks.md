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
- [x] PR → `main`
- [x] §17 RPZ: dropped (no advantage over `local-zone` lists)

## §19 wrap long names
- [x] `wrap()` + row heights in Domains/TLDs/New
- [x] help text, tests, ruff/mypy
- [x] PR → `main`

## §20 narrow screens (v1.1.4)
- [x] hide bar below 90 columns, test, version bump
- [x] PR → `main`

## §21 heartbeat
- [x] config, daemon, docs, tests
- [x] PR → `main`

## §22 first paint
- [x] explicit column widths, test

## §23 live follow
- [x] follow on open, no stacked screens, test, docs
- [x] PR → `main`

## §24 release gate
- [x] `APT_REFRESH` cache bust, Trivy v0.77.0
- [x] PR → `main`
- [x] tag release; Trivy gate passes

## §25 no lookup on TLDs
- [x] `t:` row key, warning, help + CONFIG.md, test
- [x] PR → `main`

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
- [x] PR → `main`
- [x] later: automatic names from Firewalla → §28

## §27 on/off words
- [x] `TRUE_WORDS`/`FALSE_WORDS`, `int_(zero_is_off=)`, `LOOKUP_URL`, tests, CONFIG.md
- [x] PR → `main`

## §28 Firewalla device names
- [x] remote `firewalla_names` (read-only), refresh with every ACL read, schema v5
- [x] name order, cleaning, `.lan` suffix; UI wrap, client screen, clickable drill names; Health; API
- [x] tests (fake redis-cli) + ruff/mypy, docs
- [x] PR → `main`

## §29 Esc on drill-downs
- [x] stop `RowSelected` bubbling (double drill-down), footer `esc Exit`, test, CONFIG.md
- [x] PR → `main`

## §30 Docker Hub login (CI)
- [x] optional `docker/login-action` before QEMU/Buildx, actionlint
- [x] Docker Hub: dropped, images are on GHCR only
- [x] PR → `main`

## §31 narrow header + wording
- [x] header/live header wrap only between `│` items (`join_parts`, width-aware), tests
- [x] New view: "until there are more"
- [x] PR → `main`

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
- [x] PR → `main`

## §36 manage blocklists from the Lists view (v2.0.0)
- [x] plan (§36), PR #45
- [x] firewalla-huge-blocklists v3.2.0 machine interface (P0, other repo, PR #29)
- [x] P1: status snapshot → Lists view status line + Health (needs `LIST_MANAGE=on`)
- [x] P2: config, `Remote.run_rc`/`stream`, `envfile.py`, `apply_env`, job queue + worker thread, schema v7
- [x] P2: manage mode (`m`): toggle / add + Check URL / edit / delete / move; web gate
- [x] P3: run screen (stepper, per-list rows with deltas, bar, stall + impact banners, raw log, detach, result, post-run pull, pending line)
- [x] fixtures from real v3.2.0 output, fake script, tests, ruff/mypy
- [x] docs: README line, BLOCKLISTS, CONFIG, FIREWALLA, SECURITY, ARCHITECTURE, `.env.example`, help
- [ ] verify on the box (§36.8): `sudo -n` works, one real update from the UI
- [ ] sync markdown with firewalla-huge-blocklists (its `docs/CONFIGURATION.md` "Machine-readable interface")
- [x] P4: schedule modal, apply-allow from drill-down, dry-run preview (branch `feat/p4-schedule-allow-diff`)
- [x] PR → `main`

## §37 boundary hardening, round 2 (both repos)
- [x] audit + plan (§37)
- [x] script: `--only` URL change, cache temp + check-dir cleanup, journal `@epoch`, tests, 3.2.4, docs
- [x] store: failed COMMIT rollback
- [x] daemon: isolate maintenance/alerts, retry stamp; close interrupted pull rows
- [x] listmgr: staged sha check + sync, temp cleanup, backup name; worker re-check after lost reply
- [x] allow: atomic remove, newline before append
- [x] pull: fsync heal/mirror dir, heal missing/short mirror, `.heal` cleanup
- [x] manage: post-run steps on timeout, pending job_finish
- [x] tests, ruff/mypy, docs
- [x] PRs → `main` (#55 here, firewalla-huge-blocklists#33)

## §38 boundary hardening, round 3 (both repos)
- [x] audit + plan (§38), reproductions
- [x] script: log file before stdout, `normalise_ints`, `CHECK_MAX_TIME`, JSON fallbacks, tests, 3.2.6, docs
- [x] listmgr/envfile: `surrogateescape` round-trip, JSON decode with replacement, check-url limits
- [x] remote: stream deadline per line, archive pipe status
- [x] acl: `.1` moved mid-read keeps position; `acl_read_ts` only after a complete poll
- [x] ui: busy database is a notice, not a crash; export name with UTC offset
- [x] daemon: remove leftover `.list.tmp`
- [x] tests, ruff/mypy, docs
- [x] PRs → `main` (#60 here, firewalla-huge-blocklists#34)

## §39 restart-proof query rate, edit recovery
- [x] plan (§39)
- [x] remote: `time.up`; store v8 `qstats.up`; `_deltas` by start time
- [x] manage: `lm_edit_inflight`, resolve at start / before the next edit
- [x] tests, ruff/mypy, docs
- [x] PR → `main` (#61, stacked on #60)

## §40 boundary hardening, round 4 (both repos)
- [x] audit, reproductions, plan (§40)
- [x] clock: `Remote.now`, `check_clock` before pull / client-log poll / prune; timer clamps; query count
- [x] `SQLITE_TMPDIR` beside the database
- [x] manage: worker start retry, in-flight marker kept while the Firewalla is unreachable
- [x] pull: refused rename; schedule: steps and ranges cron refuses; reader: database without tables
- [x] script 3.2.7: crontab copies, schedule check, `MAX_LIST_MB`, user-defined names, undo on TERM, `restart.pending`
- [x] CI: image's Python version here; CI + Dependabot in the other repo
- [x] tests, ruff/mypy, docs
- [x] on the Firewalla: Unbound 1.26.1 keeps the last definition of a duplicate zone; owner fixed, schema v9
- [x] PRs → `main` (firewalla-huge-blocklists#35)

## §41 list alerts, re-import, log guard (v2.4.0)
- [x] plan (§41)
- [x] alerts from the list snapshot, `NOTIFY_LISTS`
- [x] `blocktop reimport [--dry-run]`
- [x] `firewalla/blocktop-log-guard.sh`, ShellCheck in CI
- [x] refreshes stop while the app closes
- [x] tests, ruff/mypy, docs
- [ ] log guard on the Firewalla
- [x] PR (stacked on #63)

## §42 boundary hardening, round 5 (both repos)
- [x] audit, reproductions, plan (§42)
- [x] mirrors kept with a restored database; missing or returning log files; log guard
- [x] alerts: no redirects; healthcheck, status
- [x] manage: `--env`, active line wins, locked database; list index flag; `acl_done`
- [x] script 3.2.8: missing env, output file check, HUP, crontab matching, dnsmasq, allowed parent
- [x] tests, ruff/mypy, docs
- [x] PRs → `main`

## §43 security review
- [x] websocket origin check, reproduction, tests
- [x] `NOTIFY_URL` path masked
- [x] actions pinned by commit; made-up MAC in the examples
- [x] docs, CHANGELOG.md, version
- [x] PR → `main`

## §44 zombie processes
- [x] find out which kind, reproduction with a real sshd
- [x] `tini` as PID 1; `wait()` after the kill at shutdown
- [x] regression test, control, image test in CI and before a release
- [x] docs, CHANGELOG.md, version
- [x] PR → `main`

## §45 DNS rebinding
- [x] host check, `WEB_ALLOWED_HOSTS`, tests, docs, version
- [x] PR → `main`

## §46 page limit; `--uninstall` and alerts in the script
- [x] measure memory per page
- [x] sessions: limit, self-refreshing notice, tests, run with a real web server
- [x] docs, CHANGELOG.md, version
- [x] script 3.3.0: `--uninstall`, alerts from cron, tests, docs
- [x] PRs → `main`

## §47 audit
- [x] `.env.example`: no comments behind values, test that every line of it loads
- [x] docs: ACL log rotation interval, Dockerfile header
- [x] PR → `main`

## §48 hours view; alerts per device
- [x] `heatmap.py`, view 7, hour screen, week by hour on the client screen
- [x] `DeviceWatch`: busy devices, watched lists; Health line
- [x] tests, docs, CHANGELOG.md, version
- [x] PR → `main`

## §49 README pictures
- [x] new pictures from v2.7.0 with made-up data: Domains, Hours, Clients, Lists
- [x] docs compared with the code: settings, metrics, API fields, keys, schema
- [x] PR → `main` (docs only, no version)

## §50 several Firewallas
- [x] config: `FW2_` … `FW9_`, checks, own paths
- [x] supervisor, healthcheck, `--fw`, log prefix, startup summary
- [x] TUI: `w`, header; list jobs per box
- [x] API, metrics, alerts name the box
- [x] tests, end-to-end run with two boxes, memory per daemon measured
- [x] docs, CHANGELOG.md, version
- [x] update_dns.sh 3.5.0: `NOTIFY_NAME`; docs of both repos
- [ ] PRs → `main`
