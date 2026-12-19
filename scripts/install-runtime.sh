#!/usr/bin/env bash
# Install the router's pinned Python runtime from travel/gl-mt3000/runtime.lock (#599).
#
#   scripts/install-runtime.sh <host>
#
# Builds the runtime on this machine (download to a cache, verify every sha256,
# prune, unpack the pinned wheels into site-packages), stages it in RAM on the
# router, runs the agent's import check and an HTTPS request there, and only then
# swaps it into /opt/python and points /usr/bin/python3 at it. A failed check
# leaves whatever runtime was there before. Safe to re-run: a router already on
# the locked build is reported current and left alone.
#
# Not every firmware needs this. Stock OpenWrt has a supported python3 in its
# feeds; the vendor firmware has none, and its frozen feed only offers an
# end-of-life one. scripts/deploy-openwrt.sh skips the feed's python3-* packages
# once /opt/python is present, so it never installs a second interpreter over
# the link.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCK="${REPO_ROOT}/travel/gl-mt3000/runtime.lock"
CACHE="${ZIPPIE_RUNTIME_CACHE:-${XDG_CACHE_HOME:-${HOME}/.cache}/zippie-runtime}"
HOST="${1:-}"
[[ -n "${HOST}" ]] || { sed -n 2,4p "${BASH_SOURCE[0]}" >&2; exit 2; }

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }
read -r -a SSH_EXTRA <<< "${ZIPPIE_SSH_OPTS:-}"
ssh_run() { ssh -o ConnectTimeout=15 -o BatchMode=yes ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" "$@"; }
sha256_stdin() { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi | cut -d' ' -f1; }
sha256_of() { sha256_stdin < "$1"; }

lock_value() { grep -E "^$1=" "${LOCK}" | head -1 | cut -d= -f2-; }
PYTHON_VERSION="$(lock_value PYTHON_VERSION)"
PYTHON_URL="$(lock_value PYTHON_URL)"
PYTHON_SHA256="$(lock_value PYTHON_SHA256)"
[[ -n "${PYTHON_VERSION}" && -n "${PYTHON_URL}" && -n "${PYTHON_SHA256}" ]] || die "${LOCK} lacks PYTHON_VERSION, PYTHON_URL or PYTHON_SHA256"
# The lock's own hash of everything that goes into the build. The router keeps it
# next to the runtime, so "current" means the same inputs, not just the same version.
LOCK_ID="$(grep -E '^(PYTHON_|WHEEL=|PRUNE=)' "${LOCK}" | sha256_stdin | cut -c1-16)"

say "runtime on ${HOST}"
ssh_run true || die "cannot connect to root@${HOST} with SSH key auth (BatchMode=yes).
  Install your SSH public key in /etc/dropbear/authorized_keys on ${HOST} first
  (see travel/gl-mt3000/README.md), or pass an explicit key via ZIPPIE_SSH_OPTS=\"-i <key>\"."
have_id="$(ssh_run 'cat /opt/python/.lock-id 2>/dev/null' || true)"
have_link="$(ssh_run 'readlink /usr/bin/python3 2>/dev/null' || true)"
if [[ "${have_id}" == "${LOCK_ID}" && "${have_link}" == "/opt/python/bin/python3" ]]; then
  echo "  current: Python $(ssh_run 'python3 -c "import platform; print(platform.python_version())"'), lock ${LOCK_ID}"
  exit 0
fi
echo "  installed lock: ${have_id:-none}; /usr/bin/python3 -> ${have_link:-nothing}"
echo "  wanted lock:    ${LOCK_ID} (Python ${PYTHON_VERSION})"

fetch() {  # fetch <url> <sha256> -> prints the cached path
  local url="$1" want="$2" out
  out="${CACHE}/${want}"
  if [[ ! -f "${out}" || "$(sha256_of "${out}")" != "${want}" ]]; then
    mkdir -p "${CACHE}"
    curl -sfL --retry 3 -o "${out}.part" "${url}" || die "download failed: ${url}"
    mv "${out}.part" "${out}"
  fi
  [[ "$(sha256_of "${out}")" == "${want}" ]] || { rm -f "${out}"; die "sha256 mismatch for ${url}"; }
  printf '%s\n' "${out}"
}

say "building the runtime locally"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
archive="$(fetch "${PYTHON_URL}" "${PYTHON_SHA256}")"
echo "  interpreter: sha256 verified"
tar xzf "${archive}" -C "${WORK}"
[[ -x "${WORK}/python/bin/python3" ]] || die "the archive has no python/bin/python3"
(
  cd "${WORK}/python"
  while IFS= read -r pattern; do
    # Unquoted on purpose: PRUNE entries may be globs. Missing paths are fine.
    # shellcheck disable=SC2086
    rm -rf -- ${pattern}
  done < <(grep -E '^PRUNE=' "${LOCK}" | cut -d= -f2-)
)
SITE="$(cd "${WORK}/python" && ls -d lib/python3.*/site-packages)"
while read -r sha url; do
  whl="$(fetch "${url}" "${sha}")"
  ( cd "${WORK}/python/${SITE}" && unzip -qo "${whl}" )
  echo "  wheel: ${url##*/} sha256 verified"
done < <(grep -E '^WHEEL=' "${LOCK}" | cut -d= -f2-)
printf '%s\n' "${LOCK_ID}" > "${WORK}/python/.lock-id"
echo "  size: $(du -sh "${WORK}/python" | cut -f1)"

say "staging beside /opt/python on ${HOST}"
# A run that died mid-stage leaves these; they hold overlay space the check below counts.
ssh_run 'rm -rf /opt/python.new /opt/python.old /opt/zippie-runtime.stage' || die "could not clear old staging on ${HOST}. Nothing has been changed."
free_kb="$(ssh_run "df -k /overlay | awk 'NR==2 {print \$4}'")"
need_kb="$(du -sk "${WORK}/python" | cut -f1)"
(( free_kb > need_kb * 2 )) || die "${HOST} has ${free_kb} KB free on /overlay and the runtime needs ${need_kb} KB (twice that during the swap). Nothing has been changed."
# Staged under /opt, root-only and on the same filesystem as the live runtime, so the
# swap is a rename and no path in a world-writable directory is ever executed.
# COPYFILE_DISABLE stops macOS tar adding ._ metadata entries beside python/.
COPYFILE_DISABLE=1 tar czf - -C "${WORK}" python | ssh_run 'set -e; rm -rf /opt/python.new /opt/zippie-runtime.stage; mkdir -p /opt; mkdir -m 700 /opt/zippie-runtime.stage; tar xzf - -C /opt/zippie-runtime.stage; mv /opt/zippie-runtime.stage/python /opt/python.new; rm -rf /opt/zippie-runtime.stage' \
  || { ssh_run 'rm -rf /opt/python.new /opt/zippie-runtime.stage' || true; die "could not copy the runtime to ${HOST}. Nothing has been changed."; }
CHECK='import sys, ssl, logging, urllib.request, email, codecs, json, hashlib, hmac, secrets, sqlite3, ctypes
codecs.lookup("idna")
import nacl.secret, nacl.utils
assert nacl.secret.SecretBox(nacl.utils.random(32)).encrypt(b"x")
assert urllib.request.urlopen("https://downloads.openwrt.org/", timeout=15).status == 200
import importlib, pathlib
dynload = pathlib.Path(sys.prefix, "lib", "python%d.%d" % sys.version_info[:2], "lib-dynload")
mods = sorted({so.name.split(".")[0] for so in dynload.glob("*.so")})
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except ImportError as e:
        bad.append("%s: %s" % (m, e))
assert mods and not bad, bad
print(sys.version.split()[0], ssl.OPENSSL_VERSION, "and %d compiled modules import" % len(mods))'
staged="$(printf '%s\n' "${CHECK}" | ssh_run '/opt/python.new/bin/python3 -')" \
  || { ssh_run 'rm -rf /opt/python.new' || true; die "the staged runtime failed its import or HTTPS check on ${HOST}. Nothing has been changed."; }
echo "  staged runtime passes: ${staged}"

say "swapping into /opt/python"
ssh_run 'set -e
rm -rf /opt/python.old
[ -d /opt/python.new ]
[ -d /opt/python ] && mv /opt/python /opt/python.old
mv /opt/python.new /opt/python
ln -sf /opt/python/bin/python3 /usr/bin/python3
ln -sf /opt/python/bin/python3 /usr/bin/python
rm -rf /opt/python.old' || die "the swap failed on ${HOST}; check /opt/python, /opt/python.new and /opt/python.old by hand"

got="$(printf '%s\n' "${CHECK}" | ssh_run 'python3 -')" || die "python3 on ${HOST} fails the check after the swap"
[[ "$(ssh_run 'cat /opt/python/.lock-id')" == "${LOCK_ID}" ]] || die "the lock id did not read back"
[[ "$(ssh_run 'readlink /usr/bin/python3')" == "/opt/python/bin/python3" ]] || die "/usr/bin/python3 does not point at /opt/python"
echo "  python3 -> /opt/python: ${got}; lock ${LOCK_ID}"
