#!/bin/sh
# Mirror the router panel's client aliases (gl-client) into dnsmasq DHCP host
# names, so the lease file - which the resolver client reads for client
# discovery - carries a real name for every aliased device. Owns only the
# dhcp host sections it creates (named zname_<mac>); never touches others.
# No fixed IP is assigned. Exit 0 when nothing changed, 0 after a reload,
# non-zero on failure.
set -u
TAG=zname_
want=$(mktemp) || exit 1
trap 'rm -f "$want"' EXIT
count=$(uci -q show gl-client | grep -c '^gl-client\.@client\[[0-9]*\]=client$')
i=0
while [ "$i" -lt "$count" ]; do
	mac=$(uci -q get "gl-client.@client[$i].mac" || true)
	alias=$(uci -q get "gl-client.@client[$i].alias" || true)
	i=$((i + 1))
	[ -n "$mac" ] && [ -n "$alias" ] || continue
	m=$(echo "$mac" | tr 'A-F' 'a-f')
	echo "$m" | grep -qE '^([0-9a-f]{2}:){5}[0-9a-f]{2}$' || continue
	n=$(echo "$alias" | tr 'A-Z' 'a-z' | sed -e 's/[^a-z0-9]\{1,\}/-/g' -e 's/^-*//' -e 's/-*$//' | cut -c1-55 | sed 's/-*$//')
	[ -n "$n" ] || continue
	# A name already used gets the MAC's last two octets appended.
	if grep -q " $n\$" "$want"; then n="$n-$(echo "$m" | cut -d: -f5,6 | tr -d :)"; fi
	echo "$m $n" >>"$want"
done
changed=0
# Remove owned sections whose MAC no longer has an alias.
for s in $(uci -q show dhcp | sed -n "s/^dhcp\.\($TAG[0-9a-f]*\)=host\$/\1/p"); do
	m=$(uci -q get "dhcp.$s.mac" | tr 'A-F' 'a-f')
	grep -q "^$m " "$want" || { uci delete "dhcp.$s"; changed=1; }
done
while read -r m n; do
	s="$TAG$(echo "$m" | tr -d :)"
	[ "$(uci -q get "dhcp.$s.name")" = "$n" ] && [ "$(uci -q get "dhcp.$s.mac" | tr 'A-F' 'a-f')" = "$m" ] && continue
	uci set "dhcp.$s=host" && uci set "dhcp.$s.mac=$m" && uci set "dhcp.$s.name=$n" || exit 2
	changed=1
done <"$want"
[ "$changed" = 1 ] || exit 0
uci commit dhcp || exit 3
"${ZIPPIE_DNSMASQ_INIT:-/etc/init.d/dnsmasq}" reload || exit 4
logger -t zippie-client-names "synced $(wc -l <"$want") client names"
