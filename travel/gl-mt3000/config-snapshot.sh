#!/bin/sh
# Save the travel router's config as known-good, or put it back.
#
#   config-snapshot.sh save [reason]   - snapshot the CURRENT config
#   config-snapshot.sh revert          - restore the last known-good snapshot
#   config-snapshot.sh show            - what is in the snapshot and how old
#
# WHY. Several changes to this router in one night each looked safe in
# isolation and were verified with probes that turned out to be measuring the
# wrong thing. The cost of being wrong is that the operator's phone loses the
# internet and the only way back is an ssh session they should not need.
#
# ONLY SNAPSHOTS WHAT IS HEALTHY. `save` refuses when lan-health.sh says the
# LAN is broken, because the one thing worse than no known-good config is a
# known-good config that is actually the outage. That check is the whole point;
# without it this is just a copy.
set -u

SNAP=/etc/zippie/known-good
HEALTH=/etc/zippie/lan-health.sh
APPLY_PENDING=/tmp/zippie-snapshot-apply.pending
APPLY_FAILED=/tmp/zippie-snapshot-apply.failed
FILES="/etc/config/network /etc/config/firewall /etc/config/dhcp
       /etc/config/wireless /etc/zippie/zippie.toml"
ACTIVE_TMP=""

cleanup_tmp() { [ -n "${ACTIVE_TMP:-}" ] && rm -f "$ACTIVE_TMP" 2>/dev/null || true; }
trap 'cleanup_tmp; exit 130' INT
trap 'cleanup_tmp; exit 143' TERM

log_msg() { logger -t zippie-config-snapshot "$*" 2>/dev/null || true; }

# Three tries, then the caller goes on. Trying in every cron run would restart
# the agent every two minutes for as long as the reload fails.
reload_with_retry() {
    for _try in 1 2 3; do
        "$@" >/dev/null 2>&1 && return 0
        sleep 5
    done
    log_msg "$* failed 3 times"
    return 1
}

# Remove stray <file>.zippie-revert.<pid> files left by killed/crashed runs (#840-R8).
sweep_stale_revert_temps() {
    _dir=$(dirname "$1")
    _base=$(basename "$1")
    for _old in "$_dir/$_base".zippie-revert.*; do
        [ -e "$_old" ] || continue
        _pid="${_old##*.zippie-revert.}"
        case "$_pid" in
            ''|*[!0-9]*) rm -f "$_old" 2>/dev/null || true ;;
            *)
                if [ "$_pid" != "$$" ] && ! kill -0 "$_pid" 2>/dev/null; then
                    rm -f "$_old" 2>/dev/null || true
                fi
                ;;
        esac
    done
}

# Copy $src beside $dst, verify size and byte equality, then rename over $dst
# so ENOSPC or a short write never truncates the live config on flash.
restore_file_atomic() {
    _src="$1"
    _dst="$2"
    sweep_stale_revert_temps "$_dst"
    _tmp="${_dst}.zippie-revert.$$"
    ACTIVE_TMP="$_tmp"
    rm -f "$_tmp" 2>/dev/null || true
    if ! cp -p "$_src" "$_tmp"; then
        rm -f "$_tmp" 2>/dev/null || true; return 1
    fi
    _src_bytes=$(wc -c < "$_src" 2>/dev/null | tr -d ' \t')
    _tmp_bytes=$(wc -c < "$_tmp" 2>/dev/null | tr -d ' \t')
    if [ -z "$_src_bytes" ] || [ "$_src_bytes" != "$_tmp_bytes" ] || ! cmp -s "$_src" "$_tmp"; then
        rm -f "$_tmp" 2>/dev/null || true; return 1
    fi
    if ! mv "$_tmp" "$_dst"; then
        rm -f "$_tmp" 2>/dev/null || true; return 1
    fi
    ACTIVE_TMP=""
    cmp -s "$_src" "$_dst"
}

write_pending_atomic() {
    _val="$1"
    _tmp="${APPLY_PENDING}.new.$$"
    ACTIVE_TMP="$_tmp"
    rm -f "$_tmp"
    if ! printf '%s\n' "$_val" > "$_tmp" 2>/dev/null || [ "$(cat "$_tmp" 2>/dev/null || echo '')" != "$_val" ] || ! mv "$_tmp" "$APPLY_PENDING" 2>/dev/null; then
        rm -f "$_tmp"
        return 1
    fi
    ACTIVE_TMP=""
    return 0
}

usage() { echo "usage: $0 {save [reason]|revert|apply-net [network] [wireless]|show}" >&2; exit 2; }

case "${1:-}" in
save)
    if [ -x "$HEALTH" ] && ! "$HEALTH" >/dev/null 2>&1; then
        echo "REFUSING to snapshot: $("$HEALTH" 2>&1)"
        echo "Fix the LAN first, or this snapshot becomes the thing revert restores."
        exit 1
    fi
    mkdir -p "$SNAP"
    for f in $FILES; do
        [ -f "$f" ] && cp -p "$f" "$SNAP/$(basename "$f")"
    done
    # Recorded, not guessed at later. Uptime rather than a wall clock because
    # this router's clock is not trustworthy before NTP settles.
    {
        echo "reason=${2:-manual}"
        echo "uptime_at_save=$(cut -d. -f1 /proc/uptime)s"
        echo "saved_at=$(date 2>/dev/null)"
        echo "health=$([ -x "$HEALTH" ] && "$HEALTH" 2>&1 || echo 'health script absent')"
    } > "$SNAP/MANIFEST"
    echo "saved $(ls "$SNAP" | grep -vc MANIFEST) files to $SNAP"
    ;;

