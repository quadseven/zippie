#!/bin/sh
# Compare sysupgrade -l to every retained runtime file, including symlinks.
set -eu
root=$1
inventory=$2
cd "$root"
for path in etc/zippie/muster/device.crt etc/zippie/muster/device.key \
    etc/init.d/zippie-recover etc/rc.d/S98zippie-recover etc/sysupgrade.conf \
    etc/zippie-boot/recover.py etc/zippie-boot/musterwrt.py etc/zippie-boot/base \
    etc/zippie-boot/release.zip etc/zippie-boot/release.sha256 \
    opt/python/bin/python3 usr/bin/python3; do
    [ -e "$path" ] || exit 1
    grep -Fxq "/$path" "$inventory" || exit 1
done
# New installations may have no paired phones. Once a device store exists,
# losing the original write credential strands every returning companion.
state=etc/zippie/state
if [ -e "$state/device_keys.json" ]; then
    [ -s "$state/console_token" ] && [ -s "$state/device_keys.json" ] || exit 1
fi
for name in console_token device_keys.json legs.json usage.json; do
    [ -e "$state/$name" ] || continue
    grep -Fxq "/$state/$name" "$inventory" || exit 1
done
files=$(mktemp)
trap 'rm -f "$files"' EXIT
find opt/python etc/zippie-boot etc/zippie/muster \( -type f -o -type l \) > "$files"
awk 'NR==FNR {saved[$0]=1; next} !("/" $0 in saved) {exit 1}' "$inventory" "$files"
