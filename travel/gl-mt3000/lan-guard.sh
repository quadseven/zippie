#!/bin/sh
# Auto-revert the travel router to the last known-good config when the LAN stops being
# usable by clients. Runs from cron.
#
# CONSERVATIVE ON PURPOSE. watchdog.sh's own comments record what happens when
# a router watchdog acts on a probe it should not have trusted: it took this
# device off the network and needed a physical power cycle. So:
#
#   - It reverts only after FAILS_NEEDED consecutive failures, not the first.
#   - It reverts at most MAX_REVERTS times per boot. A config that is broken in
#     a way the snapshot does not fix would otherwise be reverted forever, and
#     an endless revert loop is worse than a steady outage you can diagnose.
#   - It only ever restores files this project snapshotted. It does not delete
#     vendor routing rules, which is the specific act that caused the outage
#     above.
#   - Every decision goes to syslog. A watchdog that acts silently is how you
#     end up unable to explain a router's behaviour hours later.
set -u

HEALTH=/etc/zippie/lan-health.sh
SNAP=/etc/zippie/config-snapshot.sh
STATE=/tmp/zippie-lan-guard.fails
COUNT=/tmp/zippie-lan-guard.reverts
APPLY_PENDING=/tmp/zippie-snapshot-apply.pending
APPLY_FAILED=/tmp/zippie-snapshot-apply.failed
FAILS_NEEDED=3
MAX_REVERTS=2
ACTIVE_TMP=""

cleanup_tmp() { [ -n "${ACTIVE_TMP:-}" ] && rm -f "$ACTIVE_TMP" 2>/dev/null || true; }
trap 'cleanup_tmp; exit 130' INT
trap 'cleanup_tmp; exit 143' TERM

log() { logger -t zippie-lan-guard "$*"; }

parse_uint() {
    _raw="$1"
    case "$_raw" in ''|*[!0-9]*) return 1 ;; esac
    while :; do
        case "$_raw" in 0[0-9]*) _raw="${_raw#0}" ;; *) break ;; esac
    done
    printf '%s\n' "$_raw"
}

write_int_atomic() {
    _target="$1"
    _val="$2"
    [ -e "$_target" ] && [ ! -w "$_target" ] && return 1
    _tmp="${_target}.new.$$"
    ACTIVE_TMP="$_tmp"
    rm -f "$_tmp"
    if ! printf '%s\n' "$_val" > "$_tmp" 2>/dev/null || [ "$(cat "$_tmp" 2>/dev/null || echo '')" != "$_val" ] || ! mv "$_tmp" "$_target" 2>/dev/null; then
        rm -f "$_tmp"
        return 1
    fi
    ACTIVE_TMP=""
    return 0
}

# Is this process number another run of this guard? Numbers are used again: a
# service that got the number of a killed run must not look like a run at work,
# or the guard would hold back for as long as that service lives.
is_live_guard() {
    [ "$1" != "$$" ] && kill -0 "$1" 2>/dev/null && grep -q lan-guard "/proc/$1/cmdline" 2>/dev/null
}

# Move any pending.<deadpid> left by a killed run back to pending so it is not lost.
reclaim_dead_pending() {
    for _old in "${APPLY_PENDING}".[0-9]*; do
        [ -f "$_old" ] || continue
        _pid="${_old##*.}"
        case "$_pid" in ''|*[!0-9]*) continue ;; esac
        is_live_guard "$_pid" && continue
        if [ ! -e "$APPLY_PENDING" ]; then
            mv "$_old" "$APPLY_PENDING" 2>/dev/null || true
            continue
        fi
        _u=$(cat "$_old" "$APPLY_PENDING" 2>/dev/null | tr ' ' '\n' | grep -E '^(network|wireless)$' | sort -u | tr '\n' ' ')
        _tmp="${APPLY_PENDING}.merge.$$"
        ACTIVE_TMP="$_tmp"
        if [ -n "$_u" ] && printf '%s\n' "$_u" > "$_tmp" 2>/dev/null && mv "$_tmp" "$APPLY_PENDING" 2>/dev/null; then
            rm -f "$_old" 2>/dev/null || true
        else
            rm -f "$_tmp" 2>/dev/null || true
        fi
        ACTIVE_TMP=""
    done
}

has_live_apply() {
    for _f in "${APPLY_PENDING}".[0-9]*; do
        [ -f "$_f" ] || continue
        _pid="${_f##*.}"
        case "$_pid" in ''|*[!0-9]*) continue ;; esac
        is_live_guard "$_pid" && return 0
    done
    return 1
}

# Claim pending atomically via mv; whoever wins applies it and then removes its claim.
apply_pending_if_any() {
    _claimed="${APPLY_PENDING}.$$"
    mv "$APPLY_PENDING" "$_claimed" 2>/dev/null || return 1
    _args=""
    for _tok in $(cat "$_claimed" 2>/dev/null || true); do
        case "$_tok" in
            network|wireless) _args="${_args:+$_args }$_tok" ;;
        esac
    done
    _rc=0
    if [ -n "$_args" ]; then
        # shellcheck disable=SC2086
        "$SNAP" apply-net $_args >/dev/null 2>&1 || _rc=$?
    fi
    # 3 = finished, but a reload failed three times. The next revert reads the
    # failed note and loads it again; no other run does, or the agent would be
    # restarted every two minutes. Anything else but 0 is an apply that was cut
    # off: keep the claim, the next run finishes it.
    case "$_rc" in
        0) rm -f "$_claimed" ;;
        3) mv "$_claimed" "$APPLY_FAILED" 2>/dev/null || rm -f "$_claimed" ;;
        *) return 2 ;;
    esac
    return "$_rc"
}