revert)
    [ -d "$SNAP" ] || { echo "no snapshot at $SNAP"; exit 1; }
    # The CURRENT config is kept before overwriting it. A revert that destroys
    # the evidence makes the next diagnosis impossible.
    mkdir -p /tmp/zippie-pre-revert
    kept="previous config kept at /tmp/zippie-pre-revert"
    for f in $FILES; do
        b=$(basename "$f")
        if [ -f "$f" ]; then
            rm -f "/tmp/zippie-pre-revert/$b"
            # A full /tmp must not keep clients offline, so the revert goes on.
            cp -p "$f" "/tmp/zippie-pre-revert/$b" 2>/dev/null || {
                log_msg "no copy kept of $f, /tmp/zippie-pre-revert cannot take it"
                kept="previous config NOT fully kept, /tmp/zippie-pre-revert cannot take it"
            }
        fi
    done
    n=0
    failed=0
    network_changed=0
    wireless_changed=0
    for f in $FILES; do
        b=$(basename "$f")
        [ -f "$SNAP/$b" ] || continue
        changed=0
        if [ ! -f "$f" ] || ! cmp -s "$SNAP/$b" "$f"; then
            changed=1
        fi
        if cp_err=$(restore_file_atomic "$SNAP/$b" "$f" 2>&1); then
            n=$((n + 1))
            if [ "$changed" -eq 1 ]; then
                case "$b" in
                    network)  network_changed=1 ;;
                    wireless) wireless_changed=1 ;;
                esac
            fi
        else
            failed=$((failed + 1))
            if [ -n "$cp_err" ]; then
                msg="FAILED to restore $f: $cp_err"
            else
                msg="FAILED to restore $f: restored copy does not match snapshot"
            fi
            echo "$msg" >&2
            log_msg "$msg"
        fi
    done
    if [ "$failed" -gt 0 ]; then
        echo "restored $n files ($failed failed); $kept"
    else
        echo "restored $n files; $kept"
    fi
    # Union with an apply that still waits from an earlier revert, and with one
    # whose reload failed: that file is in place already, so it compares as
    # unchanged, and the settings that run are still the old ones.
    for _pending in $(cat "$APPLY_PENDING" "$APPLY_FAILED" 2>/dev/null || true); do
        case "$_pending" in
            network)  network_changed=1 ;;
            wireless) wireless_changed=1 ;;
        esac
    done
    apply_args=""
    [ "$network_changed" -eq 1 ] && apply_args="network"
    if [ "$wireless_changed" -eq 1 ]; then
        apply_args="${apply_args:+$apply_args }wireless"
    fi
    if [ -n "$apply_args" ]; then
        # Applying network or wireless can sever an SSH session over the bond,
        # so queue it in /tmp for lan-guard.sh (which already runs every 2m).
        if ! write_pending_atomic "$apply_args"; then
            echo "FAILED to record pending apply state at $APPLY_PENDING" >&2
            log_msg "FAILED to record pending apply state at $APPLY_PENDING"
            exit 1
        fi
        rm -f "$APPLY_FAILED"
        echo "queued router apply for lan-guard: $apply_args"
        log_msg "queued router apply for lan-guard: $apply_args"
        [ "$failed" -eq 0 ] || exit 1
        exit 0
    fi
    /etc/init.d/dnsmasq reload  >/dev/null 2>&1
    /etc/init.d/firewall reload >/dev/null 2>&1
    /etc/init.d/zippie restart  >/dev/null 2>&1
    sleep 6
    health_rc=0
    if [ -x "$HEALTH" ]; then
        "$HEALTH" || health_rc=$?
    fi
    [ "$failed" -eq 0 ] && [ "$health_rc" -eq 0 ]
    ;;

apply-net)
    shift
    do_net=0
    do_wifi=0
    for what in "$@"; do
        case "$what" in
            network)  do_net=1 ;;
            wireless) do_wifi=1 ;;
        esac
    done
    run_args=""
    [ "$do_net" -eq 1 ] && run_args="network"
    if [ "$do_wifi" -eq 1 ]; then
        run_args="${run_args:+$run_args }wireless"
    fi
    if [ -z "$run_args" ]; then
        exit 0
    fi
    log_msg "applying reverted settings: $run_args"
    apply_rc=0
    if [ "$do_net" -eq 1 ]; then
        reload_with_retry /etc/init.d/network reload || apply_rc=3
    fi
    if [ "$do_wifi" -eq 1 ]; then
        reload_with_retry wifi reload || apply_rc=3
    fi
    /etc/init.d/dnsmasq reload  >/dev/null 2>&1 || true
    /etc/init.d/firewall reload >/dev/null 2>&1 || true
    /etc/init.d/zippie restart  >/dev/null 2>&1 || true
    sleep 6
    if [ -x "$HEALTH" ]; then
        if out=$("$HEALTH" 2>&1); then
            log_msg "post-apply LAN check healthy: $out"
        else
            log_msg "post-apply LAN check UNHEALTHY: $out"
        fi
    fi
    # 3 = done, but a reload failed and the old settings may still run.
    exit "$apply_rc"
    ;;

show)
    [ -d "$SNAP" ] || { echo "no snapshot at $SNAP"; exit 1; }
    cat "$SNAP/MANIFEST" 2>/dev/null
    echo "--- files ---"
    ls -la "$SNAP" | grep -v MANIFEST
    echo "--- differs from live? ---"
    for f in $FILES; do
        b=$(basename "$f")
        [ -f "$SNAP/$b" ] || continue
        if cmp -s "$SNAP/$b" "$f"; then echo "  same     $f"; else echo "  DIFFERS  $f"; fi
    done
    ;;

*) usage ;;
esac
