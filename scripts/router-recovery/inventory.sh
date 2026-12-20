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

# Validate with the pinned agent's own reader. Never ask the running agent
# for a token here. That would silently generate a replacement on failure.
python3 -I - "$state" >/dev/null 2>&1 <<'PY'
import hashlib
import sys
from pathlib import Path

state = Path(sys.argv[1])
token = state / "console_token"
if token.exists() and not token.read_text().strip():
    sys.exit(1)
if (state / "device_keys.json").exists():
    archive = Path("etc/zippie-boot/release.zip")
    pin = archive.with_suffix(".sha256").read_text().strip()
    if hashlib.sha256(archive.read_bytes()).hexdigest() != pin:
        sys.exit(1)
    sys.path.insert(0, str(archive.resolve()) + "/opt/zippie-agent")
    from zippie.device_keys import DeviceKeys
    if not DeviceKeys(state).roster():
        sys.exit(1)
PY
