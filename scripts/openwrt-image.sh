#!/usr/bin/env bash
# Fetch a stock OpenWrt image and prove it is the one this repo pins.
#
#   scripts/openwrt-image.sh router [DIR]   the flash image for the travel router
#   scripts/openwrt-image.sh vm     [DIR]   the aarch64 rootfs the proof runs on
#
# Prints the path of the verified file on its last line. DIR defaults to a new
# temporary directory.
#
# TWO CHECKS, because they answer different questions. The sha256 pinned below
# says "this is the file the runbook names": a changed value is a reviewed diff.
# The release's own sha256sums, fetched from the same server, says the pinned
# value is the one upstream published. A download that fails either check is
# deleted.
#
# The image is an official, unmodified OpenWrt release. Nothing from the
# router's previous firmware is used or needed.
#
# TO MOVE TO A NEW RELEASE: change RELEASE and the two pinned hashes together,
# run `router` and `vm`, then re-run the proof in
# docs/rebuild-from-clean-openwrt.md. Stay on a series that still uses opkg:
# the deploy installs packages with it, and 25.12 moved to apk.
set -euo pipefail

RELEASE=24.10.8
BASE="https://downloads.openwrt.org/releases/${RELEASE}/targets"

ROUTER_TARGET="mediatek/filogic"
ROUTER_FILE="openwrt-${RELEASE}-mediatek-filogic-glinet_gl-mt3000-squashfs-sysupgrade.bin"
ROUTER_SHA256="243aca6136dad4d56915d47fbf8eff344588389639cc7421fccde90ddb7286cb"

VM_TARGET="armsr/armv8"
VM_FILE="openwrt-${RELEASE}-armsr-armv8-rootfs.tar.gz"
VM_SHA256="eab7e31f508ff0af1d47afc779eb08f237bb0f1cec5014592afe4893a06318a3"

die() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }

sha256_of() {
  if sha256sum /dev/null >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

WHAT="${1:-}"
case "${WHAT}" in
  router) TARGET="${ROUTER_TARGET}"; FILE="${ROUTER_FILE}"; WANT="${ROUTER_SHA256}" ;;
  vm)     TARGET="${VM_TARGET}";     FILE="${VM_FILE}";     WANT="${VM_SHA256}" ;;
  *) echo "usage: $0 router|vm [DIR]" >&2; exit 2 ;;
esac
DIR="${2:-$(mktemp -d)}"
mkdir -p "${DIR}"

curl -fsSL -o "${DIR}/${FILE}" "${BASE}/${TARGET}/${FILE}" || die "download failed: ${BASE}/${TARGET}/${FILE}"
got="$(sha256_of "${DIR}/${FILE}")"
if [[ "${got}" != "${WANT}" ]]; then
  rm -f "${DIR}/${FILE}"
  die "sha256 ${got} is not the pinned ${WANT}. The file was deleted."
fi

upstream="$(curl -fsSL "${BASE}/${TARGET}/sha256sums" | awk -v f="*${FILE}" '$2 == f {print $1}')"
if [[ "${upstream}" != "${WANT}" ]]; then
  rm -f "${DIR}/${FILE}"
  die "upstream sha256sums says '${upstream}', not the pinned ${WANT}. The file was deleted."
fi

echo "release   ${RELEASE}" >&2
echo "url       ${BASE}/${TARGET}/${FILE}" >&2
echo "sha256    ${got} (matches the pin and upstream)" >&2
echo "${DIR}/${FILE}"
