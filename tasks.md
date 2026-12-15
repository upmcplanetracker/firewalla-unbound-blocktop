# tasks.md — firewalla-unbound-blocktop

Done: v1 (§12/§14), v1.1 (§15). Current: plan.md §16. Branch: `feat/api-trends-alerts`. Never push to `main`.

- [x] §16 plan + §17 RPZ design (local-zone / RPZ / mixed)
- [x] config: `API_ENABLED`, `NOTIFY_*`, `ALLOW_LIST_ENABLED`
- [x] store: `counts_between`, `newly_blocked` last seen
- [x] alerts.py + daemon hook
- [x] remote/pull: read `ALLOW_FILE`; allow.py parser
- [x] api.py + web route
- [x] UI: trend arrows, New "Last blocked", Health allow list, drill "already allowed"
- [x] tests (§16.6) + ruff/mypy
- [x] docs: CONFIG, ARCHITECTURE, FIREWALLA, SECURITY, .env.example
- [ ] PR → `main`
- [ ] §17 RPZ: needs real `rpz: applied` sample lines first
