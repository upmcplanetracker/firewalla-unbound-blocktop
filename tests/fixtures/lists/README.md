Real output of `build_outputs` from
[firewalla-huge-blocklists](https://github.com/upmcplanetracker/firewalla-huge-blocklists)
`update_dns.sh` (sourced, `log` stubbed), for two lists in this `blocklists.env` order:

```
hagezi_pro|https://example.invalid/pro.txt|hagezi_pro.conf    <- source-hagezi_pro.txt
oisd_big|https://example.invalid/oisd|oisd_big.conf           <- source-oisd_big.txt
```

- `dedupe/`: `DEDUPE=true` (the default). `shared.example` is only in hagezi_pro (listed first);
  `sub.tracker.example` and `cdn.shared2.example` are dropped because a parent is blocked.
- `nodedupe/`: `DEDUPE=false`. `shared.example` is in both files.
