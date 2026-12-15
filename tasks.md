# tasks.md — firewalla-unbound-blocktop

Tracks plan.md §12. Branch: `feat/v1`. Never push to `main`.

- [x] Decision: Unbound `log-local-actions` → dedicated logfile; tool owns remote rotate/pull/verify/delete (plan §2, §4)
- [x] §0 verification: always_null blocks, per-list files, no RPZ, runs as pi, no chroot, remote-control 127.0.0.1:9053 no-cert, `log_reopen` OK, `/log/blocktop`
- [x] Real samples committed: `docs/samples/`, `tests/fixtures/`
- [x] `config.py`: env schema, validation, `*_FILE`, fail-fast, no values in errors
- [x] `parse.py` + tests (real fixture, garbage, IPv6, dedup, retention cutoff)
- [x] `attribute.py`: `Attributor` protocol + no-op
- [x] `store.py`: schema (WAL, 0600, `alerts_sent`, `source`), exactly-once ingest
- [x] `remote.py` / `pull.py`: incremental dd reads, partial lines, truncation, inode reuse, rotation (mv → log_reopen → verify → rm), undo on reopen failure, crash sweep, lock, disk guard, fsync'd mirror
- [x] Retention prune + VACUUM, window clamping, partial-coverage footer, backfill
- [x] `daemon.py`: schedule, pull_requests, retries + jitter, breaker, heartbeat; supervisor entrypoint
- [x] TUI: header/status/stale, clamped columns, views, filter, drill-down, export, help
- [x] Live window: pull-now, ×N collapse, filter, follow + auto-stop
- [x] Clients view disabled (client always 127.0.0.1)
- [x] Dockerfile, compose.yaml, blocktop.container, .env.example
- [x] `.github/dependabot.yml`, CI (ruff, mypy, pytest on PRs; image build, smoke test, Trivy and multi-arch GHCR push only on pushed v* tags), CodeQL weekly
- [x] Docs: README, SECURITY.md, CONFIG.md, FIREWALLA.md, ARCHITECTURE.md, screenshot
- [x] Verification: 45 tests green (daily rollup keeps 30d top-N < 100 ms); CI reproduced in clean venv from lock
- [ ] Image build + container smoke test: runs in CI (no Docker daemon in build env)
- [ ] Pin base image digest (Dependabot docker)
- [ ] First live run on pihole1 against the Firewalla
- [x] PR `feat/v1` → `main`
