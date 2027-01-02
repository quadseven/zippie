#!/usr/bin/env bash
# Deploy the bond agent to an OpenWrt router (GL-MT3000 "travel-router") and PROVE it
# landed.
#
# Why this exists
# ---------------
# The agent was deployed by hand, one `tar | ssh` at a time, and drifted. On
# 2026-08-06 six of nineteen modules on the router differed from the repo, the
# deployed `telemetry.py` was three days stale and owned by uid 501, and five
# metrics that shipped Datadog monitors already queried were simply not being
# emitted. One of those monitors had been in Alert for days as a direct result.
# `/api/status` reported `"version": "0.1.0"` throughout, because that string is
# a hand-edited constant and cannot be wrong.
#
# So this script's job is not "copy files". It is:
#   1. refuse to deploy something you cannot identify later,
#   2. copy,
#   3. prove the bytes on the router equal the bytes here,
#   4. restart,
#   5. prove the RUNNING agent reports the fingerprint we just installed,
#   6. and only then record what landed, once the router can no longer revert it.
#
# Steps 3 and 5 are the point. Step 6 is LAST on purpose - see "record what we
# did" at the bottom, and zippie#21. `scp` does not work against this device at all
# (dropbear ships no SFTP server and OpenSSH 9+ scp speaks SFTP), so everything
# goes through `tar` over a pipe, where a short write is silent.
#
# Usage
#   scripts/deploy-openwrt.sh <host>              deploy and verify
#   scripts/deploy-openwrt.sh <host> --dry-run    show what would change
#   scripts/deploy-openwrt.sh <host> --prune      also remove modules the repo
#                                                 no longer has
#   scripts/deploy-openwrt.sh <host> --allow-dirty
#   scripts/deploy-openwrt.sh <host> --no-pretest-rollback
#   scripts/deploy-openwrt.sh <host> --reinstall  install even when the router
#                                                 already runs exactly this
#   scripts/deploy-openwrt.sh <host> --identity FILE   a freshly flashed router
#                                                 has no identity values to
#                                                 preserve; see
#                                                 docs/rebuild-from-clean-openwrt.md
#   scripts/deploy-openwrt.sh <host> --client-bundle FILE
#                                                 extract home.endpoint and
#                                                 home.server_public_key from
#                                                 client.json for fresh routers
#                                                 that do not need lan_endpoints
#
# THIS RESTARTS THE BOND on a live travel router. Do not run it against a
# router someone is currently driving behind. The one exception is a router that
# already holds everything this commit would install: it is read, left alone, and
# the script says "nothing to install" (#170, scripts/lib/already-installed.sh).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG_SRC="${REPO_ROOT}/travel/bond-agent/zippie"
REMOTE_ROOT=/opt/zippie-agent
REMOTE_PKG="${REMOTE_ROOT}/zippie"
STAMP=/etc/zippie/build.json
# WHERE THE ROLLBACK SAYS IT FIRED. Append-only, on overlayfs, so a reboot
# cannot erase the record of a rescue - see travel/gl-mt3000/deploy-rollback.sh
# and zippie#5, where a rollback that worked perfectly was diagnosed as broken
# because the only evidence it left was a file in /tmp.
FIRED_MARKER=/etc/zippie/state/deploy-rollback.fired
# What the rehearsal of the rollback found. The same script writes it.
REHEARSED=/etc/zippie/state/deploy-rollback.rehearsed
CONFIG_SRC="${REPO_ROOT}/travel/gl-mt3000/zippie.toml"
REMOTE_CONFIG=/etc/zippie/zippie.toml
STATUS_URL=http://127.0.0.1:8787/api/status

HOST=""
DRY_RUN=0
PRUNE=0
ALLOW_DIRTY=0
REINSTALL=0
# ON BY DEFAULT, and the default is the whole point. A rollback that has never
# executed is an assumption, not a fallback, and the two incidents this script
# carries scars from were both "the failsafe was armed" - once with nothing
# scheduled at all (2026-08-24, 45 minutes stopped, power-cycled by hand) and
# once with a rescue that fired and could not be seen (2026-08-29). Opting out
# is for a human at the router who can reach it if it goes dark.
PRETEST=1
# A file carrying the identity values the repo scrubs, for a router that has
# none of its own to preserve: one freshly flashed from stock OpenWrt. Same TOML
# shape as the live config (server_public_key, endpoint, optional lan_endpoints).
IDENTITY_FILE=""
CLIENT_BUNDLE_FILE=""
# The router's complete login key set: an authorized_keys file kept in the
# operator's secret store, never in this repository (the comments name the
# estate's machines). ZIPPIE_AUTHORIZED_KEYS_FILE is the same thing for CI.
SSH_KEYS_FILE="${ZIPPIE_AUTHORIZED_KEYS_FILE:-}"

while [[ $# -gt 0 ]]; do
  arg="$1"; shift
  case "${arg}" in
    --identity) [[ $# -gt 0 ]] || { echo "--identity needs a file" >&2; exit 2; }
                IDENTITY_FILE="$1"; shift ;;
    --client-bundle) [[ $# -gt 0 ]] || { echo "--client-bundle needs a file" >&2; exit 2; }
                     CLIENT_BUNDLE_FILE="$1"; shift ;;
    --ssh-keys) [[ $# -gt 0 ]] || { echo "--ssh-keys needs a file" >&2; exit 2; }
                SSH_KEYS_FILE="$1"; shift ;;
    --dry-run)     DRY_RUN=1 ;;
    --prune)       PRUNE=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --no-pretest-rollback) PRETEST=0 ;;
    --reinstall)   REINSTALL=1 ;;
    -*)            echo "unknown flag: ${arg}" >&2; exit 2 ;;
    *)             HOST="${arg}" ;;
  esac
done

if [[ -n "${IDENTITY_FILE}" && -n "${CLIENT_BUNDLE_FILE}" ]]; then
  echo "cannot pass both --identity and --client-bundle" >&2
  exit 2
fi

if [[ -z "${HOST}" ]]; then
  echo "usage: $0 <host> [--dry-run] [--prune] [--allow-dirty] [--no-pretest-rollback] [--reinstall] [--identity FILE | --client-bundle FILE] [--ssh-keys FILE]" >&2
  exit 2
fi

# What the router needs beyond the agent package itself. Named here rather than
# in a human's memory: the 2026-08-16 outage was one unrun `enable`, and the only
# durable fix for "somebody forgets a step" is that the step is in the script.
#
# The list lives in travel/gl-mt3000/packages.list so that the first-boot script
# that prepares a freshly flashed router installs the same set. Comments and
# blank lines are skipped.
PACKAGES_LIST="${REPO_ROOT}/travel/gl-mt3000/packages.list"
if [[ -z "${REQUIRED_PKGS:-}" ]]; then
  [[ -f "${PACKAGES_LIST}" ]] || { echo "missing ${PACKAGES_LIST}" >&2; exit 2; }
  REQUIRED_PKGS="$(grep -vE '^[[:space:]]*(#|$)' "${PACKAGES_LIST}" | tr '\n' ' ')"
fi

# Shell helpers that live in /etc/zippie. The watchdog is in here, so a stale
# copy is a router that tears itself down for the wrong reason.
# carrying.sh is SOURCED by watchdog.sh and lan-guard.sh, not run on its own.
# Both fall back to "not carrying" if it is missing, so a deploy that dropped it
# would leave them permanently inert rather than dangerous - but inert is still
# wrong, and the md5 check below is what makes its absence impossible to miss.
# autotest*.sh are INSTALLED BUT NEVER ARMED by a deploy. They take the
# ethernet away, and a deploy that started doing that on its own would turn
# shipping a change into an outage on someone's only uplink. Arming is an
# explicit act - see docs/coldboot-testing.md.
HELPER_SCRIPTS=(watchdog.sh lan-guard.sh lan-health.sh config-snapshot.sh
                m2000-join.sh carrying.sh
                autotest.sh autotest-arm.sh coldboot-trace.sh drift-check.sh
                muster-refresh.sh identity-check.sh agent-keeper.sh boot-record.sh boot-wait.sh)

# OUR CRON LINES, ONCE. The table is written from this list and compared with it, so
# a new line needs no second place. CRON_OURS finds every line that names one of our
# scripts: the write replaces them all, and other people's lines stay as they are.
CRON_OURS='zippie/(watchdog|lan-guard|drift-check|muster-refresh|boot-record|boot-wait)\.sh|zippie-client-names'
cron_lines() {
  echo '*/10 * * * * /usr/bin/zippie-client-names >/dev/null 2>&1 # zippie-client-names'
  echo '* * * * * /etc/zippie/watchdog.sh >/dev/null 2>&1 # zippie-watchdog'
  echo '*/2 * * * * /etc/zippie/lan-guard.sh'
  echo '17 4 * * * /etc/zippie/drift-check.sh >/dev/null 2>&1 # zippie-drift'
  echo '1,6,11,16,21,26,31,36,41,46,51,56 * * * * /etc/zippie/muster-refresh.sh --if-requested >/dev/null 2>&1 # relay-repair'
  echo '4,14,24,34,44,54 * * * * /etc/zippie/boot-record.sh tick >/dev/null 2>&1 # zippie-boot-record'
  echo '* * * * * /etc/zippie/boot-record.sh look >/dev/null 2>&1 # zippie-boot-look'
  echo '9,39 * * * * /etc/zippie/boot-wait.sh phones >/dev/null 2>&1 # zippie-boot-wait'
  echo '23 * * * * /etc/zippie/muster-refresh.sh >/dev/null 2>&1 # zippie-muster'
}

# md5 is spelled differently on macOS and Linux, and this script is run from
# both a laptop and a CI runner.
md5_of() {
  # RUN IT, NOT JUST FIND IT: a Mac can carry a leftover md5sum built for the
  # wrong CPU ("Bad CPU type in executable"), which `command -v` reports as
  # present. Found by the stock-OpenWrt rebuild proof.
  if md5sum /dev/null >/dev/null 2>&1; then md5sum "$1" | cut -d' ' -f1
  else md5 -q "$1"; fi
}

