# Firewalla side

blocktop never installs anything on the Firewalla and, by default, never edits its configuration. (Opt-in exception: `LIST_MANAGE=on` edits `blocklists.env` and runs your `update_dns.sh`; see the end of this page.) You make one small change yourself; after that, everything runs from the blocktop host over SSH. With [several Firewallas](CONFIG.md#several-firewallas), make it on each of them.

Verified on a Firewalla Gold Plus running Unbound 1.26.1 (December 2026).

## One-time setup (you apply it)

```bash
U=/home/pi/.firewalla/run/unbound
sudo install -d -o pi -g pi -m 0750 /log/blocktop
cat > ~/.firewalla/config/unbound_local/blocktop-logging.conf <<'EOF'
server:
    use-syslog: no
    logfile: "/log/blocktop/blocks.log"
    log-time-ascii: no
    log-local-actions: yes
EOF
sudo systemctl restart unbound
```

Check it worked (Unbound listens on `127.0.0.1:8953`; dnsmasq owns port 53):

```bash
LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf status     # "is running..."
dig +short @127.0.0.1 -p 8953 example.com                           # an address
LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf log_reopen # "ok"
tail -n 5 /log/blocktop/blocks.log
```

To undo it: `rm ~/.firewalla/config/unbound_local/blocktop-logging.conf && sudo systemctl restart unbound`.

Why these settings:

- **`use-syslog: no`**: the default is `yes`, and while it's on Unbound ignores `logfile`.
- **`log-time-ascii: no`**: timestamps are epoch seconds, which are always UTC and carry no year or DST ambiguity.
- **`log-local-actions: yes`**: logs only local-zone hits (your blocklists). Don't use `log-queries`: it logs every query, which is a lot of writes to the eMMC, a lot of private data, and doesn't separate blocked from allowed queries anyway.
- **`/log`** is a real eMMC partition (about 700 MB free on a Gold Plus); `/home` is an overlay.
- **A `pi`-owned folder** means blocktop can rename and delete the log files without sudo. Unbound itself runs as `pi`.
- The existing `verbosity: 1` in `unbound_local.conf` is left alone. The few non-block lines it produces are skipped.

## What blocktop runs on the Firewalla

Every command runs as `pi` over SSH and is built only from validated settings.

| When | Command |
|---|---|
| Every pull (`QSTATS_ENABLED=true`) | `LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf stats_noreset` (read-only; counters are not reset) |
| Every pull (`ALLOW_LIST_ENABLED=true`) | `if test -f <ALLOW_FILE>; then head -c 65536 -- <ALLOW_FILE>; fi` (read-only) |
| Every pull (`LISTS_ENABLED=true`) | `find <LIST_DIR> -maxdepth 1 -type f -name '*.conf' ! -name '.*' -printf '%T@ %s %f\n'` (read-only) |
| When a list file changed | `dd if=<LIST_DIR>/<file> bs=1M status=none` (read-only; names must match `[A-Za-z0-9_][A-Za-z0-9_.-]*`) |
| Every pull | `find /log/blocktop -maxdepth 1 -type f -name 'blocks.log*' -printf '%i %s %f\n'` |
| Every pull | `dd if=… iflag=skip_bytes,count_bytes skip=<offset> count=<n>` (reads only the new bytes) |
| Small files only | `head -c <n> … \| sha256sum` (detects a reused inode) |
| Rotation (daily or over `REMOTE_MAX_MB`) | `mv blocks.log blocks.log.<epoch>` (only if the target name doesn't exist) |
| Only after an interrupted rotation | `mv blocks.log.<epoch> blocks.log` (only if `blocks.log` doesn't exist), or `log_reopen` if that file is gone |
| Rotation, or `blocks.log` is missing | `LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf log_reopen` |
| After draining a rotated file | `head -c <size> blocks.log.<epoch> \| tail -c +<start> \| sha256sum` (only the bytes already read) compared with the local mirror |
| Only if the checksums match | `rm -f blocks.log.<epoch>`, only if `stat -c %s` still equals the size that was read, so bytes Unbound appended late are never deleted unseen (names must match `blocks.log.<10 digits>`) |
| `CLIENTS=on`: every `CLIENT_PULL_MINUTES` and before every pull | `stat -c '%i %s'`, `head -c <n> … \| sha256sum` (was the file emptied in place?) and `dd … skip=<offset> count=<n>` on `/alog/dnsmasq-acl.log` and `.1` (read-only; after a gap also `stat -c '%Y %n'` and `zcat` of `/alog/dnsmasq-acl.log.N.gz`, capped at 32 MiB each, an archive `zcat` cannot read to the end counts as not there; the `dd` only runs if the inode is unchanged) |
| `CLIENTS=on` with `CLIENT_NAMES_FIREWALLA=on`: after each ACL read | `redis-cli --raw` with `HMGET host:mac:<MAC> name userLocalDomain localDomain dhcpName dnsmasq.dhcp.leaseName bname bonjourName` and `GET local:domain:suffix` on stdin (read-only; MACs checked first) |
| `CLIENTS=on`: only when an ACL line has no MAC (`ff:ff:ff:ff:ff:ff`) | `ip -o addr show` (is it the Firewalla itself?), then `redis-cli --raw` with `HGET host:ip4:<ip> mac` / `HGET host:ip6:<ip> mac` (read-only; addresses re-parsed first) |

If `log_reopen` fails, the rename is undone straight away, so Unbound never writes to an orphaned file. Rotation then stays off and the Health view says so. If blocktop is stopped or killed between the rename and `log_reopen`, the next pull renames the file back before it reads anything (blocktop marks the rotation before the rename), so the file Unbound is still writing to is never deleted. If `blocks.log` disappears some other way (deleted by hand or by a clean-up of `/log`), Unbound goes on writing to the deleted file; the next pull runs `log_reopen` and says so in Health, and alerts if that fails. blocktop never sends SIGHUP to Unbound or restarts it: either one is a full reload, which clears the cache and re-reads about a million zones.

Set `REMOTE_DELETE=false` for strictly read-only operation. You then own log growth on the Firewalla.

## Optional: keep the log bounded while blocktop is away

Only blocktop rotates the log, so it grows for as long as blocktop is down, on a partition of about 700 MB. [`firewalla/blocktop-log-guard.sh`](../firewalla/blocktop-log-guard.sh) is a small script you can install on the Firewalla for that case. Hourly, it:

- cuts the log into `blocks.log.<epoch>` parts once it is over 100 MB and more than 48 h old, or over 200 MB. blocktop imports these parts when it is back;
- deletes the oldest part only when everything together is over 400 MB, and notes it in `/log/blocktop/dropped.log`.

It also makes Unbound reopen the log if `blocks.log` is missing. Otherwise it does nothing while blocktop runs. Install it as `pi` on the Firewalla:

```bash
S=~/.firewalla/config/blocktop-log-guard.sh
curl -fo "$S" https://raw.githubusercontent.com/upmcplanetracker/firewalla-unbound-blocktop/main/firewalla/blocktop-log-guard.sh && chmod +x "$S"
L="23 * * * * $S >/dev/null 2>&1"
C=~/.firewalla/config/user_crontab                                            # survives reboots
grep -qF blocktop-log-guard "$C" 2>/dev/null || printf '\n%s\n' "$L" >> "$C"
T=$(mktemp); crontab -l > "$T" && { grep -qF blocktop-log-guard "$T" || { echo "$L" >> "$T" && crontab "$T"; }; }; rm -f "$T"   # active now
"$S"; echo "exit $?"                                                          # 0
```

To change a limit, put it in front of the command in both crontabs, e.g. `LOG_GUARD_MAX_MB=300`. Keep `LOG_GUARD_MAX_MB` at 4 times `REMOTE_MAX_MB` or more, and `LOG_GUARD_AGE_HOURS` (48) above `REMOTE_ROTATE_HOURS`.

## Managing lists (`LIST_MANAGE=on`)

Only with `LIST_MANAGE=on`. `<S>` is `LIST_SCRIPT`, `<E>` is `LIST_ENV_FILE`, both validated paths and quoted.

| When | Command |
|---|---|
| Every 5 min and after each job | `<S> --status --json --env <E>` and `<S> --list-env --env <E>` (read-only, no root) |
| Edit | `cat -- <E>`; the new file is staged with `cat > <E>.new.<hex>` (contents on stdin), then `<S> --validate --env <E>.new.<hex>`, then one command: check `sha256sum < <E>` (unchanged since read) and of the staged file (arrived complete), `cp -p <E> <E>.bak.<epoch>` (`.<pid>` added if that name is taken), `sync` the staged file, `mv -f <E>.new.<hex> <E>`, delete backups beyond `LIST_ENV_BACKUPS`; the staged file is removed whatever happens |
| Allow / remove allow (`A`) | the persistent command below (append, with a newline first if the file lacks one, plus `local_zone … transparent`); removing writes the file without that line to a hidden `.<file>.tmp.<pid>` beside it, `sync`, then `mv` over it (never rewritten in place). Only the exact line blocktop writes is removed; for an entry written by hand it says so and changes nothing |
| Check URL | `read -r u; CHECK_MAX_TIME=72 MAX_RETRIES=2 RETRY_DELAY=5 exec <S> --check-url "$u"` with the URL on stdin (downloads at most 64 MB, installs nothing; the limits make it end before blocktop stops waiting at 180 s, with update_dns.sh 3.2.6+) |
| Update | `sudo -n <S> [--dry-run] [--force] [--only a,b] --progress` (list names must match `[A-Za-z0-9_.-]+`) |
| Schedule | `sudo -n <S> --install-cron '<M H D M W>'` or `--remove-cron` |
| Only if `LIST_ENV_FILE` is not the default | the last two with `--env <E>` added |

## Blocklists

blocktop reads (never writes) the list files in `unbound_local/`, e.g. those built by [firewalla-huge-blocklists](https://github.com/upmcplanetracker/firewalla-huge-blocklists), to show which list blocked each domain. It never writes them: with `LIST_MANAGE=on` it edits `blocklists.env` and runs `update_dns.sh`, which writes them (see [Managing lists](#managing-lists-list_manageon) above). See [BLOCKLISTS.md](BLOCKLISTS.md).

## Allowing a domain

The drill-down (Enter on a domain) shows two commands; `a` copies both and you run them on the Firewalla. With `LIST_MANAGE=on`, `A` has blocktop run them for you (after asking) and can remove the entry again; see [Managing lists](BLOCKLISTS.md#managing-lists-from-blocktop-v200).

```bash
# Now, no restart; lost when Unbound restarts
LD_LIBRARY_PATH=$U $U/unbound-control -c $U/unbound.conf local_zone id.rlcdn.com. transparent
# Persistent; idempotent; creates ALLOW_FILE with "server:" if needed
F=/home/pi/.firewalla/config/unbound_local/00-blocktop-allow.conf; L='    local-zone: "id.rlcdn.com." transparent'; [ -s "$F" ] || echo server: > "$F"; { [ -z "$(tail -c1 "$F")" ] || echo >> "$F"; }; grep -qxF "$L" "$F" || echo "$L" >> "$F"
```

- A `transparent` zone for the exact name beats a blocking parent zone (`rlcdn.com.`), so lookups resolve normally.
- When the name *is* a blocklist zone, it is then defined twice, and the file that sorts last wins (checked on Unbound 1.26.1): the list, not `00-blocktop-allow.conf`. Run a list update after allowing such a name: update_dns.sh 3.2.7+ leaves names you allow out of its lists. If you build your lists another way, set `ALLOW_FILE` to a name that sorts after them, such as `zz-blocktop-allow.conf`.
- The persistent file takes effect at Unbound's next restart; the first command covers you until then.
- Keeping allows in their own file means regenerating the blocklists never removes them (firewalla-huge-blocklists only replaces files it generated).
- To undo, delete the line (and run `local_zone_remove <name>.` for the runtime entry); the next list update blocks the name again.

## Firewalla quirks blocktop handles

- **Every block is logged twice.** dnsmasq forwards each query to Unbound twice, giving two lines with different source ports in the same second. `DEDUP_SECONDS=1` counts them once.
- **Unbound's client is always `127.0.0.1`.** Unbound only sees dnsmasq. With `CLIENTS=on`, blocktop reads the real device (MAC, IP) from Firewalla's dnsmasq ACL log, `/alog/dnsmasq-acl.log`, read-only. Its `ts=` is the same epoch second as the Unbound line. Firewalla rotates it by size (about 270 KB, every 15 to 30 minutes normally) by copying it to `.1` and emptying it in place, so it is read every `CLIENT_PULL_MINUTES` and before every pull, and the unread rest of a rotated file is read from `.1`. See [Clients](CONFIG.md#clients).
- **VLANs look the same to Unbound.** Every network's dnsmasq forwards to the same Unbound, so blocks from all VLANs (and the main LAN) arrive as `127.0.0.1`. With `CLIENTS=on`, `CLIENT_NETWORKS` labels each device by subnet instead.
- **The bundled `unbound-control` needs `LD_LIBRARY_PATH`** to find its own `libhiredis`.
- **Firewalla can restart Unbound on its own.** That's harmless: Unbound appends to the same file.
- **Each line names the matching local-zone**, e.g. `rlcdn.com.` for `id.rlcdn.com.`. The drill-down shows it and the list file that defines it (see [BLOCKLISTS.md](BLOCKLISTS.md)).
- **Clocks.** Lines are stamped with the Firewalla's clock, the windows use this host's. Every pull first compares the two (`date +%s`): if they are more than a day apart, the pull fails with a `clock` error, nothing is read and nothing is pruned until they agree. Otherwise a host that started with a wrong date would skip every block for good and delete its history. A single line more than a day ahead, or already older than `DAYS_KEEP_DATA`, is skipped and counted in the pull's warnings.

## Package rule

Never use apt or dpkg on the Firewalla. Package changes go through Firewalla's own `apt-get.sh`. blocktop needs no packages: `date`, `find`, `dd`, `head`, `tail`, `sha256sum`, `stat`, `ip`, `mv`, `rm`, `redis-cli` and the bundled `unbound-control` are already there.
