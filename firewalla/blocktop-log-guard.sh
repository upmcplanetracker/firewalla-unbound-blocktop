#!/bin/bash
#
# blocktop-log-guard.sh - keep Unbound's block log from filling the Firewalla's /log
# partition while blocktop is not running. Runs on the Firewalla as pi, hourly from
# user_crontab (see docs/FIREWALLA.md). Optional.
#
# blocktop itself rotates, copies and deletes the log. While it is away this script cuts the
# log into parts with the same names blocktop uses (blocks.log.<epoch>), so blocktop imports
# them when it is back, and deletes the oldest parts only when all of them together exceed
# LOG_GUARD_MAX_MB. What was deleted is listed in dropped.log beside the logs.
#
# With blocktop running it does nothing: the log is then younger than LOG_GUARD_AGE_HOURS and
# far smaller than the limit.

set -uo pipefail
export PATH="${PATH:-/usr/bin:/bin}:/usr/sbin:/usr/bin:/sbin:/bin"

DIR="${LOG_GUARD_DIR:-/log/blocktop}"
NAME="${LOG_GUARD_NAME:-blocks.log}"
MAX_MB="${LOG_GUARD_MAX_MB:-400}"         # all parts together; keep it 4x REMOTE_MAX_MB or more
AGE_HOURS="${LOG_GUARD_AGE_HOURS:-48}"    # more than REMOTE_ROTATE_HOURS
U="${LOG_GUARD_UNBOUND_DIR:-/home/pi/.firewalla/run/unbound}"
ACTIVE="$DIR/$NAME"

say() {
    echo "$1"
    logger -t blocktop-log-guard -- "$1" 2>/dev/null || true
}

# reopen - make Unbound open its log file again (no restart, cache kept).
reopen() {
    local out
    out=$(LD_LIBRARY_PATH="$U" "$U/unbound-control" -c "$U/unbound.conf" log_reopen 2>&1) \
        && [[ "$out" == *ok* ]]
}

size_of() { stat -c %s -- "$1" 2>/dev/null || echo 0; }

# parts - the rotated files, oldest first (the epoch has a fixed width).
parts() {
    find "$DIR" -maxdepth 1 -type f -name "$NAME.*" -printf '%f\n' 2>/dev/null \
        | while IFS= read -r f; do
            if [[ "${f#"$NAME".}" =~ ^[0-9]{10}$ ]]; then echo "$f"; fi
        done | sort
}

total() {
    local sum f
    sum=$(size_of "$ACTIVE")
    while IFS= read -r f; do sum=$((sum + $(size_of "$DIR/$f"))); done < <(parts)
    echo "$sum"
}

# rotate - move the active log aside. Undone if Unbound does not reopen its log, so it never
# goes on writing to a file that is later taken for finished.
rotate() {
    local part
    part="$ACTIVE.$(printf '%010d' "$(date +%s)")"
    [[ -e "$part" ]] && return 1
    mv -- "$ACTIVE" "$part" || return 1
    if reopen; then
        say "blocktop has not fetched the log for a while: moved it to ${part##*/}"
        return 0
    fi
    [[ -e "$ACTIVE" ]] || mv -- "$part" "$ACTIVE"
    say "log_reopen failed; log left as it was"
    return 1
}

for v in MAX_MB AGE_HOURS; do
    if [[ ! "${!v}" =~ ^[1-9][0-9]{0,5}$ ]]; then
        say "LOG_GUARD_$v must be a whole number above 0"
        exit 2
    fi
done
[[ -d "$DIR" ]] || exit 0
exec 9< "$DIR"
flock -n 9 || exit 0

max=$((MAX_MB * 1048576))

if [[ ! -e "$ACTIVE" ]]; then
    # Stopped between the rename and the reopen (this script or blocktop), or the log was
    # deleted: Unbound still writes to the file it has open.
    reopen || say "$NAME is missing and log_reopen failed"
else
    size=$(size_of "$ACTIVE")
    first=$(head -c 13 -- "$ACTIVE" 2>/dev/null | sed -nE 's/^\[([0-9]{9,11})\].*/\1/p')
    age=$(( $(date +%s) - 10#${first:-$(date +%s)} ))
    if (( size > max / 2 || (size > max / 4 && age > AGE_HOURS * 3600) )); then
        rotate || exit 1
    fi
fi

while (( $(total) > max )); do
    oldest=$(parts | head -n 1)
    [[ -n "$oldest" ]] || break
    bytes=$(size_of "$DIR/$oldest")
    rm -f -- "${DIR:?}/${oldest:?}" || exit 1
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') $oldest $bytes" >> "$DIR/dropped.log" 2>/dev/null || true
    say "over ${MAX_MB} MB: deleted $oldest ($((bytes / 1048576)) MB), the oldest part blocktop has not fetched"
done
exit 0
