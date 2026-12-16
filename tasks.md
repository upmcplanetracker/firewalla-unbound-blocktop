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