read_state_int() {
    if [ -f "$STATE" ]; then
        _raw=$(cat "$STATE" 2>/dev/null || echo "")
        parse_uint "$_raw" 2>/dev/null && return 0
    fi
    echo 0
}

# The shared carrying predicate - see carrying.sh, and watchdog.sh for the same
# loader. A MISSING LIBRARY MUST NOT SILENTLY REMOVE THE GUARD: the fallback
# answers "not carrying", which this script reads as "do not revert".
ZIPPIE_CARRYING_LIB="${ZIPPIE_CARRYING_LIB:-/etc/zippie/carrying.sh}"
if [ -r "$ZIPPIE_CARRYING_LIB" ]; then
    # Runtime path, resolved on the router; nothing to follow at lint time.
    # shellcheck source=/dev/null
    . "$ZIPPIE_CARRYING_LIB"
else
    log "carrying predicate missing at $ZIPPIE_CARRYING_LIB - holding, no revert, until it is restored"
    any_leg_carrying() { return 1; }
fi

[ -x "$HEALTH" ] || exit 0

reclaim_dead_pending
apply_rc=0
apply_pending_if_any || apply_rc=$?
if [ "$apply_rc" -eq 2 ]; then
    log "apply-net interrupted or failed; keeping claim for next run"
    exit 1
elif [ "$apply_rc" -eq 3 ]; then
    log "a queued revert is on disk, but the reload failed; the old settings may still run"
elif [ "$apply_rc" -ne 0 ] && has_live_apply; then
    log "network/wireless apply already in progress; deferring LAN check"
    exit 0
fi

if out=$("$HEALTH" 2>&1); then
    prev=$(read_state_int)
    [ "$prev" -gt 0 ] && log "recovered after $prev failed check(s): $out"
    write_int_atomic "$STATE" 0 || true
    # Healthy, but not with the settings that were restored.
    [ "$apply_rc" -ne 3 ]
    exit
fi

# REVERTING ONLY HELPS IF THE CONFIG IS IN THE PATH (#183).
#
# This guard reverts because a config THIS PROJECT installed can make the LAN
# unusable, and restoring the snapshot undoes it. That reasoning assumes zippie
# is carrying. When nothing is carrying, the installed config is not what is
# between clients and the internet - there IS nothing between them yet - so the
# revert cannot restore anything, and it costs the leg that was forming.
#
# On a cold boot with a phone uplink, "the resolver answers nothing and the
# captive check gets no response" is the NORMAL starting state, not a broken
# config. Measured on the travel router 2026-08-16, router clock UTC-4:
#
#   17:48:15  check 1/3 failed: resolver-10.99.0.1-answers-nothing
#   17:48:45  link up: pixel-6a-a554        <- the leg the phone had just formed
#   17:52:15  check 3/3 failed -> reverting to known-good config
#   17:52:22  zippie-stop: removed tunnel(s): pbz0   <- leg thrown away
#
# The leg had been up for 3m37s and the revert restarted the agent from scratch,
# putting the whole boot back to zero. This is exactly the mistake watchdog.sh
# was fixed for in #173, in a second self-healing actor nobody had audited for
# it. Both read "no internet" as "I broke something" during the one window where
# no internet is expected.
#
# This check runs BEFORE counting failures, and resets the counter, for the same
# reason as #184: checks that failed while nothing was carrying are not evidence
# about the config, so partial outage counts must not bank against a newly
# formed leg.
if ! any_leg_carrying; then
    write_int_atomic "$STATE" 0 || true
    log "NOT reverting: no leg is carrying, so the config is not what is between clients and the internet and restoring it cannot help; not counted: $out"
    exit 0
fi

n=$(( $(read_state_int) + 1 ))
write_int_atomic "$STATE" "$n" || true
log "check $n/$FAILS_NEEDED failed: $out"

[ "$n" -lt "$FAILS_NEEDED" ] && exit 0

if [ -e "$COUNT" ]; then
    if ! _raw_reverts=$(cat "$COUNT" 2>/dev/null) || ! reverts=$(parse_uint "$_raw_reverts"); then
        log "NOT reverting: revert counter $COUNT is unreadable, empty, or corrupt; failing closed to prevent revert loop: $out"
        exit 0
    fi
else
    reverts=0
fi
if [ "$reverts" -ge "$MAX_REVERTS" ]; then
    log "NOT reverting: already reverted $reverts time(s) this boot and the LAN is still unhealthy. Reverting again would loop. Leaving it broken and visible: $out"
    exit 0
fi

next_reverts=$((reverts + 1))
if ! write_int_atomic "$COUNT" "$next_reverts"; then
    log "NOT reverting: cannot record revert count in $COUNT (full or read-only /tmp); failing closed to prevent revert loop: $out"
    exit 0
fi
log "reverting to known-good config (attempt $next_reverts/$MAX_REVERTS)"
result=$("$SNAP" revert 2>&1)
rc=$?
log "revert result: $result"
write_int_atomic "$STATE" 0 || true
if [ "$rc" -ne 0 ]; then
    apply_pending_if_any || true
    log "revert failed (exit $rc); LAN not verified"
else
    apply_rc=0
    apply_pending_if_any || apply_rc=$?
    if [ "$apply_rc" -eq 2 ]; then
        log "apply-net interrupted or failed; LAN not verified"
        exit 1
    elif [ "$apply_rc" -eq 3 ]; then
        log "files restored, but the reload failed; the old settings may still run, LAN not verified"
        exit 1
    elif [ "$apply_rc" -ne 0 ] && has_live_apply; then
        log "network/wireless apply already in progress; deferring LAN check"
        exit 0
    fi
    if check_out=$("$HEALTH" 2>&1); then
        log "revert worked: LAN healthy after revert: $check_out"
    else
        log "revert did NOT restore LAN: $check_out"
    fi
fi
