#!/bin/sh
# Refuse listed client MACs on the guest radios. The vendor driver's config
# path has no MAC filter, so this applies the driver's runtime access list
# and is re-run by the net hotplug hook whenever a guest radio comes up.
# List: one MAC per line in /etc/zippie/guest-deny.list ('#' comments).
set -u
LIST=${ZIPPIE_GUEST_DENY_LIST:-/etc/zippie/guest-deny.list}
IFACES=${ZIPPIE_GUEST_IFACES:-rax1 ra1}
[ -r "$LIST" ] || exit 0
macs=$(sed -e 's/#.*//' "$LIST" | tr 'a-f' 'A-F' | grep -oE '^ *([0-9A-F]{2}:){5}[0-9A-F]{2}' | tr -d ' ')
[ -n "$macs" ] || exit 0
rc=0
for i in $IFACES; do
	[ -d "/sys/class/net/$i" ] || continue
	iwpriv "$i" set AccessPolicy=2 >/dev/null || { logger -t zippie-guest-deny "AccessPolicy failed on $i"; rc=1; continue; }
	for m in $macs; do
		iwpriv "$i" set ACLAddEntry="$m" >/dev/null || { logger -t zippie-guest-deny "ACLAddEntry failed on $i"; rc=1; }
		iwpriv "$i" set DisConnectSta="$m" >/dev/null 2>&1 || true
	done
done
logger -t zippie-guest-deny "applied $(echo "$macs" | wc -l) entries on: $IFACES (rc=$rc)"
exit $rc
