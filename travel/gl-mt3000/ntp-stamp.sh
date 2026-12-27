#!/bin/sh
# Record wall time and boot time when the time client says the clock is synced.
# /var/run is emptied on boot, so a stamp cannot outlive the boot it measured.
#
# Hotplug sources this file. $1 is the subsystem name ("ntp"), not a path,
# so the stamp path is never taken from $1. A test sets
# ZIPPIE_NTP_STAMP_PATH. Unset, the stamp is /var/run/zippie-ntp-stamp.
#
# Which events count, from the client's networking/ntpd.c as shipped (1.36.1):
# - "step" runs after settimeofday. The client then forces stratum to 16 and
#   only then runs the script, so a step always carries stratum 16. That 16
#   means the stratum was cleared after the step. The action is the sync.
# - "stratum" runs only when the offset stayed inside the step threshold and
#   the stratum becomes the peer's plus one. A packet with stratum above 15
#   is rejected, so a peer at 15 is the top and this value is then 16. 16 is
#   this client's unsynced metric, so a stratum event at 16 is not a sync.
#   The values that are a sync are 1..15.
# - "unsync" runs after stratum is set to 16 because no peer answered.
# - "periodic" runs on a poll timeout, about every 11 minutes, and can still
#   carry the old stratum after somebody else stepped the clock. Writing then
#   would record that step as if the client had made it. It is not a sync.
# Step and stratum can start about 0.002s apart, so the temporary name is
# per process.
set -u

out=${ZIPPIE_NTP_STAMP_PATH:-/var/run/zippie-ntp-stamp}
action=${ACTION:-}

case "$action" in
step) ;;
stratum)
	stratum=${stratum:-}
	case "$stratum" in
	"" | *[!0-9]*) exit 0 ;;
	esac
	# 0 is not a stratum this event sets (a peer at 0 is rejected) and 16 is
	# the unsynced metric, including a peer at 15.
	[ "$stratum" -ge 1 ] && [ "$stratum" -le 15 ] || exit 0
	;;
*) exit 0 ;;
esac

wall=$(date +%s) || exit 0
read -r boot _ < /proc/uptime || exit 0
[ -n "$boot" ] || exit 0
dir=$(dirname "$out")
tmp="$dir/zippie-ntp-stamp.$$.new"
if ! printf '%s %s\n' "$wall" "$boot" > "$tmp"; then
	rm -f "$tmp"
	exit 0
fi
if ! mv "$tmp" "$out"; then
	rm -f "$tmp"
	exit 0
fi
