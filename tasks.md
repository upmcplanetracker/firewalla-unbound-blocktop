# tasks.md — firewalla-unbound-blocktop

v1 (plan.md §12/§14) shipped as v1.0.1. Current work: plan.md §15. Branch: `feat/qstats-newly-allow`. Never push to `main`.

- [x] §15 plan written; box check: `stats_noreset` works (`total.num.queries`, `total.num.cachehits`)
- [x] config: `QSTATS_ENABLED`, `NEW_WINDOW_HOURS`, `ALLOW_FILE`
- [x] store: schema v2 (`qstats`, `raw_blocks`, `domains`), migration + backfill, prune, queries
- [x] parse: per-minute raw block counts (incl. duplicates)
- [x] remote: `stats()` via shared `unbound-control` builder
- [x] pull: sample before `find`; failure isolation
- [x] UI: Health stats lines, % in column titles, view `5 New`, drill-down allow commands + `a`
- [x] tests (§15.4) + ruff/mypy green
- [x] docs: CONFIG.md (vars, keys), ARCHITECTURE.md (tables), FIREWALLA.md (commands table, allow note), .env.example
- [ ] PR `feat/qstats-newly-allow` → `main`
