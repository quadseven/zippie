#!/bin/sh
# After a start of the router, devices wait for the bond instead of going out beside it.
#
#   boot-wait.sh boot     called by zippie.init, only at a start of the router
#   boot-wait.sh phones   keeps the hardware addresses of the relay phones (cron)
#
# Until the bond carries, a device behind the router would use the plain uplink, outside
# the tunnel. That is refused here for WAIT_S seconds at most, counted from the moment
# the uplink is there. The first of these ends it: the bond carries, the router's
# repeater reports a sign-in page, the time is over. A later outage is not touched.
#
# THE WAY OPENS WITHOUT US. The refusal hangs on an entry in the kernel that runs out by
# itself after LEASE_S, and this script renews it. If the script dies, or everything
# else does, the devices are out after LEASE_S at the latest. It is a table of its own,
# so a reload of the router's firewall neither removes nor breaks it.
#
# RELAY PHONES ARE LEFT OUT. A phone that finds no internet may give up the Wi-Fi, and
# then the bond loses the very leg it waits for (#109).
set -u

WAIT_S="${ZIPPIE_BOOT_WAIT_S:-45}"
LEASE_S=15
# Without any uplink nobody can go out, so waiting costs nothing. But not for ever.
GIVE_UP_S=300
# A start by hand long after the router's own is no start of the router.
FRESH_S=300
TABLE="inet zippie_boot_wait"
INSIDE="br-lan br-guest br-iot"
UPTIME="${ZIPPIE_BOOT_WAIT_UPTIME:-/proc/uptime}"
PHONES="${ZIPPIE_BOOT_WAIT_PHONES:-/etc/zippie/state/relay-phones}"
STATUS="${ZIPPIE_BOOT_WAIT_STATUS:-/run/zippie/status.json}"
CARRYING="${ZIPPIE_CARRYING_LIB:-/etc/zippie/carrying.sh}"

say() { logger -t zippie-boot-wait "$*"; }

now() {
  read -r _up _rest < "$UPTIME" || return 1
  echo "${_up%%.*}"
}

phones() { grep -oE '^([0-9a-f]{2}:){5}[0-9a-f]{2}$' "$PHONES" 2>/dev/null; }

refuse() {
  {
    # Declared first, so that the delete never fails: the usual way to replace a table.
    printf 'table %s\ndelete table %s\ntable %s {\n' "$TABLE" "$TABLE" "$TABLE"
    echo '  set waiting { type ifname; flags timeout; }'
    echo '  chain forward {'
    echo '    type filter hook forward priority -1; policy accept;'
    for mac in $(phones); do echo "    ether saddr $mac accept"; done
    echo '    oifname "pb*" accept'
    echo '    oifname "br-*" accept'
    echo '    oifname "tailscale*" accept'
    echo '    iifname @waiting counter reject'
    echo '  }'
    echo '}'
  } | nft -f -
}

renew() {
  # Emptied and filled in one step. Adding an entry that is there would keep its old end.
  {
    echo "flush set $TABLE waiting"
    for bridge in $INSIDE; do echo "add element $TABLE waiting { \"$bridge\" timeout ${1}s }"; done
  } | nft -f -
}

open_up() {
  # shellcheck disable=SC2086 # two words: the family and the name
  nft delete table $TABLE 2>/dev/null
}

uplink() { ip route show default 2>/dev/null | grep -v ' dev pb' | grep -q ' dev '; }

bond_carries() {
  ip route show default 2>/dev/null | grep -q ' dev pb' && any_leg_carrying
}

sign_in_page() {
  timeout 3 ubus call repeater status 2>/dev/null | grep -Eq '"portal": *true'
}

wait_for_the_bond() {
  start=$(now) || return 0
  [ "$start" -le "$FRESH_S" ] || return 0
  [ -r "$CARRYING" ] || { say "no $CARRYING, so devices do not wait"; return 0; }
  # shellcheck disable=SC1090
  . "$CARRYING"
  trap open_up EXIT
  trap 'exit 0' TERM INT HUP
  if ! refuse || ! renew "$LEASE_S"; then
    say "the rule could not be set, so devices do not wait"
    return 0
  fi

  end=
  why=
  while :; do
    t=$(now) || { why="the clock could not be read"; break; }
    if [ -z "$end" ] && uplink; then end=$((t + WAIT_S)); fi
    left=$((${end:-$((start + GIVE_UP_S))} - t))
    if [ "$left" -le 0 ]; then why="the time is over"; break; fi
    if bond_carries; then why="the bond carries"; break; fi
    if sign_in_page; then why="there is a sign-in page"; break; fi
    [ "$left" -lt "$LEASE_S" ] || left=$LEASE_S
    renew "$left" || { why="the rule could not be renewed"; break; }
    sleep 1
  done
  open_up
  say "devices waited $((${t:-$start} - start)) s after the service started: $why"
}

# Written only when a phone is new: this is flash. A phone keeps one address for each
# Wi-Fi network, so the list stays short; the newest 16 are kept.
remember_phones() {
  hosts=$(python3 - "$STATUS" <<'PY' 2>/dev/null
import json, sys
for path in json.load(open(sys.argv[1])).get("paths", []):
    host = (path.get("relay_endpoint") or "").rpartition(":")[0]
    if host:
        print(host)
PY
  ) || return 0
  new=
  for host in $hosts; do
    mac=$(ip neigh show 2>/dev/null | grep "^$host " | grep -oE '([0-9a-f]{2}:){5}[0-9a-f]{2}' | head -n 1)
    [ -n "$mac" ] || continue
    phones | grep -qx "$mac" || new="$new$mac
"
  done
  [ -n "$new" ] || return 0
  mkdir -p "$(dirname "$PHONES")" || return 1
  { phones; printf '%s' "$new"; } | tail -n 16 > "$PHONES.new" &&
    chmod 600 "$PHONES.new" && mv "$PHONES.new" "$PHONES"
}

case "${1:-}" in
  boot) wait_for_the_bond ;;
  phones) remember_phones ;;
  *) echo "usage: $0 boot|phones" >&2; exit 2 ;;
esac