# sha256 likewise. This one must agree with what the AGENT computes over the
# same bytes (`config_fingerprint` in agent.py uses hashlib.sha256), because the
# stamp written here is compared against it to decide `config_matches_deploy`.
sha256_of() {
  if sha256sum /dev/null >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

# ZIPPIE_SSH_OPTS adds ssh options (a port, a key, a known-hosts file) for a
# target that is not reachable as a bare host on port 22, such as the stock
# OpenWrt container that docs/rebuild-from-clean-openwrt.md proves this script
# against. Word-split on purpose; empty means no extra options.
read -r -a SSH_EXTRA <<< "${ZIPPIE_SSH_OPTS:-}"
ssh_run() { ssh -o ConnectTimeout=15 -o BatchMode=yes ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" "$@"; }

# The Go packet engine: engine_arch, build_engine, check_engine_space, ship_engine.
. "${REPO_ROOT}/scripts/lib/ship-engine.sh"

# The bond's shaper script: ship_bond_qos, start_and_check_bond_shaper.
. "${REPO_ROOT}/scripts/lib/ship-bond-qos.sh"

# Whether there is anything to install at all: why_install.
. "${REPO_ROOT}/scripts/lib/already-installed.sh"

# --------------------------------------------------------------- identify it
# A deploy you cannot name later is how the drift started. The commit is
# recorded in the stamp on the router, so `matches_deploy` can be traced back to
# a tree. A dirty tree is allowed but must be explicit, and is recorded as such.
COMMIT="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
# The CONFIG is checked alongside the package, because since #228 the config is
# deployed too. Leaving it out would mean an uncommitted `zippie.toml` could
# reshape the live bond while the stamp recorded a clean commit - the drift this
# whole change exists to make impossible.
if git -C "${REPO_ROOT}" diff --quiet HEAD -- "${PKG_SRC}" "${ENGINE_SRC}" "${CONFIG_SRC}" 2>/dev/null; then
  DIRTY=0
else
  DIRTY=1
  COMMIT="${COMMIT}-dirty"
fi

if [[ "${DIRTY}" -eq 1 && "${ALLOW_DIRTY}" -eq 0 && "${DRY_RUN}" -eq 0 ]]; then
  die "the agent package, its engine or its config has uncommitted changes. Commit them, or
  pass --allow-dirty to deploy anyway (the stamp will record '${COMMIT}')."
fi

# The fingerprint the router MUST report back. Computed by the same code that
# will run there, against the source tree, so the two cannot drift apart.
LOCAL_FP="$(cd "${REPO_ROOT}/travel/bond-agent" && python3 -c '
import sys
from pathlib import Path
sys.path.insert(0, ".")
from zippie import build
print(build.fingerprint(Path("zippie")))
')"
LOCAL_COUNT="$(find "${PKG_SRC}" -maxdepth 1 -name '*.py' | wc -l | tr -d ' ')"

# The config is validated and hashed HERE, before anything is sent, so a
# malformed one fails while the router is still untouched. The agent needs this
# file to start, which makes a truncated or unparseable config a router with no
# agent - and the restart at the end is the worst possible place to learn that.
# This is the parser the agent itself uses (zippie/config.py prefers tomllib and
# falls back to tomli on the router's Python 3.9).
[[ -f "${CONFIG_SRC}" ]] || die "missing ${CONFIG_SRC}"
python3 - "${CONFIG_SRC}" <<'PY' || die "${CONFIG_SRC} is not valid TOML. NOTHING
  was sent - the router is untouched and still running its previous config."
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
with open(sys.argv[1], "rb") as fh:
    tomllib.load(fh)
PY
# ---------------------------------------------------------------------------
# RENDER THE IDENTITY THE REPO DELIBERATELY DOES NOT CARRY, AND REFUSE THE REST.
#
# `travel/gl-mt3000/zippie.toml` is a PUBLIC file describing a PRIVATE router, so
# every value that names this estate is scrubbed out of it. On 2026-08-29 one of
# those scrubbed values reached the router: `server_public_key` arrived as the
# literal `<server-public-key>`, `wg setconf` rejected it, the bond never came
# up, and because zippie owns the router's only default route the box left the
# network. Recovery took physical access.
#
# THE FIX FOR THAT CAUGHT ONE FIELD, AND THE SAME BUG WAS STILL ARMED ONE FIELD
# OVER. Found 2026-08-29 by dry-running this script against the travel router: the repo also
# ships `endpoint = "dns-e.example-home.invalid"` and a `lan_endpoints` block on
# 192.0.2.0/24. `.invalid` is a reserved TLD that can never resolve (RFC 2606)
# and 192.0.2.0/24 is documentation space (RFC 5737) - so a deploy would have
# pointed the bond at a name with no answer. Identical outage, different field,
# and at that time `deploy.travel-router.yml` ran this on every push to main that
# touched travel/. Since #824 a person starts it.
#
# The previous guard could not have caught it, because it looked for the SHAPE
# of one placeholder - `= "<...>"` - and `"dns-e.example-home.invalid"` is not
# that shape. It is not a placeholder at all. It is a scrub.
#
# So there are two mechanisms here and they are deliberately different:
#
#   RENDER, by name. For each field the repo scrubs, take the value the ROUTER
#   already has. The real value never enters git, a GitHub secret, or a runner's
#   memory - the same argument as before, now applied to every such field rather
#   than to the one that happened to bite. Where the router has no value either,
#   the field is REMOVED rather than shipped scrubbed: dropping an optional
#   block restores exactly today's behaviour, and shipping documentation
#   addresses configures something wrong while looking configured.
#
#   REFUSE, by value, over the parsed TOML. A closed list of names is a list
#   somebody will forget to extend, so the last word belongs to a check that
#   knows nothing about which fields exist: walk every string in the rendered
#   config and refuse any reserved-for-documentation value that survived. It
#   reads VALUES, not text, so the RFC addresses in this file's own comments are
#   not findings.
#
# This is what muster takes over: a device fetching its own identity over its
# own credential, rather than a deploy pipeline splicing it in. muster proves
# possession at the APPLICATION layer - the device signs a server-issued,
# single-use nonce with a key in its keystore - so the proof does not depend on
# the transport. docs/adr/0023-muster-delivered-router-secrets.md records it.
RENDERED_CONFIG="$(mktemp)"
LIVE_CONFIG="$(mktemp)"
INSTALLED_CONFIG="$(mktemp)"
# The stamp is composed locally too, so its bytes can be hashed before and
# after the trip over the pipe - see "record what we did" at the bottom.
STAMP_LOCAL="$(mktemp)"
trap 'rm -f "${RENDERED_CONFIG}" "${LIVE_CONFIG}" "${INSTALLED_CONFIG}" "${STAMP_LOCAL}"; rm -rf "${ENGINE_DIR:-}"' EXIT

# What the router is running now, which is the only place the real values exist.
# An empty file is legitimate - a router that has never had a config - and the
# renderer below says so per field rather than guessing.
ssh_run "if test -e ${REMOTE_CONFIG}; then cat ${REMOTE_CONFIG}; fi" > "${LIVE_CONFIG}" \
  || die "cannot read the installed console settings. NOTHING was sent."
cp "${LIVE_CONFIG}" "${INSTALLED_CONFIG}"
# A clean router has nothing to preserve, so the operator supplies the values
# from their own secret store. An explicit file wins over the router's copy:
# naming it is a deliberate act, and a router that already has real values does
# not need it.
if [[ -n "${IDENTITY_FILE}" ]]; then
  [[ -f "${IDENTITY_FILE}" ]] || die "--identity ${IDENTITY_FILE}: no such file. NOTHING was sent."
  cp "${IDENTITY_FILE}" "${LIVE_CONFIG}"
  echo "  identity values taken from the --identity file, not from the router"
elif [[ -n "${CLIENT_BUNDLE_FILE}" ]]; then
  [[ -f "${CLIENT_BUNDLE_FILE}" ]] || die "--client-bundle ${CLIENT_BUNDLE_FILE}: no such file. NOTHING was sent."
  python3 - "${CLIENT_BUNDLE_FILE}" "${LIVE_CONFIG}" <<'BUNDLE' \
    || die "--client-bundle ${CLIENT_BUNDLE_FILE} could not be parsed. NOTHING was sent."
import json
import sys

bundle_path, out_path = sys.argv[1], sys.argv[2]
with open(bundle_path, encoding="utf-8") as fh:
    raw = json.load(fh)
home = raw.get("home") if isinstance(raw, dict) else None
if not isinstance(home, dict):
    sys.exit("client bundle is missing a 'home' object")
endpoint = home.get("endpoint")
server_key = home.get("server_public_key")
if not isinstance(endpoint, str) or not endpoint.strip():
    sys.exit("client bundle is missing home.endpoint")
if not isinstance(server_key, str) or not server_key.strip():
    sys.exit("client bundle is missing home.server_public_key")
lines = [
    "[home]",
    f"endpoint = {json.dumps(endpoint)}",
    f"server_public_key = {json.dumps(server_key)}",
]
with open(out_path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
BUNDLE
  echo "  identity values taken from the --client-bundle file, not from the router"
fi

say "rendering the router's own identity into the config"
# `set -e` would exit on a failing renderer BEFORE the die below could say
# that nothing was sent, so the status is captured and judged explicitly.
set +e
ZIPPIE_INSTALLED_CONFIG="${INSTALLED_CONFIG}" \
python3 - "${CONFIG_SRC}" "${LIVE_CONFIG}" "${RENDERED_CONFIG}" <<'RENDER'
import json
import os
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

repo_path, live_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
repo = open(repo_path).read()
live = open(live_path).read()

try:
    live_parsed = tomllib.loads(live) if live.strip() else {}
except tomllib.TOMLDecodeError as exc:
    sys.exit(
        f"identity/live config is not valid TOML: {exc}. "
        "NOTHING was sent - the router is untouched."
    )

live_home = live_parsed.get("home") if isinstance(live_parsed.get("home"), dict) else {}
live_policy = live_parsed.get("policy") if isinstance(live_parsed.get("policy"), dict) else {}

# RESERVED BY RFC, WHICH IS WHY THIS LIST IS NOT ARBITRARY. Every one of these
# is guaranteed by standard never to be a real, resolvable, routable value, so
# any of them in a live config is a scrub that was never substituted - never a
# deliberate choice somebody made.
RESERVED = re.compile(
    r"""
    # RFC 2606 / RFC 6761 reserved TLDs. ANCHORED TO THE END OF A LABEL, and
    # that lookahead is load-bearing: `\.example\b` also matches the perfectly
    # real `host.example-home.net`, because a hyphen is a word boundary. A guard
    # that refuses real hostnames is a guard somebody switches off.
    \.(?:invalid|example|test|localhost)(?![A-Za-z0-9-])
  | \bexample\.(?:com|net|org)(?![A-Za-z0-9-])             # RFC 2606
  | \b192\.0\.2\. | \b198\.51\.100\. | \b203\.0\.113\.     # RFC 5737
  | \b2001:0?db8                                           # RFC 3849
  | ^<.*>$                                                 # the 2026-08-29 shape
    """,
    re.VERBOSE | re.IGNORECASE,
)


def walk(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


# Scalar string fields the repo scrubs, in the order a human would read them.
# NAMED, because a rename is a thing a reviewer should have to see.
SCALARS = ("server_public_key", "endpoint")


def scalar(text, field):
    """The value of `field = "..."`, or None if it is not there."""
    found = re.search(rf'^[ \t]*{field}[ \t]*=[ \t]*"([^"]*)"[ \t]*$', text, re.M)
    return found.group(1) if found else None


for field in SCALARS:
    mine = scalar(repo, field)
    if mine is None or not RESERVED.search(mine):
        continue
    theirs = live_home.get(field, live_parsed.get(field))
    if not isinstance(theirs, str) or RESERVED.search(theirs) or not theirs.strip():
        sys.exit(
            f"the repo scrubs `{field}` and the router has no real value to "
            f"preserve (found {theirs!r}). NOTHING was sent - the router is "
            "untouched. Put a real value on the router, or teach this script "
            "where to fetch one, before deploying."
        )
    repo, count = re.subn(
        rf'(^[ \t]*{field}[ \t]*=[ \t]*)"[^"]*"[ \t]*$',
        lambda m: m.group(1) + json.dumps(theirs),
        repo, count=1, flags=re.M,
    )
    if count != 1:
        sys.exit(f"could not substitute {field}")
    print(f"  {field}: preserved the router's value")


def _format_lan_endpoints(entries):
    lines = ["lan_endpoints = ["]
    for entry in entries:
        if not isinstance(entry, dict):
            sys.exit(
                "invalid lan_endpoints entry in identity/live config. "
                "NOTHING was sent - the router is untouched."
            )
        parts = []
        for k, v in entry.items():
            if isinstance(v, str):
                parts.append(f"{k} = {json.dumps(v)}")
            elif isinstance(v, bool):
                parts.append(f"{k} = {'true' if v else 'false'}")
            elif isinstance(v, int):
                parts.append(f"{k} = {v}")
            else:
                sys.exit(
                    f"unsupported lan_endpoints value for {k!r}. "
                    "NOTHING was sent - the router is untouched."
                )
        lines.append("    { " + ", ".join(parts) + " },")
    lines.append("]\n")
    return "\n".join(lines)


# `lan_endpoints` is an ARRAY OVER SEVERAL LINES in the repo template, while
# `--identity` files may write it on one line or with single quotes/comments.
# It is OPTIONAL, so removal is the right answer when the router has none.
BLOCK_RE = re.compile(r"^[ \t]*lan_endpoints[ \t]*=[ \t]*\[.*?^[ \t]*\][ \t]*$\n?",
                      re.M | re.S)
mine_block = BLOCK_RE.search(repo)
if mine_block and RESERVED.search(mine_block.group(0)):
    theirs_lan = live_home.get("lan_endpoints", live_parsed.get("lan_endpoints"))
    has_reserved = (
        any(RESERVED.search(val) for _, val in walk(theirs_lan))
        if isinstance(theirs_lan, list)
        else True
    )
    if isinstance(theirs_lan, list) and theirs_lan and not has_reserved:
        formatted_lan = _format_lan_endpoints(theirs_lan)
        repo = BLOCK_RE.sub(lambda _m: formatted_lan, repo, count=1)
        print("  lan_endpoints: preserved the router's block")
    else:
        repo = BLOCK_RE.sub("", repo, count=1)
        print("  lan_endpoints: removed (the router has none, and the repo's is "
              "documentation space)")

# Optional port overrides from the live router or --identity FILE. Bare-host
# exits default to 51820-51823 whereas travel/gl-mt3000/zippie.toml defaults to
# 51900-51903 / 51902. When absent or unchanged, the repo lines stay untouched
# so the live router render is byte-identical.
PORTS_RE = re.compile(
    r"^[ \t]*ports[ \t]*=[ \t]*(\[[ \t]*\d+(?:[ \t]*,[ \t]*\d+)*[ \t]*\])[ \t]*(?:#.*)?$",
    re.M,
)
HOME_PORT_RE = re.compile(r"^[ \t]*home_port[ \t]*=[ \t]*(\d+)[ \t]*(?:#.*)?$", re.M)


def _valid_port(port, field: str) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        sys.exit(
            f"invalid {field} port {port} in identity/live config (must be 1..65535). "
            "NOTHING was sent - the router is untouched."
        )


theirs_ports = live_home.get("ports", live_parsed.get("ports"))
mine_ports = PORTS_RE.search(repo)
if theirs_ports is not None and mine_ports:
    if not isinstance(theirs_ports, list) or not theirs_ports:
        sys.exit(
            "invalid ports list in identity/live config. "
            "NOTHING was sent - the router is untouched."
        )
    for p in theirs_ports:
        _valid_port(p, "ports")
    formatted_ports = "[" + ", ".join(str(p) for p in theirs_ports) + "]"
    if formatted_ports != mine_ports.group(1):
        repo, count = re.subn(
            r"(^[ \t]*ports[ \t]*=[ \t]*)\[[^\]]*\][ \t]*$",
            lambda m: m.group(1) + formatted_ports,
            repo,
            count=1,
            flags=re.M,
        )
        if count != 1:
            sys.exit("could not substitute ports")
        print("  ports: preserved the router's value")

theirs_home_port = live_policy.get("home_port", live_parsed.get("home_port"))
mine_home_port = HOME_PORT_RE.search(repo)
if theirs_home_port is not None and mine_home_port:
    _valid_port(theirs_home_port, "home_port")
    formatted_home_port = str(theirs_home_port)
    if formatted_home_port != mine_home_port.group(1):
        repo, count = re.subn(
            r"(^[ \t]*home_port[ \t]*=[ \t]*)\d+[ \t]*$",
            lambda m: m.group(1) + formatted_home_port,
            repo,
            count=1,
            flags=re.M,
        )
        if count != 1:
            sys.exit("could not substitute home_port")
        print("  home_port: preserved the router's value")

# The devices that go first inside the bond (D46). The repo is public, so their
# addresses are on the router alone. The agent refuses to start on a wrong entry,
# so one stops the deploy here. The output names none of them.
first_devices = live_policy.get("first_devices")
if first_devices:
    mac = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.I)
    if not isinstance(first_devices, list) or not all(
        isinstance(device, str) and mac.fullmatch(device) for device in first_devices
    ):
        sys.exit("[policy] first_devices on the router must be a list of MAC addresses. "
                 "NOTHING was sent - the router is untouched.")
    line = f"first_devices = {json.dumps(first_devices)}"
    repo, count = re.subn(r"^\[policy\][ \t]*$", lambda m: m[0] + "\n" + line,
                          repo, count=1, flags=re.M)
    if not count:
        sys.exit("missing [policy] in the router template")
    print(f"  first_devices: preserved {len(first_devices)} from the router")

# A home identity refresh must not drop the phone console or its client policy.
agent = live_parsed.get("agent", {})
tls_fields = ("dashboard_tls_port", "dashboard_tls_cert", "dashboard_tls_key")
client_fields = ("dashboard_client_ca", "dashboard_device_records")
installed = os.environ.get("ZIPPIE_INSTALLED_CONFIG")
if installed:
    with open(installed, "rb") as fh:
        current = tomllib.load(fh).get("agent", {})
    if any(field in current for field in tls_fields + client_fields):
        # Explicit home bundles have no agent section. An existing console
        # identity and its client trust policy take precedence on refresh.
        agent = current
if any(field in agent for field in tls_fields + client_fields):
    fields = ("dashboard_host", "dashboard_port") + tls_fields + client_fields
    settings = {field: agent[field] for field in fields if field in agent}
    # An omitted host means loopback in the agent, even when the template
    # has a wider bind address.
    settings.setdefault("dashboard_host", "127.0.0.1")
    required = set(tls_fields)
    if any(field in settings for field in client_fields):
        required.update(client_fields)
    if not required.issubset(settings):
        sys.exit("incomplete secure console settings in [agent]")
    http_port = settings.get("dashboard_port", 8787)
    _valid_port(http_port, "dashboard_port")
    _valid_port(settings["dashboard_tls_port"], "dashboard_tls_port")
    if settings["dashboard_tls_port"] == http_port:
        sys.exit("dashboard_tls_port and dashboard_port must differ")
    for field, value in settings.items():
        if not field.endswith("_port") and (not isinstance(value, str) or not value.strip()):
            sys.exit(f"missing or invalid {field} in [agent]")
        line = f"{field} = {json.dumps(value)}"
        pattern = rf"^[ \t]*{field}[ \t]*=.*$"
        if re.search(pattern, repo, re.M):
            repo = re.sub(pattern, lambda _: line, repo, count=1, flags=re.M)
        else:
            repo, count = re.subn(r"^\[agent\][ \t]*$", lambda m: m[0] + "\n" + line,
                                  repo, count=1, flags=re.M)
            if not count:
                sys.exit("missing [agent] in the router template")

open(out_path, "w").write(repo)

# THE LAST WORD, AND IT KNOWS NO FIELD NAMES. Everything above is a list a
# future scrub can fall outside of. This walks the PARSED config, so it sees
# values and not comments, and it is what makes "the next scrubbed value" a
# failed deploy on a runner rather than a router in a hotel with no uplink.
with open(out_path, "rb") as handle:
    parsed = tomllib.load(handle)

offenders = [f"{where} = {what!r}" for where, what in walk(parsed) if RESERVED.search(what)]
if offenders:
    sys.exit(
        "the rendered config still holds values reserved for documentation, "
        "which can never be real:\n    " + "\n    ".join(offenders) +
        "\n  NOTHING was sent - the router is untouched and still running its "
        "previous config. This is the 2026-08-29 outage class: a scrubbed value "
        "that parses perfectly and cannot work."
    )
RENDER
render_rc=$?
set -e
[[ ${render_rc} -eq 0 ]] || die "the config could not be rendered for this router. NOTHING was sent."

CONFIG_SRC="${RENDERED_CONFIG}"
# ---------------------------------------------------------------------------

CONFIG_SHA="$(sha256_of "${CONFIG_SRC}")"

say "deploying to ${HOST}"
echo "  commit      ${COMMIT}"
echo "  fingerprint ${LOCAL_FP}"
echo "  modules     ${LOCAL_COUNT}"
echo "  config      ${CONFIG_SHA:0:16}"

# ------------------------------------------------------------ what is there
say "current state on ${HOST}"

# DID A ROLLBACK FIRE SINCE THE LAST DEPLOY? (zippie#5)
#
# On 2026-08-29 one did, correctly, and was diagnosed during the incident as
# never having fired. Three places to look and all three said no: the log was in
# /tmp, nothing reached logread, and the crontab line was gone because the
# rollback disarms itself. The marker fixes the first two on the router; this
# fixes the third problem, which is that nobody thinks to look.
#
# Reported FIRST, before anything is changed, because "the last deploy was
# reverted" changes what this deploy means. Deploying over a reverted state is
# how a bad change gets re-applied by somebody who believes they are shipping
# something new.
#
# NOT FATAL. A rollback that fired is history, not a blocker, and stopping the
# deploy over it would leave the router on the OLD build with no way to ship the
# fix. It is printed loudly and the count is carried into the stamp so the next
# run can tell a new firing from this same old one.
ROLLBACKS_FIRED="$(ssh_run "wc -l < ${FIRED_MARKER} 2>/dev/null | tr -d ' '" 2>/dev/null || true)"
ROLLBACKS_FIRED="${ROLLBACKS_FIRED:-0}"
ROLLBACKS_AT_LAST_DEPLOY="$(ssh_run "python3 -c 'import json; print(json.load(open(\"${STAMP}\")).get(\"rollbacks_fired\", 0))' 2>/dev/null" || true)"
ROLLBACKS_AT_LAST_DEPLOY="${ROLLBACKS_AT_LAST_DEPLOY:-0}"
if [[ "${ROLLBACKS_FIRED}" -gt "${ROLLBACKS_AT_LAST_DEPLOY}" ]]; then
  echo
  echo "  !! A DEPLOY ROLLBACK HAS FIRED SINCE THE LAST DEPLOY"
  echo "     $(( ROLLBACKS_FIRED - ROLLBACKS_AT_LAST_DEPLOY )) new since the last deploy; the router rescued itself from a deploy that did not finish."
  echo "     the marker's most recent entries (history, not all of them new):"
  ssh_run "tail -5 ${FIRED_MARKER} 2>/dev/null" | sed 's/^/       /'
  echo "     So the running build may be the one BEFORE the last deploy, not after it."
  echo "     logread | grep zippie-rollback   on the router has the rest."
  echo
fi
# BOTH SIDES ARE SORTED HERE, WITH THE SAME COLLATION. `comm` requires that,
# and busybox `sort` on the router does not order the same way as the host's,
# so sorting remotely and comparing locally reports files as missing that are
# present on both. That produced a bogus "wifi_uci.py is not in the repo" on the
# first run of this script.
REMOTE_BEFORE="$(ssh_run "ls ${REMOTE_PKG}/*.py 2>/dev/null" \
  | xargs -n1 basename 2>/dev/null | LC_ALL=C sort || true)"
# Read the module list once, into an array, and derive both the comparison text
# and the tar argument list from it. Deriving the tar list separately from an
# unquoted command substitution is how you ship a deploy that silently skips a
# file whose name has a space in it.
MODULES=()
while IFS= read -r line; do
  MODULES+=("${line}")
done < <(cd "${PKG_SRC}" && find . -maxdepth 1 -name '*.py' -exec basename {} \; \
  | LC_ALL=C sort)
LOCAL_LIST="$(printf '%s\n' "${MODULES[@]}")"

EXTRA="$(LC_ALL=C comm -23 <(echo "${REMOTE_BEFORE}") <(echo "${LOCAL_LIST}") || true)"
if [[ -n "${EXTRA//[[:space:]]/}" ]]; then
  echo "  modules on the router that the repo does not have:"
  while IFS= read -r stale; do
    [[ -n "${stale}" ]] && echo "    ${stale}"
  done <<< "${EXTRA}"
  if [[ "${PRUNE}" -eq 0 ]]; then
    die "those would make the router's fingerprint differ from this tree
  forever, so verification could never pass. Re-run with --prune to remove
  them, after checking none of them is load-bearing."
  fi
fi

ssh_run "PYTHONPATH=${REMOTE_ROOT} python3 -c \
  'from zippie import build; print(\"  running now:\", build.build_info())'" \
  2>/dev/null || echo "  running now: (no build module yet - this is the first deploy of it)"

# What config is on the router now. Read before the dry-run gate so --dry-run can
# answer the question that actually matters before a deploy: is this one going to
# reshape the bond? That is the loudest thing this script can do and the one an
# operator most wants to know in advance.
CONFIG_WAS="$(ssh_run "sha256sum ${REMOTE_CONFIG} 2>/dev/null | cut -d' ' -f1" || true)"

ENGINE_ARCH="$(engine_arch)"
ENGINE_SHA=""

if [[ "${DRY_RUN}" -eq 1 ]]; then
  say "dry run - nothing was changed"
  echo "  would build and install the Go engine for ${ENGINE_ARCH:-no known processor, so none}"
  echo "  would install fingerprint ${LOCAL_FP} (${LOCAL_COUNT} modules)"
  if [[ -z "${CONFIG_WAS}" ]]; then
    echo "  would install ${REMOTE_CONFIG} (there is none)"
  elif [[ "${CONFIG_WAS}" == "${CONFIG_SHA}" ]]; then
    echo "  config unchanged (${CONFIG_SHA:0:16})"
  else
    echo "  WOULD CHANGE ${REMOTE_CONFIG}: ${CONFIG_WAS:0:16} -> ${CONFIG_SHA:0:16}"
    echo "  that reshapes the bond - diff the two before running for real"
  fi
  [[ -n "${EXTRA//[[:space:]]/}" ]] && echo "  would prune: ${EXTRA}"
  exit 0
fi

# ----------------------------------------------------------- build the engine
# BEFORE ANYTHING IS ARMED OR CHANGED, so a build that fails costs nothing.
if [[ -n "${ENGINE_ARCH}" ]]; then
  say "building the Go engine (linux/${ENGINE_ARCH})"
  ENGINE_DIR="$(mktemp -d)"
  build_engine "${ENGINE_ARCH}" "${ENGINE_DIR}"
  echo "  sha256 ${ENGINE_SHA}"
  check_engine_space
else
  echo "  no Go engine is built for this router's processor; it keeps the Python one"
fi

# ------------------------------------------------------- arm the dead man switch
# BEFORE ANY CHANGE, because a failsafe armed after the risky step protects
# nothing if the risky step is what disconnects you.
#
# On 2026-08-24 a CI deploy stopped the agent and never reached `start`: the
# runner talks to this router over the tailnet, the tailnet rides the bond, and
# the bond is the agent. The router sat stopped for 45 minutes with nothing
# scheduled to undo it, and a human had to power-cycle it.
#
# A CRON ONE-SHOT, NOT `nohup &`. Measured on this box 2026-08-01: `setsid` and
# `nohup &` do not survive, and `( sleep N; rollback ) &` did not fire at 480s.
# The only launch that reliably works here is a self-removing cron entry.
#
# THE MINUTE IS COMPUTED IN PYTHON, on the router. busybox has no
# `date -d "+N minutes"`; it fails, and a crontab line built from the empty
# result comes out malformed - the real example was `2: * * * /tmp/rollback.sh`,
# which cron accepts silently and never fires.
# A FRESHLY FLASHED ROUTER HAS NO PYTHON, and the rollback below is armed with
# it. Found by running this script against stock OpenWrt (zippie rebuild proof):
# it died at "could not compute a rollback time" with the router untouched,
# which is safe but names the wrong problem. This script installs the packages
# near its end, so a clean router needs scripts/openwrt-first-boot.sh first.
ssh_run "command -v python3 >/dev/null" \
  || die "python3 is not installed on ${HOST}. A freshly flashed stock router needs
  scripts/openwrt-first-boot.sh base <host> first (docs/rebuild-from-clean-openwrt.md);
  the vendor firmware has no usable Python and needs scripts/install-runtime.sh <host>.
  NOTHING has been changed."

# ------------------------------------- what the identity steps below can refuse
# EVERY KEY AND PROFILE INPUT IS JUDGED HERE, before the rollback is armed. The
# steps that use them run after the agent has been restarted, so a refusal there
# costs the bond two restarts: the deploy's own, and the rollback's ten minutes
# later. A CI deploy passes neither input, so it would have paid that every time.
#
# Only counts and line numbers are printed. This output can land in a public CI
# log, the key comments name the estate's machines and the profile id is an
# account secret.
IDENTITY_LIB="${REPO_ROOT}/travel/gl-mt3000/identity-check.sh"
say "checking the login keys and the resolver profile"
for src in identity-check.sh client-names.sh guest-deny.sh guest-deny.hotplug; do
  [[ -f "${REPO_ROOT}/travel/gl-mt3000/${src}" ]] || die "missing travel/gl-mt3000/${src}. NOTHING was sent."
done
# This tree's helper, run on the router from standard input: the installed copy
# may be older or absent, and nothing may be written there yet.
probe_idc() { { cat "${IDENTITY_LIB}"; printf '%s\n' "$1"; } | ssh_run "sh -s"; }

if [[ -n "${SSH_KEYS_FILE}" ]]; then
  problem=$(sh -c '. "$1"; key_set_problem "$2"' _ "${IDENTITY_LIB}" "${SSH_KEYS_FILE}") \
    || die "--ssh-keys ${SSH_KEYS_FILE} ${problem:-could not be checked}. NOTHING was sent."
  KEYS_MODE=install
  echo "  login keys: the supplied set will be installed"
else
  recorded=$(ssh_run "[ -s /etc/zippie/ssh-key-comments ] && echo yes || echo no") \
    || die "could not read which login keys the router records. NOTHING was sent."
  if [[ "${recorded}" == "yes" ]]; then
    drift_lines=$(probe_idc "ssh_keys_drift_count /etc/zippie/ssh-key-comments /etc/dropbear/authorized_keys") \
      || die "could not check the router's login keys. NOTHING was sent."
    [[ "${drift_lines//[[:space:]]/}" == "0" ]] \
      || die "the login keys on the router are not the set it records (${drift_lines//[[:space:]]/} differ).
  /etc/zippie/drift-check.sh on the router names them. Pass --ssh-keys FILE with the
  complete set to put it right. NOTHING was sent."
    KEYS_MODE=recorded
    echo "  login keys: the router still holds the set it records"
  else
    problem=$(probe_idc "key_set_problem /etc/dropbear/authorized_keys") \
      || die "no --ssh-keys was given, the router records no set, and its own
  /etc/dropbear/authorized_keys ${problem:-could not be checked}, so there is nothing to
  adopt. Pass --ssh-keys FILE with the complete set. NOTHING was sent."
    KEYS_MODE=adopt
    echo "  login keys: none supplied or recorded; the router's own set will be adopted"
  fi
fi

live_profile=$(ssh_run "uci -q get nextdns.main.config || true") \
  || die "could not read the router's resolver profile. NOTHING was sent."
want_profile="${NEXTDNS_PROFILE:-${live_profile}}"
[[ -n "${want_profile}" ]] \
  || die "no resolver profile. Set NEXTDNS_PROFILE from the secret store: without one no
  query lands in any profile and no client is named. NOTHING was sent."
[[ "${want_profile}" =~ ^[A-Za-z0-9]+$ ]] \
  || die "the resolver profile (NEXTDNS_PROFILE, else the router's own) is not a plain profile id. NOTHING was sent."
if [[ -n "${NEXTDNS_PROFILE:-}" ]]; then
  echo "  resolver profile: supplied"
else
  echo "  resolver profile: NEXTDNS_PROFILE is not set, keeping the router's own"
fi

# WHAT DNSMASQ ALREADY FORWARDS TO. The deploy sets the resolver client's
# options, and restarting the client then writes its own dnsmasq drop-in. It
# removes nobody else's upstream, so a second one is refused whatever happens
# below. When every option is already as wanted the client is not restarted at
# all, so any other drift would still be there after the restart too.
ports=$(probe_idc "second_upstream_ports") \
  || die "could not read what dnsmasq forwards to. NOTHING was sent."
[[ -z "${ports}" ]] \
  || die "dnsmasq already has another upstream (port ${ports//$'\n'/, }), so some queries would
  go around the resolver client. This deploy does not remove it: take it out of
  dhcp.@dnsmasq[0].server or the dnsmasq drop-in that sets it. NOTHING was sent."
options=$(ssh_run "for o in enabled setup_router report_client_info; do uci -q get nextdns.main.\$o || echo unset; done") \
  || die "could not read the resolver client's options. NOTHING was sent."
RESOLVER_AS_WANTED=0
if [[ "${want_profile}" == "${live_profile}" && "${options}" == $'1\n1\n1' ]]; then
  already=$(probe_idc "resolver_drift || true") \
    || die "could not check the resolver client. NOTHING was sent."
  [[ -z "${already}" ]] || die "the resolver is already not as wanted, and this deploy would not fix it:
${already}
  NOTHING was sent."
  RESOLVER_AS_WANTED=1
  echo "  resolver client: already as wanted"
else
  echo "  resolver client: its options will be set and it will be restarted"
fi

ROLLBACK_MIN="${ZIPPIE_ROLLBACK_MINUTES:-10}"
# How far ahead the PRE-TEST schedules its deliberate firing. Two minutes, not
# one: an entry written at hh:mm:59 for hh:mm+1 is a race, and losing it would
# abort a deploy that had nothing wrong with it.
PRETEST_MIN="${ZIPPIE_ROLLBACK_PRETEST_MINUTES:-2}"

# ------------------------------------------------- is there anything to install?
# HERE, after every read and before the first write: what follows arms the
# rollback, and an install then takes the bond down.
say "comparing the router with this commit"
if [[ "${REINSTALL}" -eq 1 ]]; then
  echo "  installing: --reinstall was given"
else
  WHY_INSTALL="$(why_install)" || WHY_INSTALL="the router could not be compared"
  if [[ -z "${WHY_INSTALL}" ]]; then
    say "nothing to install"
    echo "  ${HOST} already runs ${LOCAL_FP} (${COMMIT}), and every file and setting a"
    echo "  deploy writes is as this commit has it. Nothing was changed and the agent was"
    echo "  not restarted. --reinstall installs it again anyway."
    exit 0
  fi
  echo "  installing: ${WHY_INSTALL}"
fi

# ---------------------------------------------------------------------------
# THE ROLLBACK, AS THREE THINGS THAT CAN BE DONE MORE THAN ONCE.
#
# It was one straight-line block until the pre-test below needed to arm twice -
# once to fire deliberately, once for real. Copying the block would have meant
# two copies of the read-back, and the read-back is the step whose absence
# already let a malformed crontab line sit through a real cutover while
# everybody believed a rollback was armed. One copy, called twice.

# Everything the rollback needs in order to have something to restore. Taken
# from what is RUNNING, which is what makes the pre-test safe: restoring this
# snapshot puts the router back into the state it is already in.
snapshot_for_rollback() {
  ssh_run "/etc/zippie/deploy-rollback.sh snapshot" \
    || die "could not verify a replacement rollback snapshot; stopping before cutover"
}

# How many times the rollback has EVER fired, from the append-only marker on
# overlayfs. Empty (no marker yet) reads as 0; a router that cannot be asked
# also reads as 0, and the caller compares two readings taken the same way, so
# an unreadable marker under-reports rather than inventing a firing.
rollback_firings() {
  ssh_run "wc -l < ${FIRED_MARKER} 2>/dev/null | tr -d ' '" 2>/dev/null || true
}

# Schedule a one-shot at a fixed wall-clock minute, and PROVE the line is one
# cron will run. Sets ARMED_LINE.
#
# A CRON ONE-SHOT, NOT `nohup &`. Measured on this box 2026-08-01: `setsid` and
# `nohup &` do not survive, and `( sleep N; rollback ) &` did not fire at 480s.
# The only launch that reliably works here is a self-removing cron entry.
#
# THE MINUTE IS COMPUTED IN PYTHON, on the router. busybox has no
# `date -d "+N minutes"`; it fails, and a crontab line built from the empty
# result comes out malformed - the real example was `2: * * * /tmp/rollback.sh`,
# which cron accepts silently and never fires.
#
# A second argument `rehearse` arms a firing that leaves the agent alone. The read-back
# compares the whole command, so the real rollback can never be armed as a rehearsal.
arm_rollback() {
  local minutes="$1" when armed command="/etc/zippie/deploy-rollback.sh${2:+ $2}"
  when="$(ssh_run "python3 -c 'import time; t=time.localtime(time.time()+${minutes}*60); print(\"%d %d\" % (t.tm_min, t.tm_hour))'" || true)"
  case "${when}" in
    [0-9]*\ [0-9]*) : ;;
    *) die "could not compute a rollback time on the router (got '${when}'). NOTHING has been changed." ;;
  esac
  ssh_run "crontab -l 2>/dev/null | grep -v deploy-rollback > /tmp/ct.\$\$; \
           echo '${when} * * * ${command}' >> /tmp/ct.\$\$; \
           crontab /tmp/ct.\$\$; rm -f /tmp/ct.\$\$; /etc/init.d/cron reload"

  # READ IT BACK. A failsafe you have not read back is not a failsafe.
  armed="$(ssh_run "crontab -l 2>/dev/null | grep deploy-rollback" || true)"
  case "${armed}" in
    [0-9]*\ [0-9]*\ \*\ \*\ \*\ "${command}") : ;;
    *) die "the rollback line did not read back as a valid crontab entry (got '${armed}').
     NOTHING has been changed. Fix the arming before deploying." ;;
  esac
  ARMED_LINE="${armed}"
}

# How many rollback lines are in the router's crontab right now.
#
# `|| true` IS INSIDE THE REMOTE COMMAND, AND THAT IS THE WHOLE POINT. `grep -c`
# prints `0` and exits 1 when it matches nothing, ssh hands that exit status
# back, and a `|| echo 0` on THIS side then appends a second `0` to the `0` grep
# already printed. The variable holds "0\n0", every `== "0"` test is false, and
# a correctly disarmed rollback reads as one that is still armed.
#
# Found 2026-08-29 by the pre-test, on the live router, before a single byte of
# the deploy had been copied - which is precisely the job the pre-test exists to
# do. The same defect was in the final disarm check before this refactor, where
# it printed "WARNING: a rollback line is still armed" after every successful
# deploy that had correctly disarmed one.
#
# `tr -d` because `wc`/`grep` output carries whitespace that a string comparison
# does not forgive. An ssh that fails outright yields "", which compares unequal
# to "0" and is therefore read as STILL ARMED - the safe direction.
rollback_cron_lines() {
  ssh_run "crontab -l 2>/dev/null | grep -c deploy-rollback || true" 2>/dev/null \
    | tr -d '[:space:]'
}

# Take the one-shot back out. Returns non-zero if a line survived, because a
# rollback still armed after a successful deploy will revert it.
disarm_rollback() {
  ssh_run "crontab -l 2>/dev/null | grep -v deploy-rollback | crontab -; /etc/init.d/cron reload" || true
  [[ "$(rollback_cron_lines)" == "0" ]]
}

say "arming the rollback"

ssh_run "mkdir -p /etc/zippie /etc/zippie/state ${REMOTE_ROOT}"

# The rollback script itself, from the repo, so it is reviewable and not a heredoc.
# OWNED BY root AFTER EXTRACTION. busybox tar keeps the uid from the archive, so
# a runner extracting as uid 1001 leaves the rescue script owned by 1001 - which
# is what is on the travel router today. Nothing on this router runs as 1001, so it is not an
# exploit; it is a file that is supposed to be the last line of defence and is
# writable by something that is not root.
# restart-once.sh ships alongside it and for the same reason: both have to be
# on the router BEFORE anything is stopped, because both are launched by cron
# after the ssh session is already gone.
COPYFILE_DISABLE=1 tar -C "${REPO_ROOT}/travel/gl-mt3000" -cf - deploy-rollback.sh restart-once.sh \
  | ssh_run "tar -C /etc/zippie -xf - && chmod +x /etc/zippie/deploy-rollback.sh /etc/zippie/restart-once.sh && chown root:root /etc/zippie/deploy-rollback.sh /etc/zippie/restart-once.sh" \
  || die "could not install the rollback script. NOTHING has been changed."
snapshot_for_rollback

# ------------------------------------------------------ PRE-TEST THE ROLLBACK
# "ARMED" IS A CLAIM. THIS IS THE STEP THAT MAKES IT A FACT.
#
# Everything above arms a path and hopes. Both incidents this script carries
# scars from were exactly that shape: on 2026-08-24 nothing was scheduled at all
# and the router sat stopped for 45 minutes until somebody power-cycled it, and
# on 2026-08-29 a rescue fired correctly and was diagnosed as broken because it
# left no evidence anyone could find. A rollback path that has never executed on
# this box, in this state, is an assumption.
#
# So it is fired DELIBERATELY, NOW, while nothing is broken.
#
# IT DOES NOT TOUCH THE RUNNING AGENT, which is why it can run before every deploy.
# It used to be a full rollback, so every deploy restarted the agent twice within a
# minute and every restart takes the bond down (#783). The rehearsal restores into a
# folder beside the live one and checks the copy there.
#
# WHAT IT PROVES, none of which is provable by reading the crontab:
#   * cron on this box really does fire a one-shot at a Python-computed minute,
#   * the line that read back as well-formed is a line cron will run,
#   * the snapshot can be copied back on the real filesystem, imports, and reads the
#     saved config,
#   * the agent was not disturbed.
#
# WHAT IT DOES NOT PROVE is that `stop` and `start` bring an agent back from cron. The
# restart below runs exactly those two commands, with the real rollback armed. The old
# rehearsal proved it through the previous boot service, which this deploy replaces.
#
# Measured 2026-08-29 06:20:00 and 06:22:00 EDT on the travel router with a throwaway copy of
# this mechanism, on a path that could not touch the bond: fired on the minute
# both times, self-disarmed both times, appended to its marker, logged to
# logread, and left the router's other eight crontab entries byte-identical.
if [[ "${PRETEST}" -eq 1 ]]; then
  say "pre-testing the rollback - firing it deliberately, with nothing broken"
  fired_before="$(rollback_firings)"; fired_before="${fired_before:-0}"
  ssh_run "rm -f ${REHEARSED}"
  arm_rollback "${PRETEST_MIN}" rehearse
  echo "  armed for the pre-test: ${ARMED_LINE}"
  echo "  waiting for cron to fire it (marker is at ${FIRED_MARKER}, currently ${fired_before} firings)"

  # POLLED ON THE MARKER, NOT ON A CLOCK. "The minute has passed" is not
  # evidence that cron ran; the marker is written by the rollback itself as its
  # first act, so it is the one thing that cannot be true unless it fired.
  pretest_fired=0
  for _tick in $(seq 1 $(( (PRETEST_MIN + 2) * 4 ))); do
    sleep 15
    fired_now="$(rollback_firings)"; fired_now="${fired_now:-0}"
    if [[ "${fired_now}" -gt "${fired_before}" ]]; then pretest_fired=1; break; fi
  done

  if [[ "${pretest_fired}" -ne 1 ]]; then
    # DISARM BEFORE DYING. A one-shot left armed by a failed pre-test fires
    # later, at a minute nobody is expecting, in the middle of something else.
    disarm_rollback || true
    die "the rollback did NOT fire within $((PRETEST_MIN + 2)) minutes, so this deploy
  has no working fallback and will not proceed. NOTHING has been changed - the
  router is still running what it was running. Check on the router:
      crontab -l | grep deploy-rollback
      logread | grep zippie-rollback
      cat ${FIRED_MARKER}
  busybox cron accepts a malformed line silently, and /etc/init.d/cron may not
  be running at all."
  fi

  # IT FIRED. Now prove the three things a firing is supposed to leave behind,
  # because "the marker grew" only proves the script started.
  echo "  fired: $(ssh_run "tail -1 ${FIRED_MARKER}")"
  ssh_run "logread 2>/dev/null | grep -q zippie-rollback" \
    || die "the rollback fired but put nothing in logread. That is the zippie#5
  failure exactly - a rescue nobody outside the box can see - and it means the
  ONE piece of evidence an operator greps for during an incident is missing.
  NOTHING has been changed."
  echo "  logread: $(ssh_run "logread 2>/dev/null | grep zippie-rollback | tail -1")"

  still_armed="$(rollback_cron_lines)"
  [[ "${still_armed}" == "0" ]] \
    || die "the rollback fired but did not disarm itself (${still_armed} lines left), so
  the next cron tick would start a second restore over the first. NOTHING has
  been changed."
  echo "  self-disarmed"

  # THE REHEARSAL'S OWN ANSWER. "The marker grew" only says that it started. Importing
  # the package takes a few seconds on this processor, so the answer comes later.
  rehearsed=""
  for _poll in $(seq 1 20); do
    rehearsed="$(ssh_run "cat ${REHEARSED} 2>/dev/null" || true)"
    [[ -n "${rehearsed}" ]] && break
    sleep 3
  done
  case "${rehearsed}" in
    ok\ *) echo "  ${rehearsed}" ;;
    *) die "the rollback rehearsal did not pass (${rehearsed:-no answer within 60s}). The
  fallback this deploy depends on is the thing that is broken, so NOTHING has been
  changed and the agent was not restarted. See /tmp/zippie-deploy-rollback.log and
  logread on the router." ;;
  esac

  # AND THE AGENT WAS LEFT ALONE. Asked over the same ssh path the deploy uses, so a
  # router that answers this answers the deploy too. A first install has no agent.
  if ssh_run "[ -x /etc/init.d/zippie ] && [ -d ${REMOTE_PKG} ]"; then
    back=""
    for _attempt in 1 2 3 4 5 6 7 8 9 10; do
      back="$(ssh_run "wget -q -O - ${STATUS_URL} 2>/dev/null" | head -c 1 || true)"
      [[ -n "${back}" ]] && break
      sleep 3
    done
    [[ -n "${back}" ]] \
      || die "the agent does not answer after the rehearsal, which does not restart it.
  NOTHING has been changed. Look at the agent before deploying:
      ssh root@${HOST} '/etc/init.d/zippie status; logread | tail -40'"
    echo "  the agent still answers - it was not restarted"
  else
    echo "  first install: there is no agent on this router to restore"
  fi

  # ------------------------------------------------------------------ RE-ARM
  # The firing disarmed the cron line, so from here the router has no fallback again.
  # Re-snapshot first: minutes have passed, and the snapshot must describe what is
  # installed NOW.
  say "re-arming the rollback for the real change"
  snapshot_for_rollback
  arm_rollback "${ROLLBACK_MIN}"
else
  echo "  --no-pretest-rollback: the fallback is armed but UNPROVEN on this router"
  arm_rollback "${ROLLBACK_MIN}"
fi

echo "  armed: ${ARMED_LINE}"
echo "  if this deploy does not disarm it, the router restores itself in ~${ROLLBACK_MIN} min"

# ------------------------------------------------------------------- copy it
say "copying package"
ssh_run "mkdir -p ${REMOTE_PKG} /etc/zippie"
if [[ "${PRUNE}" -eq 1 && -n "${EXTRA//[[:space:]]/}" ]]; then
  while read -r stale; do
    [[ -z "${stale}" ]] && continue
    echo "  pruning ${stale}"
    ssh_run "rm -f ${REMOTE_PKG}/${stale}"
  done <<< "${EXTRA}"
fi
# COPYFILE_DISABLE=1 IS LOAD-BEARING ON macOS, and its absence is invisible
# from macOS. Every file here carries a `com.apple.provenance` xattr, and
# bsdtar serialises xattrs as separate AppleDouble `._<name>` members. The
# router's busybox tar has no idea what those are, so it extracts them as
# literal files: 20 modules arrived as 40, and the package directory then
# contained `._agent.py` beside `agent.py`.
#
# What makes this a trap rather than a bug you notice: macOS tar RE-MERGES
# AppleDouble entries when reading, so `tar czf - ... | tar tzf -` on the Mac
# prints exactly 20 names and looks clean. Listing the same archive with
# python's tarfile shows 40. Measured 2026-08-06 against this router, and it
# was the fingerprint check below - not the copy - that caught it.
#
# The `._*` removal is belt-and-braces for archives built elsewhere, and also
# clears pollution an earlier hand-deploy may have left. __pycache__ goes too:
# a stale .pyc for a module that no longer exists is loadable on this Python.
COPYFILE_DISABLE=1 tar czf - -C "${PKG_SRC}" "${MODULES[@]}" \
  | ssh_run "tar xzf - -C ${REMOTE_PKG} \
      && rm -rf ${REMOTE_PKG}/__pycache__ \
      && rm -f ${REMOTE_PKG}/._*"

# -------------------------------------------------- prove the bytes survived
# BEFORE restarting anything. A truncated module that only fails at import time
# would otherwise take the bond down and leave the router on its raw uplink.
say "verifying transfer"
REMOTE_FP="$(ssh_run "PYTHONPATH=${REMOTE_ROOT} python3 -c \
  'from zippie import build; print(build.fingerprint())'")"
echo "  local  ${LOCAL_FP}"
echo "  router ${REMOTE_FP}"
if [[ "${REMOTE_FP}" != "${LOCAL_FP}" ]]; then
  die "the router's copy does not match this tree. The transfer was
  incomplete or something else is writing to ${REMOTE_PKG}. The agent has NOT
  been restarted, so it is still running whatever it was running before."
fi
echo "  match"

# It imports. Catches a syntax error introduced in transit before that error
# becomes a dead bond.
ssh_run "PYTHONPATH=${REMOTE_ROOT} python3 -c 'import zippie.agent, zippie.telemetry'" \
  || die "the deployed package does not import. Agent NOT restarted."

if [[ -n "${ENGINE_ARCH}" ]]; then
  say "installing the Go engine"
  ship_engine
fi

# THE BOOT SERVICE AND THE WRAPPER GO IN BEFORE THE RESTART, NOT AFTER IT. A
# router that already runs the agent has both, so installing them late looked
# harmless for as long as every deploy was an update. On a freshly flashed router
# the restart below has no `/etc/init.d/zippie` to start and no `/usr/bin/zippie`
# for it to call: found by running this script against stock OpenWrt (zippie
# rebuild proof), where the agent never started and the verification timed out.
say "installing the boot service and wrapper"
# The boot service is part of the router package. A stale init script can
# bypass safe mode even when the Python package and helpers match the repo.
INIT_SRC="${REPO_ROOT}/travel/gl-mt3000/zippie.init"
[[ -f "${INIT_SRC}" ]] || die "missing ${INIT_SRC}"
ssh_run "cat > /etc/init.d/zippie && chmod +x /etc/init.d/zippie" < "${INIT_SRC}" \
  || die "could not write /etc/init.d/zippie"
want=$(md5_of "${INIT_SRC}")
got=$(ssh_run "md5sum /etc/init.d/zippie 2>/dev/null | cut -d' ' -f1")
[[ "${want}" == "${got}" ]] || die "/etc/init.d/zippie differs after copy"
echo "  init script: ${got}"

# The wrapper. `/usr/bin/zippie` is what the init script and every operator
# invocation actually call.
if [[ -f "${REPO_ROOT}/travel/gl-mt3000/zippie.wrapper" ]]; then
  ssh_run "cat > /usr/bin/zippie && chmod +x /usr/bin/zippie" \
    < "${REPO_ROOT}/travel/gl-mt3000/zippie.wrapper" || die "could not write /usr/bin/zippie"
  echo "  /usr/bin/zippie installed"
fi

# THE KEEP LIST. A firmware upgrade that keeps settings keeps only what
# /etc/sysupgrade.conf and /lib/upgrade/keep.d/* name. Nothing named the agent,
# so the 2026-12-19 upgrade on the travel router dropped all of it: package,
# config, keys, runtime, boot service. The crontab survived and kept calling
# scripts that were gone. Installed with the boot service because it is the
# same promise: the agent comes back after the router restarts.
KEEP_SRC="${REPO_ROOT}/travel/gl-mt3000/zippie.keep"
[[ -f "${KEEP_SRC}" ]] || die "missing ${KEEP_SRC}"
ssh_run "mkdir -p /lib/upgrade/keep.d && cat > /lib/upgrade/keep.d/zippie" < "${KEEP_SRC}" \
  || die "could not write /lib/upgrade/keep.d/zippie"
want=$(md5_of "${KEEP_SRC}")
got=$(ssh_run "md5sum /lib/upgrade/keep.d/zippie 2>/dev/null | cut -d' ' -f1")
[[ "${want}" == "${got}" ]] || die "/lib/upgrade/keep.d/zippie differs after copy"
echo "  upgrade keep list: ${got}"

# ------------------------------------------------------------ the config file
# THE CONFIG IS PART OF THE DEPLOY. It was not until #228, and that cost was not
# theoretical: on 2026-08-18 the router reported `matches_deploy: true` while
# running a `zippie.toml` six days older than main. #161 split the `apcli*` glob
# into two explicit station paths and merged; the router never saw it. The glob
# it removed was still the live matcher, `hotspot-2ghz` did not exist, and
# `hotspot` still carried the 50 GB cap #161 had deliberately unset. The repo
# file was documentation of an intention, and nothing said so.
#
# It is installed BEFORE the restart below on purpose. A config written after
# the restart does not take effect until the NEXT one, which is a deploy that
# reports success and changes nothing - the same class of lie, one step later.
say "installing config"

if [[ "${CONFIG_WAS}" == "${CONFIG_SHA}" ]]; then
  # Genuinely untouched, not rewritten with identical bytes. Re-deploying is a
  # routine act here - most deploys carry a code change and no config change -
  # and a file whose mtime moves every time teaches an operator reading `ls -l`
  # that the config was updated when it was not.
  echo "  ${REMOTE_CONFIG}: unchanged (${CONFIG_SHA:0:16}), not rewritten"
else
  # Written aside and moved into place. A verify that fails mid-deploy must not
  # be able to leave a truncated config on disk: the agent is still running on
  # the old one in memory, so a corrupt file would not surface until the next
  # reboot, which is precisely when nobody is watching.
  ssh_run "cat > ${REMOTE_CONFIG}.new" < "${CONFIG_SRC}" \
    || die "could not write ${REMOTE_CONFIG}.new"
  want="$(md5_of "${CONFIG_SRC}")"
  got="$(ssh_run "md5sum ${REMOTE_CONFIG}.new 2>/dev/null | cut -d' ' -f1")"
  if [[ "${want}" != "${got}" ]]; then
    ssh_run "rm -f ${REMOTE_CONFIG}.new" || true
    die "${REMOTE_CONFIG} differs after copy (want ${want}, got ${got}). dropbear
  has no SFTP so this goes over a pipe, where a short write is silent. The live
  config was NOT replaced."
  fi
  ssh_run "mv ${REMOTE_CONFIG}.new ${REMOTE_CONFIG} && chmod 0644 ${REMOTE_CONFIG}" \
    || die "could not move ${REMOTE_CONFIG}.new into place"
fi

if [[ -z "${CONFIG_WAS}" ]]; then
  echo "  ${REMOTE_CONFIG}: installed (there was none)"
elif [[ "${CONFIG_WAS}" != "${CONFIG_SHA}" ]]; then
  # Loud, because this is the line that changes the SHAPE OF THE BOND - which
  # paths exist, what they are capped at, which interface each may claim.
  echo "  ${REMOTE_CONFIG}: CHANGED ${CONFIG_WAS:0:16} -> ${CONFIG_SHA:0:16}"
  echo "  the bond restarts below onto this file. If leg names or caps moved,"
  echo "  that takes effect in seconds - watch /api/status, not just this script."
fi

# THE STAMP IS NOT WRITTEN HERE. It used to be, right after the config, and
# that is zippie#21: from this line until the disarm at the very bottom the
# armed rollback can still fire and put the PREVIOUS package and config back,
# and it never touched the stamp - so a deploy that died anywhere in between
# left a stamp describing a config the router was no longer running. The stamp
# is written last, once nothing can revert what it describes. See "record what
# we did" below.

# ---------------------------------------------------------------- restart it
# THE RESTART IS HANDED TO CRON, NOT SENT OVER SSH - and this is the fix for
# the failure that made the rollback necessary in the first place.
#
# `stop` removes pbz0; pbz0 carries the default route; the default route carries
# the tailnet; the tailnet carries THIS SSH SESSION. So `stop` destroys the
# transport for the `start` that has to follow it.
#
#   2026-08-24  a CI deploy sent `stop`; `start` never arrived. 45 minutes
#               stopped, recovered by a human power-cycling the box.
#   2026-08-29  the same thing at 06:58:28 - `zippie-stop: removed tunnel(s):
#               pbz0`, then nothing from the agent at all until the armed
#               rollback fired at 07:10:00. Reproduced by THIS script, with the
#               rollback catching it, which is how the cause finally got read.
#
# One ssh call holding the session open across the gap does not work either: the
# remote shell dies with the connection. `setsid` and `nohup &` do not survive
# on this box (2026-08-01), so cron it is - the primitive the rollback already
# proves works here.
say "restarting agent (from the router's cron - an ssh-driven restart cannot survive its own tunnel teardown)"

# WHICH PROCESS IS SERVING RIGHT NOW, captured BEFORE anything is scheduled.
#
# THE FINGERPRINT CANNOT ANSWER THIS. `build.fingerprint()` is a digest of the
# files on disk, recomputed on every call - its own module docstring says so -
# so the moment the package is copied, the OLD process starts reporting the NEW
# fingerprint. Measured on the travel router 2026-08-29 07:20:10: this script printed
# "running da4311bb261cc8cc" and declared the deploy verified while the agent
# that had been running since 06:58 was still the one answering, and the restart
# was still 50 seconds in the future.
#
# That is not a cosmetic inaccuracy. Everything after this point - provisioning,
# and DISARMING THE ROLLBACK - ran while the risky part had not happened yet, so
# the agent restarted with no fallback armed at all. A pid is the cheapest thing
# on this box that only a restart can change.
AGENT_PID_BEFORE="$(ssh_run "ps | awk '/python3 -m zippie/ && !/awk/ {print \$1; exit}'" || true)"
echo "  agent pid now: ${AGENT_PID_BEFORE:-(none running)}"

RESTART_WHEN="$(ssh_run "python3 -c 'import time; t=time.localtime(time.time()+70); print(\"%d %d\" % (t.tm_min, t.tm_hour))'" || true)"
case "${RESTART_WHEN}" in
  [0-9]*\ [0-9]*) : ;;
  *) die "could not compute a restart time on the router (got '${RESTART_WHEN}'). The
  new package and config are on disk but the agent has NOT been restarted, so it
  is still running the previous build. The armed rollback will restore it." ;;
esac

ssh_run "crontab -l 2>/dev/null | grep -v restart-once > /tmp/ct.\$\$; \
         echo '${RESTART_WHEN} * * * /etc/zippie/restart-once.sh' >> /tmp/ct.\$\$; \
         crontab /tmp/ct.\$\$; rm -f /tmp/ct.\$\$; /etc/init.d/cron reload"

# READ IT BACK, for the same reason the rollback line is read back: busybox cron
# accepts a malformed entry silently and never fires it, and this one is now the
# only thing that will start the agent.
RESTART_ARMED="$(ssh_run "crontab -l 2>/dev/null | grep restart-once" || true)"
case "${RESTART_ARMED}" in
  [0-9]*\ [0-9]*\ \*\ \*\ \*\ /etc/zippie/restart-once.sh) : ;;
  *) die "the restart line did not read back as a valid crontab entry (got '${RESTART_ARMED}').
  The agent has NOT been restarted and is still running the previous build; the
  armed rollback will restore the previous package and config." ;;
esac
echo "  scheduled: ${RESTART_ARMED}"

# ------------------------------------------- prove the RUNNING agent is this one
# THE FINGERPRINT ALONE NEVER PROVED THIS, and the comment here used to claim it
# did. `build.fingerprint()` digests the files on disk and is recomputed on every
# call, so after the copy above BOTH the old process and a new one report the
# same value - the check could not tell them apart and passed either way.
#
# What proves it is the pid changing. The fingerprint then says the new process
# is running the right tree, which is the other half and still worth asking.
# MEASURED, NOT GUESSED. The old window was 30s, and on 2026-08-29 the router
# took between 36 and 56 seconds to answer again after an agent restart - the
# phone legs re-announce on a 45s lease and the tailnet only comes back once the
# bond does. Add up to 60s for cron to reach the restart minute at all, and 30s
# was never going to be enough; it just happened not to be the thing that failed
# first. 4 minutes, against a rollback armed for ten.
say "verifying running agent (the restart is on the router's clock; this can take a few minutes)"
RUNNING_FP=""
AGENT_PID_NOW=""
for _attempt in $(seq 1 80); do
  # THE PID FIRST, AND THE FINGERPRINT ONLY ONCE IT HAS MOVED. Asking for the
  # fingerprint alone is what let this script call a deploy verified before the
  # restart it scheduled had run - see AGENT_PID_BEFORE above.
  AGENT_PID_NOW="$(ssh_run "ps | awk '/python3 -m zippie/ && !/awk/ {print \$1; exit}'" 2>/dev/null || true)"
  if [[ -z "${AGENT_PID_NOW}" || "${AGENT_PID_NOW}" == "${AGENT_PID_BEFORE}" ]]; then
    sleep 3
    continue
  fi
  RUNNING_FP="$(ssh_run "wget -q -O - ${STATUS_URL} 2>/dev/null" \
    | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("build", {}).get("fingerprint", ""))
except Exception:
    print("")' 2>/dev/null || echo "")"
  [[ -n "${RUNNING_FP}" ]] && break
  sleep 3
done

if [[ -z "${AGENT_PID_NOW}" || "${AGENT_PID_NOW}" == "${AGENT_PID_BEFORE}" ]]; then
  die "the agent process never changed within 4 minutes (pid ${AGENT_PID_BEFORE:-none}
  before, ${AGENT_PID_NOW:-none} now), so the restart scheduled above did not
  happen. The new package and config are on disk and the OLD process is still
  serving them. The rollback is STILL ARMED and will restore the previous build."
fi

if [[ -z "${RUNNING_FP}" ]]; then
  die "the agent did not serve a build fingerprint within 4 minutes. It may be
  running an older build with no build module, or it may not have come back at
  all. Check: ssh root@${HOST} '/etc/init.d/zippie status; logread | tail -40'"
fi

echo "  running ${RUNNING_FP}"
if [[ "${RUNNING_FP}" != "${LOCAL_FP}" ]]; then
  die "the agent came back reporting ${RUNNING_FP}, not ${LOCAL_FP}. Something
  is serving a different tree - check PYTHONPATH in /etc/init.d/zippie and
  whether an older copy shadows ${REMOTE_PKG}."
fi

# The keeper starts the PREVIOUS agent when the new one does not answer, and only the
# config tells the two apart when the package did not change: a new config that stops the
# agent would pass as a good deploy, and the rollback would be disarmed. The rollback
# itself need not ask, because it has moved the snapshot by then.
# BEGIN refuse_previous_agent
refuse_previous_agent() {
  local path
  path="$(ssh_run "wget -q -O - ${STATUS_URL} 2>/dev/null" \
    | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("config_path") or "")
except Exception:
    print("")' 2>/dev/null || true)"
  case "${path}" in
    "${REMOTE_ROOT}"/zippie.deploy-rollback-set/*)
      die "the new agent did not stay up, and the PREVIOUS one answers in its place, with
  the config ${path}. The rollback is STILL ARMED and will restore it. On the router:
  logread | grep zippie-keeper" ;;
  esac
}
# END
refuse_previous_agent

# ---------------------------------------------------------------- provision it
#
# EVERYTHING ABOVE THIS LINE DEPLOYS THE PYTHON PACKAGE. That was the whole of
# this script until 2026-08-16, and it is why the travel router died on a reboot that day:
# the agent bytes were perfect and `/etc/init.d/zippie enable` had never been
# run, so there was no S99 symlink and the service simply did not start at boot.
# It had survived 35 hours of uptime because nothing rebooted. The router came
# up dark, and the operator had to power a second uplink on to recover it.
#
# So the helper scripts, the packages, the boot-enable and the cron entries are
# part of the deploy now. A provisioning step that lives in a human's memory is
# a provisioning step that is one distraction away from being skipped, and this
# one was.
#
# Every step READS BACK what it wrote. On this device an `opkg` that half-ran or
# a `crontab` that silently kept the old table both look exactly like success.
say "provisioning the router"

# Packages. Idempotent by check-then-install: `opkg install` on an
# already-present package is noisy and returns non-zero on some builds, which
# would abort a deploy that had nothing wrong with it.
# A router with the pinned runtime (scripts/install-runtime.sh, #599) gets its
# Python from /opt/python, not the feed. Installing the feed's python3-* there
# would put a second interpreter over /usr/bin/python3, so those are skipped.
PINNED_RUNTIME="$(ssh_run '[ -x /opt/python/bin/python3 ] && [ "$(readlink /usr/bin/python3)" = /opt/python/bin/python3 ] && echo yes' 2>/dev/null || true)"
for pkg in ${REQUIRED_PKGS}; do
  if [[ "${PINNED_RUNTIME}" == yes && "${pkg}" == python3-* ]]; then
    echo "  ${pkg}: skipped, the pinned runtime in /opt/python provides Python"
    continue
  fi
  if ssh_run "opkg list-installed 2>/dev/null | grep -q '^${pkg} '"; then
    echo "  ${pkg}: present"
  else
    echo "  ${pkg}: installing"
    ssh_run "opkg update >/dev/null 2>&1; opkg install ${pkg} >/dev/null 2>&1" || true
    ssh_run "opkg list-installed 2>/dev/null | grep -q '^${pkg} '" \
      || die "${pkg} did not install. The router may have no internet yet, which
    is normal on a fresh box - give it an uplink and re-run."
  fi
done

# Helper scripts. These carry the watchdog and LAN guard, so a stale copy is a
# router that tears itself down for the wrong reason.
say "installing helper scripts"
for f in "${HELPER_SCRIPTS[@]}"; do
  src="${REPO_ROOT}/travel/gl-mt3000/${f}"
  [[ -f "${src}" ]] || die "missing ${src}"
  ssh_run "cat > /etc/zippie/${f} && chmod +x /etc/zippie/${f}" < "${src}" \
    || die "could not write /etc/zippie/${f}"
  want=$(md5_of "${src}")
  got=$(ssh_run "md5sum /etc/zippie/${f} 2>/dev/null | cut -d' ' -f1")
  [[ "${want}" == "${got}" ]] \
    || die "/etc/zippie/${f} differs after copy (want ${want}, got ${got}).
    dropbear has no SFTP so this goes over a pipe, where a short write is silent
    - that is exactly what this check exists to catch."
  echo "  ${f}: ${got}"
done

# The time-server stamp. The client's hotplug runs every executable in
# /etc/hotplug.d/ntp. A copy that stayed under /etc/zippie would never see the
# event, the stamp file would never appear, and a future usage period would
# keep waiting. A merge does not run this step; the travel-router deploy does.
say "installing the time-server stamp"
NTP_STAMP_SRC="${REPO_ROOT}/travel/gl-mt3000/ntp-stamp.sh"
[[ -f "${NTP_STAMP_SRC}" ]] || die "missing ${NTP_STAMP_SRC}"
ssh_run "mkdir -p /etc/hotplug.d/ntp && cat > /etc/hotplug.d/ntp/20-zippie-ntp-stamp && chmod 755 /etc/hotplug.d/ntp/20-zippie-ntp-stamp" \
  < "${NTP_STAMP_SRC}" \
  || die "could not write /etc/hotplug.d/ntp/20-zippie-ntp-stamp"
want=$(md5_of "${NTP_STAMP_SRC}")
got=$(ssh_run "md5sum /etc/hotplug.d/ntp/20-zippie-ntp-stamp 2>/dev/null | cut -d' ' -f1")
[[ "${want}" == "${got}" ]] \
  || die "the time-server stamp differs after copy (want ${want}, got ${got})"
echo "  ntp-stamp.sh: ${got}"


# ------------------------------------------------- who may log in, and DNS names
# Both of these used to vanish on a flash: /etc/sysupgrade.conf kept neither the
# login keys nor the resolver client's config, so a flashed router had no key
# for the operator and a resolver with no profile, and every query landed in no
# profile. The keep list now carries both; this block WRITES them from a secret
# source and READS THEM BACK, and refuses to finish if either is not as wanted.
# With no key set supplied or recorded it adopts the router's own, and says so.
# The values never come from this repository: the key comments name the
# estate's machines and the profile id is an account secret. Both inputs, and
# KEYS_MODE, were settled before the rollback was armed.
remote_idc() { ssh_run ". /etc/zippie/identity-check.sh; $1"; }

say "ssh login keys"
if [[ "${KEYS_MODE}" == "install" ]]; then
  want_comments=$(sh -c '. "$1"; key_comments "$2"' _ "${IDENTITY_LIB}" "${SSH_KEYS_FILE}")
  # Staged beside the live file and checked by comment BEFORE it replaces it, so
  # a short write on the pipe cannot become the router's only login file.
  ssh_run "umask 077; mkdir -p /etc/dropbear && cat > /etc/dropbear/authorized_keys.new" < "${SSH_KEYS_FILE}" \
    || die "could not stage the login keys"
  staged=$(remote_idc "key_comments /etc/dropbear/authorized_keys.new")
  [[ "${staged}" == "${want_comments}" ]] \
    || die "the staged login keys differ from ${SSH_KEYS_FILE} by comment. The live file was not touched."
  # The router puts the old file back by itself unless a NEW login, made with
  # the new file in place, says to keep it. ControlPath=none: a reused
  # connection would authenticate nothing and prove nothing.
  remote_idc "keys_swap /etc/dropbear/authorized_keys 60" || die "could not install the login keys"
  ssh -o ControlMaster=no -o ControlPath=none -o ConnectTimeout=15 -o BatchMode=yes \
    ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" \
    ". /etc/zippie/identity-check.sh; keys_confirm /etc/dropbear/authorized_keys" \
    || die "a fresh login with ${SSH_KEYS_FILE} in place failed. The router restores the previous keys within 60 s."
  printf '%s\n' "${want_comments}" | ssh_run "umask 077; cat > /etc/zippie/ssh-key-comments" \
    || die "could not record the key set"
elif [[ "${KEYS_MODE}" == "adopt" ]]; then
  remote_idc "keys_adopt /etc/dropbear/authorized_keys /etc/zippie/ssh-key-comments" \
    || die "could not record the router's own login keys"
  echo "  WARNING: the router's own login key set was adopted, not supplied. Nothing has"
  echo "  checked that it is complete or that every key belongs there. Pass --ssh-keys FILE"
  echo "  (or ZIPPIE_AUTHORIZED_KEYS_FILE) once to install and record the intended set."
else
  echo "  no --ssh-keys: keeping the key set this router already records"
fi
key_drift=$(remote_idc "ssh_keys_drift_count /etc/zippie/ssh-key-comments /etc/dropbear/authorized_keys") \
  || die "could not read the login keys back"
[[ "${key_drift//[[:space:]]/}" == "0" ]] \
  || die "the login keys differ from the recorded set (${key_drift//[[:space:]]/} by comment). /etc/zippie/drift-check.sh on the router names them."
echo "  login keys: $(ssh_run "wc -l < /etc/zippie/ssh-key-comments" | tr -d ' ') recorded and present, by comment"

say "resolver client: profile, client names, sole dnsmasq upstream"
before=$(ssh_run "uci show nextdns.main 2>/dev/null | md5sum | cut -d' ' -f1")
printf '%s\n' "${want_profile}" \
  | ssh_run "read -r p && uci set nextdns.main.config=\"\$p\" && uci set nextdns.main.enabled=1 \
             && uci set nextdns.main.setup_router=1 && uci set nextdns.main.report_client_info=1 \
             && uci commit nextdns" \
  || die "could not set the resolver client's options"
[[ "$(ssh_run "uci -q get nextdns.main.config")" == "${want_profile}" ]] \
  || die "the resolver profile did not read back"
after=$(ssh_run "uci show nextdns.main 2>/dev/null | md5sum | cut -d' ' -f1")
if [[ "${before}" != "${after}" ]]; then
  ssh_run "/etc/init.d/nextdns restart" || die "could not restart the resolver client to apply its options"
  echo "  resolver client options changed: restarted"
fi
resolver_drift=""
resolver_ok=0
# Judged on the exit code, not on empty output: a connection that drops prints
# nothing either, and that is not a resolver as wanted.
for _ in $(seq 1 15); do
  if resolver_drift=$(remote_idc "resolver_drift"); then resolver_ok=1; break; fi
  sleep 2
done
[[ "${resolver_ok}" -eq 1 || -n "${resolver_drift}" ]] || die "could not check the resolver client"
# An upstream is shown by its port only: this can land in a public CI log.
[[ "${resolver_ok}" -eq 1 ]] || die "the resolver is not as wanted:
$(sed -E 's/(second upstream) .*#/\1 on port /; s/(second upstream) [^ ]+$/\1 on port 53/' <<<"${resolver_drift}")"
echo "  profile set, report_client_info=1, dnsmasq forwards only to the client with add-mac"

# CLIENT NAMES. The resolver client names clients only from the dnsmasq lease
# file, so a device that sends no DHCP hostname leases as "*" and reports with
# no name, while the panel's alias for it sits in the gl-client config the client
# never reads. This mirrors each alias into a dhcp host section (cron_lines, every
# 10 minutes), is run once here, and the lease file is read back.
say "client names"
NAMES_SRC="${REPO_ROOT}/travel/gl-mt3000/client-names.sh"
ssh_run "cat > /usr/bin/zippie-client-names && chmod +x /usr/bin/zippie-client-names" < "${NAMES_SRC}" \
  || die "could not write /usr/bin/zippie-client-names"
want=$(md5_of "${NAMES_SRC}")
got=$(ssh_run "md5sum /usr/bin/zippie-client-names 2>/dev/null | cut -d' ' -f1")
[[ "${want}" == "${got}" ]] || die "/usr/bin/zippie-client-names differs after copy"
ssh_run "/usr/bin/zippie-client-names" || die "zippie-client-names failed on its first run"

# Guest radio deny list (row 52 follow-up). The vendor Wi-Fi driver's config
# path has no MAC filter, so the hook re-applies the driver's runtime access
# list whenever a guest radio appears. The list itself is router-local state
# in /etc/zippie/guest-deny.list and is never committed.
for pair in "guest-deny.sh:/usr/bin/zippie-guest-deny:755" "guest-deny.hotplug:/etc/hotplug.d/net/90-zippie-guest-deny:644"; do
  IFS=: read -r src dst mode <<<"${pair}"
  ssh_run "mkdir -p \"\$(dirname ${dst})\" && cat > ${dst} && chmod ${mode} ${dst}" < "${REPO_ROOT}/travel/gl-mt3000/${src}" \
    || die "could not write ${dst}"
  want=$(md5_of "${REPO_ROOT}/travel/gl-mt3000/${src}")
  got=$(ssh_run "md5sum ${dst} 2>/dev/null | cut -d' ' -f1")
  [[ "${want}" == "${got}" ]] || die "${dst} differs after copy"
done
ssh_run "/usr/bin/zippie-guest-deny" || die "zippie-guest-deny failed on its first run"
names_drift=""
names_ok=0
for _ in $(seq 1 15); do
  if names_drift=$(remote_idc "client_names_drift"); then names_ok=1; break; fi
  sleep 2
done
# NOT A FAILURE. A device keeps its old lease until it renews, and one unnamed
# client is no reason to roll the router back. It is said at the very end, where
# it is read, and drift-check.sh keeps reporting it until it clears.
UNNAMED=0
if [[ -n "${names_drift}" ]]; then
  UNNAMED=$(wc -l <<<"${names_drift}" | tr -d ' ')
  echo "  client names mirrored; ${UNNAMED} aliased client(s) not named yet"
elif [[ "${names_ok}" -eq 0 ]]; then
  echo "  client names mirrored; the leases could not be checked"
else
  echo "  client names mirrored; no aliased client's lease reads '*'"
fi

# Web root guard against TESTKEY / throwaway APKs (zippie#241).
# A TESTKEY APK in /www previously reached production handsets over HTTP.
# The router web root (/www) must never serve TESTKEY or throwaway-signed APKs.
say "guarding web root against TESTKEY / throwaway APKs"
ssh_run "rm -f /www/*TESTKEY*.apk /www/*throwaway*.apk 2>/dev/null || true"

# BOOT-ENABLE, AND PROVE IT. This is the step whose absence caused the outage,
# so it is checked rather than assumed - `enable` prints nothing on success and
# nothing on failure.
say "enabling zippie at boot"
ssh_run "/etc/init.d/zippie enable" || true
# `|| true` INSIDE the remote command: `grep -c` exits 1 on zero matches, and
# under `set -e` that ended the script here, with the rollback still armed and
# the explanation below never printed.
rcd=$(ssh_run "ls /etc/rc.d/ 2>/dev/null | grep -c '^S[0-9]*zippie\$' || true")
[[ "${rcd}" -ge 1 ]] || die "zippie is STILL not enabled at boot: no S-symlink in
    /etc/rc.d. The router will come up with no agent, and on a cold boot with a
    phone uplink that means no console, so the phone can never announce and the
    bond can never form. This is the 2026-08-16 outage exactly."
echo "  $(ssh_run "ls /etc/rc.d/ | grep zippie | tr '\n' ' '")"

# Wireless identity. The radios shipped with `random_bssid=1`, so the box took a
# NEW BSSID on every boot while keeping the SSID - a stable name over an unstable
# radio identity.
#
# THE OUTAGE THAT FOUND IT (#293). Both relay phones sat on cellular for eight
# hours beside a working "TravelRouter" beacon they had joined the day before, and the
# household had no internet for all of it. Android keys per-BSSID connection and
# validation history in WifiScoreCard, so every reboot handed auto-join what
# looked like an unfamiliar AP - and one that had failed validation before.
#
# Measured after setting it to 0, across a real sysrq reboot on 2026-08-25:
#
#   before  ra0 00:00:00:00:00:01   rax0 00:00:00:00:00:02
#   after   ra0 00:00:00:00:00:01   rax0 00:00:00:00:00:02
#
# and all three phones plus a watch rejoined unaided inside three minutes, where
# the same reboot had cost eight hours the day before. Not proof - both handsets
# had been joined by hand shortly beforehand, which may itself matter - but the
# setting is a strict improvement either way.
#
# IT TAKES EFFECT AT THE NEXT RADIO RESTART, NOT THIS ONE. Verified: the reload
# that commits the setting still rotates, and the one after it holds.
#
# SET AND VERIFIED, NEVER RELOADED HERE. `wifi reload` would drop the wifi, which
# drops the bond, which drops the ssh this deploy is running over - the exact
# self-severing shape that took the router down twice on 2026-08-24. The setting
# waits for a restart that somebody else causes.
say "pinning the wireless BSSID (no reload - it applies at the next radio restart)"
# ONLY THE RADIOS THAT EXIST. The names below are the vendor firmware's. A router
# running stock OpenWrt names its radios differently and, on that firmware, has
# no wireless config at all until the radios are first configured, so setting
# the option blind died with "uci: Entry not found" (found by running this
# script against stock OpenWrt, where there are no radios whatever). A radio
# that is not there is reported and skipped; the BSSID question is then a live
# check on the real hardware, listed in docs/rebuild-from-clean-openwrt.md.
bssid_radios=0
for radio in mt798111 mt798112; do
  if ! ssh_run "uci -q get wireless.${radio} >/dev/null"; then
    echo "  ${radio}: no such radio on this router, skipped"
    continue
  fi
  ssh_run "uci set wireless.${radio}.random_bssid=0 && uci commit wireless" \
    || die "could not set wireless.${radio}.random_bssid"
  got="$(ssh_run "uci -q get wireless.${radio}.random_bssid" || true)"
  [[ "${got}" == "0" ]] \
    || die "wireless.${radio}.random_bssid is '${got}', not 0 - the radio will take a
    new BSSID on every boot and the relay phones may not auto-rejoin (#293)."
  echo "  ${radio}.random_bssid: 0"
  bssid_radios=$((bssid_radios + 1))
done
[[ "${bssid_radios}" -gt 0 ]] \
  || echo "  no radio matched: the BSSID is NOT pinned on this router (see the rebuild runbook)"

# SQM. A shaper on the bond, so a download cannot bury a DNS lookup.
#
# WHY THIS IS ON pbz0 AND NOT ON A WAN INTERFACE. The bond is the default route
# and it is where every client flow converges AFTER decryption. On `apclix0` the
# traffic is one WireGuard UDP conversation, so cake would see a single flow and
# its whole reason for existing - keeping one bulk transfer from starving
# everything else - would be unavailable. Shaping each leg separately would also
# need a rate per leg, and the legs change while the car is moving.
#
# MEASURED 2026-08-31, parked on a repeater'"'"'d house wifi. Identical 50 MB fetch
# with a ping running beside it:
#
#     no shaper   latency 85 / 355 / 920 ms      throughput 143 KB/s
#     cake        latency 24 /  78 / 281 ms      throughput 403 KB/s
#
# Both better, which is not the usual trade. The upstream buffer was so full
# that the link was wasting capacity on packets already too late to matter.
#
# THE RATE IS THE HARD PART AND THIS IS NOT THE ANSWER TO IT. A shaper only
# controls a queue when its rate is BELOW what the path can carry, so one number
# is wrong in both directions on a router that is 5 Mbit/s behind a house wifi
# today and something else entirely on a motorway tomorrow. cake'"'"'s own
# `autorate-ingress` was tried and estimated 65 Mbit/s against a real 5, so it
# barely shaped. zippie already measures per-leg capacity and should set this
# itself - #41.
#
# SO THE DEPLOY CREATES IT AND NEVER RE-PINS IT. A deploy that reasserted a rate
# every time would overwrite whatever the operator tuned at the roadside, from a
# laptop that has no idea where the router is. Absent means "leave it alone",
# the same rule legs.json follows.
say "queue management on the bond"
ship_bond_qos "${REPO_ROOT}/travel/gl-mt3000/zippie_bond.qos"
if ssh_run "uci -q get sqm.pbz0 >/dev/null"; then
  sqm_rate="$(ssh_run "uci -q get sqm.pbz0.download" || echo "?")"
  echo "  sqm.pbz0 already configured (download ${sqm_rate} kbit) - not touched"
else
  ssh_run "uci set sqm.pbz0=queue
           uci set sqm.pbz0.interface=pbz0
           uci set sqm.pbz0.qdisc=cake
           uci set sqm.pbz0.script=${BOND_QOS}
           uci set sqm.pbz0.linklayer=none
           uci set sqm.pbz0.download=5000
           uci set sqm.pbz0.upload=1200
           uci set sqm.pbz0.enabled=0
           uci commit sqm
           /etc/init.d/sqm enable >/dev/null 2>&1" \
    || die "could not configure sqm on pbz0"
  echo "  sqm.pbz0 created at 5000/1200 kbit, switched off"
fi
start_and_check_bond_shaper

# Cron. Written as a whole table rather than appended, so re-running cannot
# accumulate duplicates - and read back, because busybox crontab accepts a file
# and reports nothing either way.
say "installing cron entries"
# drift-check.sh is an optional DAILY self-report when the router has a token.
# A tarball fetch on every minute would spend a metered phone plan. 04:17 rather
# than the top of an hour, so it does not queue behind every other cron on the
# box. #232: it was shipped by #200 for #187 and never scheduled at all, so it
# had never run once.
# muster-refresh.sh is HOURLY, at :23. Hourly because the thing it collects is a
# key the far end can rotate, and a router that learns about a rotation a day
# late is a router that spends a day unable to talk to home. :23 because every
# other recurring job on this box fires at :00, and this one makes two network
# requests over what is often a metered phone leg.
#
# IT IS SAFE TO RUN WHEN muster IS UNREACHABLE, which is the common case for a
# travel router - musterwrt keeps the cached key on every failing path and the
# wrapper logs rather than alarms. See travel/gl-mt3000/muster-refresh.sh.
ssh_run "{ crontab -l 2>/dev/null | grep -vE '${CRON_OURS}'
           cat <<'LINES'
$(cron_lines)
LINES
         } | grep -v '^\$' > /tmp/ct.new
         crontab /tmp/ct.new; rm -f /tmp/ct.new"
CRON_DIFFERS="$(cron_differs)"
[[ -z "${CRON_DIFFERS}" ]] || die "the cron table did not stick: ${CRON_DIFFERS}"
echo "  cron: $(cron_lines | wc -l | tr -d ' ') lines of ours, read back whole"

# THE SAME LESSON THE DRIFT CHECK TAUGHT, APPLIED BEFORE IT IS RE-LEARNED.
#
# The block below this one exists because drift-check.sh was shipped, scheduled,
# read back as present, and was DEAD ON ARRIVAL for months - the cron loop above
# cannot tell a job that runs from a job that exits on its first line. So
# muster-refresh.sh is RUN ONCE HERE, at the one moment a human is watching, and
# what it wrote is read back.
#
# NOT FATAL ON ANY OUTCOME, and that is deliberate rather than lazy. This script
# is a refresher, never a precondition: the agent does not import it, does not
# wait for it, and starts from the cached key in keys.json. Failing a deploy
# because muster is behind a captive portal would make a Cloudflare incident
# able to stop a router being fixed - the exact coupling musterwrt.py refuses to
# create. What matters is that the operator SEES it now rather than discovering
# it in ninety days when a certificate lapses.
say "proving muster-refresh.sh can actually run"
muster_before=$(ssh_run "[ -f /etc/zippie/state/muster-refresh.log ] && wc -c < /etc/zippie/state/muster-refresh.log || echo 0")
muster_rc=0
ssh_run "/etc/zippie/muster-refresh.sh" >/dev/null 2>&1 || muster_rc=$?
muster_after=$(ssh_run "[ -f /etc/zippie/state/muster-refresh.log ] && wc -c < /etc/zippie/state/muster-refresh.log || echo 0")
muster_said=$(ssh_run "tail -1 /etc/zippie/state/muster-refresh.log 2>/dev/null" || true)
if ssh_run "[ -f /etc/zippie/muster/device.crt ]"; then
  if [[ "${muster_after}" -gt "${muster_before}" ]]; then
    echo "  muster-refresh: ran (exit ${muster_rc}) - ${muster_said}"
    [[ "${muster_rc}" -eq 2 ]] && echo "
   NOTE: exit 2 means muster ANSWERED and the answer was refused. The cached key
   is untouched and the bond is unaffected, but a rotation you believe happened
   has not. Read the line above before travelling."
  else
    echo "
   WARNING: muster-refresh.sh wrote nothing to its log. It is scheduled and it
   is on disk, and it is doing nothing - which is indistinguishable from working
   until a certificate expires. Run it by hand:
     ssh root@${HOST} 'sh -x /etc/zippie/muster-refresh.sh'"
  fi
else
  # Enrollment is a one-time act with a human in it (muster has no unattended
  # issuance), so a router that has not been enrolled is a normal state to
  # deploy to, not a defect. Say what it means rather than warning about it.
  echo "  muster-refresh: installed and scheduled; this router is not enrolled yet,
    so it will exit immediately every hour until it is. See docs/adr/0023."
fi

# --------------------------------------------- do the configured legs exist here?
# A config can parse, install, and run, and still name interfaces this router
# does not have. That is exactly what a router flashed from stock OpenWrt does to
# a config written against the vendor firmware, whose station interfaces have
# vendor-specific names: the agent starts, /api/status answers, and the leg never
# binds. Found by running this script against stock OpenWrt. NOT FATAL, because a
# leg whose radio is not up yet is also normal at this moment; LOUD, because
# nothing else says it.
say "checking the configured legs against the router's interfaces"
LEG_IFACES="$(python3 - "${CONFIG_SRC}" <<'LEGS'
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
with open(sys.argv[1], "rb") as fh:
    cfg = tomllib.load(fh)
for path in cfg.get("paths", []):
    match = path.get("match") or {}
    if match.get("type") == "interface" and match.get("interface"):
        print(path.get("name", "?"), match["interface"])
LEGS
)"
ROUTER_IFACES="$(ssh_run "ip -o link show | cut -d: -f2 | tr -d ' ' | cut -d@ -f1" || true)"
while read -r leg_name leg_iface; do
  [[ -z "${leg_name}" ]] && continue
  if grep -qx "${leg_iface}" <<< "${ROUTER_IFACES}"; then
    echo "  ${leg_name}: ${leg_iface} exists"
  else
    echo "  WARNING: leg '${leg_name}' matches interface '${leg_iface}', which this router does not have."
    echo "           The agent runs and the leg will never bind. Compare: ip -br link; iwinfo"
  fi
done <<< "${LEG_IFACES}"

# ------------------------------------------------------------ disarm the switch
# ONLY HERE. Everything above has proven the running agent is the one just
# installed; until that is true the router should still be able to rescue itself
# without anybody connected.
refuse_previous_agent
say "disarming the rollback"
if disarm_rollback; then
  DISARMED=1
  ssh_run "rm -rf ${REMOTE_ROOT}/zippie.deploy-rollback ${REMOTE_CONFIG}.deploy-rollback" || true
else
  # THE SNAPSHOTS STAY WHEN THE DISARM DID NOT. A line that is still armed is
  # going to fire, and a rollback that finds no snapshot restarts the agent on
  # whatever is installed - it says so in logread, and it is not a rescue.
  # Removing them here used to happen unconditionally, which would have turned
  # the one firing that matters into a restart of the very build it was armed
  # against.
  DISARMED=0
  echo "  WARNING: a rollback line is still armed - it will fire and revert this deploy"
fi

# ------------------------------------------------------------ record what we did
# LAST, AND ONLY ONCE THE DISARM SUCCEEDED. This block used to sit between the
# config install and the restart, and that ordering is zippie#21.
#
# What went wrong. The stamp records the sha256 of the config this deploy
# installed, and the agent compares it to the file it loaded to answer
# `config_matches_deploy`. Written early, the stamp described the deploy that
# was ABOUT to happen - and between that write and the disarm above sit the
# restart, the running-agent proof, the package installs, the helper-script
# md5 checks, the boot-enable check and the BSSID pin, every one of which can
# `die` with the rollback still armed. When the rollback then fired it restored
# the previous package and the previous `zippie.toml`, as designed, and left
# the stamp alone, because the stamp was never part of the snapshot. The
# router came back running the OLD config beside a stamp naming the NEW one,
# and `config_matches_deploy` went False for a reason that had nothing to do
# with anybody editing anything. An indicator that goes False for benign
# reasons is an indicator the operator learns to ignore, and then the next
# real drift is noise.
#
# The rendered config is where it showed: the repo scrubs `endpoint`, the
# renderer splices the router's own value in, and the stamp hashes that
# render. So the stamped hash matched neither the repo file nor the file the
# rollback had put back - three hashes, no two of them equal, and no way to
# tell from the router which one was ever true.
#
# Why the ordering rather than teaching the rollback to restore the stamp.
# The rollback runs from the router's own cron, after ssh may already be gone,
# so anything it restores has to be staged before the risky step - which is
# possible, but it makes two scripts responsible for one invariant and the
# first deploy to a fresh router (no previous stamp) a special case. Writing
# the stamp after the disarm needs nothing on the router and holds in every
# ordering by construction: a rollback that fires finds the previous stamp
# beside the previous files it restores, and a stamp that exists at all
# describes a deploy that survived its own rollback window. Until that moment
# the previous stamp stays in place, and a router mid-deploy reports
# `matches_deploy: False` against it - which is true: what it is running is
# not the last deploy that was proven.
#
# ONLY IF THE DISARM SUCCEEDED, for the same reason. A rollback still armed is
# going to restore the snapshot, so the previous stamp is the right one to
# leave. If the disarm actually worked and only its read-back failed, the
# router keeps running this build under the previous stamp until the next
# deploy records it - False, not a lie, and the warning above says which.
#
# `rollbacks_fired` IS READ HERE, not carried down from the top of the script.
# The pre-test fires the rollback deliberately, so the count has moved since
# then - and a stamp written with the older number would make the NEXT deploy
# report this deploy's own pre-test as an unexplained rescue, every time, until
# nobody reads the warning any more.
#
# WRITTEN ASIDE, HASHED, THEN MOVED, like the config: dropbear has no SFTP, so
# this crosses a pipe where a short write is silent, and a truncated stamp is
# read by build.py as "no stamp", which quietly turns every drift answer into
# unknown. The one file whose job is to be believed is checked the same way as
# the files it describes.
if [[ "${DISARMED}" -eq 1 ]]; then
  ROLLBACKS_NOW="$(ssh_run "wc -l < ${FIRED_MARKER} 2>/dev/null | tr -d ' '" 2>/dev/null || true)"
  ROLLBACKS_NOW="${ROLLBACKS_NOW:-0}"
  printf '{"commit":"%s","deployed_at":"%s","fingerprint":"%s","modules":%s,"config_sha256":"%s","engine_sha256":"%s","rollbacks_fired":%s}\n' \
    "${COMMIT}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${LOCAL_FP}" "${LOCAL_COUNT}" \
    "${CONFIG_SHA}" "${ENGINE_SHA}" "${ROLLBACKS_NOW}" > "${STAMP_LOCAL}"
  ssh_run "cat > ${STAMP}.new" < "${STAMP_LOCAL}" \
    || die "could not write ${STAMP}.new. The router IS running ${LOCAL_FP} and the
  rollback is disarmed; only the record of it failed. The previous stamp is
  still in place, so matches_deploy reads False until a deploy records this one."
  want="$(md5_of "${STAMP_LOCAL}")"
  got="$(ssh_run "md5sum ${STAMP}.new 2>/dev/null | cut -d' ' -f1")"
  if [[ "${want}" != "${got}" ]]; then
    ssh_run "rm -f ${STAMP}.new" || true
    die "${STAMP} differs after copy (want ${want}, got ${got}). The router IS
  running ${LOCAL_FP} and the rollback is disarmed; only the record of it
  failed, and the previous stamp was NOT replaced."
  fi
  ssh_run "mv ${STAMP}.new ${STAMP} && chmod 0644 ${STAMP}" \
    || die "could not move ${STAMP}.new into place. The router IS running
  ${LOCAL_FP} and the rollback is disarmed; the previous stamp is still there."
  echo "  ${STAMP}: ${COMMIT} / ${LOCAL_FP} / config ${CONFIG_SHA:0:16}"
else
  echo "  ${STAMP}: NOT written - the rollback is still armed, and when it fires"
  echo "  the previous stamp will be the true one. If it does not fire, the router"
  echo "  is running ${LOCAL_FP} under the previous stamp and matches_deploy reads"
  echo "  False until a deploy records it."
fi

say "deployed and verified"
echo "  ${HOST} is running ${LOCAL_FP} (${COMMIT})"
echo
echo "Confirm the live agent via the local console (:8787/) or GET /api/status"
echo "(over an SSH tunnel: ssh -N -L 8787:127.0.0.1:8787 ${HOST}):"
echo "  - legs_carrying >= 1, and paths[] reports expected in_bond, tier, and usage_gb"
echo "  - build.fingerprint == ${LOCAL_FP} and build.matches_deploy == true"
echo
echo "Deploy stamp on the router: ${STAMP}"
echo "matches_deploy is absent when no stamp exists yet, and false when the"
echo "running copy was edited after this deploy."
if [[ "${UNNAMED}" -gt 0 ]]; then
  echo
  echo "WARNING: ${UNNAMED} aliased client(s) still lease as '*', so the resolver reports"
  echo "them with no name until they renew. /etc/zippie/drift-check.sh lists them."
fi
