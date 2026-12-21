#!/bin/sh
# Does the agent running on this router still equal what is on main?
#
# Optional self-report for a router that is outside the control plane's tailnet.
# The control plane compares reachable devices without a device credential.
#
# WHY FINGERPRINT AND NOT COMMIT. A commit comparison alarms on every docs-only
# merge. Measured 2026-08-17: the router sat on 08d4368 while main was a2f6c47,
# and the agent was byte-identical - the difference was CONTEXT.md. The
# fingerprint is a digest over the package's .py bytes, so it moves only when
# the code moves.
#
# WHY IT FETCHES ITS OWN COPY. The same day, a fingerprint computed from a stale
# working checkout reported drift that did not exist. A drift checker that
# trusts any tree it did not just fetch will page about its own staleness.
set -u

REPO="${ZIPPIE_REPO:-quadseven/zippie}"
REF="${ZIPPIE_REF:-main}"
# MUST equal REMOTE_PKG in scripts/deploy-openwrt.sh. It did not until #232: the
# default was /etc/zippie/app/zippie, which has never existed on this router, so
# every run would have exited 1 on "cannot fingerprint the local package" - had
# anything ever run it. tests/test_deploy_wires_the_drift_check.py now fails if
# these two drift apart again.
PKG_LOCAL="${ZIPPIE_PKG:-/opt/zippie-agent/zippie}"
CONFIG_LOCAL="${ZIPPIE_CONFIG:-/etc/zippie/zippie.toml}"
PERSIST="${ZIPPIE_WATCHDOG_PERSIST_DIR:-/etc/zippie}"

log() { logger -t zippie-drift "$*"; echo "$(date -u +%FT%TZ) $*"; }
cleanup() { rm -rf "$WORK"; }

dd_event() {   # title, text, alert_type
    (
        [ -f "$PERSIST/env" ] || exit 0
        . "$PERSIST/env" 2>/dev/null
        [ -n "${DD_API_KEY:-}" ] || exit 0
        _site="${DD_SITE:-datadoghq.com}"
        _tags="${PATHBOND_TAGS:-device:travel-router}"
        curl -sS --connect-timeout 5 -m 10 -X POST "https://api.${_site}/api/v1/events" \
            -H "Content-Type: application/json" -H "DD-API-KEY: ${DD_API_KEY}" \
            -d "{\"title\":\"$1\",\"text\":\"$2\",\"alert_type\":\"$3\",\"aggregation_key\":\"zippie-drift\",\"tags\":[\"service:zippie\",\"source:drift-check\",\"${_tags}\"]}" \
            >/dev/null 2>&1
    ) || true
}

[ -f "$PERSIST/env" ] && . "$PERSIST/env" 2>/dev/null

# LOCAL STATE FIRST, AND WITHOUT A TOKEN. Who may log in and whether DNS names
# its clients are facts about this box alone, so they are judged before the
# optional fetch below and survive its early exits. Each problem is one line:
# a key is named by its comment, the profile is never printed (identity-check.sh).
identity_rc=0
if [ -f "$PERSIST/identity-check.sh" ]; then
    . "$PERSIST/identity-check.sh"
    identity_drift=$( {
        resolver_drift
        client_names_drift
        ssh_keys_drift "$PERSIST/ssh-key-comments" "${ZIPPIE_AUTHORIZED_KEYS:-/etc/dropbear/authorized_keys}"
    } 2>/dev/null )
    if [ -n "$identity_drift" ]; then
        identity_rc=2
        echo "$identity_drift" | while IFS= read -r line; do log "DRIFT: $line"; done
        dd_event "Zippie router login keys or resolver drifted" \
            "drift-check.sh found: $(echo "$identity_drift" | tr '\n' ';'). Re-run scripts/deploy-openwrt.sh with --ssh-keys and NEXTDNS_PROFILE from the secret store." \
            "warning"
    fi
fi
# No helper means a router the deploy has not reached since this check existed:
# nothing to compare, and the optional self-report below stays one quiet line.

GH_TOKEN="${ZIPPIE_GH_TOKEN:-}"
if [ -z "$GH_TOKEN" ]; then
    log "token absent; skipping optional router drift self-report"
    exit "$identity_rc"
fi
WORK="$(mktemp -d 2>/dev/null || echo /tmp/drift.$$)"
trap cleanup EXIT

# What is on disk here, right now. Recomputed rather than read from build.json,
# because the stamp is the one part a deploy can lie about.
local_fp=$(PYTHONPATH="$(dirname "$PKG_LOCAL")" python3 -c "
from pathlib import Path
from zippie import build
print(build.fingerprint(Path('$PKG_LOCAL')))
" 2>/dev/null)
if [ -z "$local_fp" ]; then
    log "cannot fingerprint the local package at $PKG_LOCAL - not reporting drift on a failed read"
    exit 1
fi

# Web root guard against TESTKEY / throwaway APKs (zippie#241).
# A TESTKEY APK in /www previously reached production handsets over HTTP.
# Purge and alarm if found in the web root.
for apk in /www/*TESTKEY*.apk /www/*throwaway*.apk; do
    if [ -f "$apk" ]; then
        log "FOUND TESTKEY/throwaway APK IN /www ($apk) - REMOVING"
        rm -f "$apk" 2>/dev/null || true
        dd_event "TESTKEY APK found in router web root" \
            "drift-check.sh found and removed $apk from /www. Web root must not serve throwaway builds." \
            "error"
    fi
done

# Fetch the tree as $REF has it. One tarball request; listing files
# individually would be many requests on a metered uplink.
#
# The api.github.com tarball endpoint accepts the optional token;
# it redirects to a signed URL, and curl does not forward the Authorization
# header across hosts, so the token is not handed to the storage backend.
mkdir -p "$WORK/src"
http_code=$(curl -sSL --connect-timeout 10 -m 120 \
    -H "Authorization: Bearer $GH_TOKEN" \
    -H "Accept: application/vnd.github+json" \
    -o "$WORK/src.tar.gz" -w '%{http_code}' \
    "https://api.github.com/repos/$REPO/tarball/$REF" 2>/dev/null) || http_code=""

case "${http_code:-000}" in
  200)
    ;;
  401|403|404)
    # NOT the same as an unreachable uplink, and it must not be silent. This is
    # a misconfiguration - an expired or under-scoped token - and it
    # will never fix itself. Treating it like a flat tyre is what let this
    # script look healthy while doing nothing.
    log "CANNOT READ $REPO@$REF: HTTP $http_code. This is a credential problem, not a network one."
    dd_event "Zippie drift check cannot read the repo" \
        "drift-check.sh got HTTP $http_code fetching $REPO@$REF with its configured ZIPPIE_GH_TOKEN. Check its read-only Contents scope or remove it to disable optional self-reporting." \
        "error"
    exit 3
    ;;
  *)
    # A FETCH FAILURE IS NOT DRIFT. This router is frequently on a metered or
    # absent uplink; reporting drift because github was unreachable would make
    # the check untrustworthy exactly when the bond is unhealthy.
    log "could not fetch $REPO@$REF (curl said '${http_code:-no response}') - skipping (this is not a drift result)"
    [ "$identity_rc" -eq 0 ] || exit "$identity_rc"
    exit 0
    ;;
esac

if ! tar -xzf "$WORK/src.tar.gz" -C "$WORK/src" 2>/dev/null; then
    log "fetched $REPO@$REF but could not untar it - skipping (this is not a drift result)"
    [ "$identity_rc" -eq 0 ] || exit "$identity_rc"
    exit 0
fi

remote_pkg=$(find "$WORK/src" -type d -path "*/travel/bond-agent/zippie" | head -1)
[ -n "$remote_pkg" ] || { log "fetched tree has no travel/bond-agent/zippie - layout changed?"; exit 1; }

remote_fp=$(PYTHONPATH="$(dirname "$remote_pkg")" python3 -c "
from pathlib import Path
from zippie import build
print(build.fingerprint(Path('$remote_pkg')))
" 2>/dev/null)
[ -n "$remote_fp" ] || { log "could not fingerprint the fetched tree"; exit 1; }

# THE CONFIG COUNTS TOO. Since #228 zippie.toml is a deployed artifact, and
# before that it was the thing quietly drifting: on 2026-08-18 the router ran
# post-#161 code against a pre-#161 config for six days, and a fingerprint-only
# check like this one passes on exactly that. Comparing only the .py bytes would
# have made this script agree with the bug it exists to find.
config_note=""
config_drifted=0
remote_cfg=$(find "$WORK/src" -type f -path "*/travel/gl-mt3000/zippie.toml" | head -1)
if [ ! -f "$CONFIG_LOCAL" ]; then
    # UNKNOWN, not drift. A router deployed before #228 has no config at this
    # path, and reporting drift for it would be alarming about the absence of a
    # file this check cannot see the deploy history of.
    config_note=" (config not compared: no $CONFIG_LOCAL)"
elif [ -z "$remote_cfg" ]; then
    config_note=" (config not compared: $REF has no travel/gl-mt3000/zippie.toml)"
else
    # NORMALIZED, not a raw byte hash. `endpoint`, `server_public_key` and
    # `lan_endpoints` in `[home]` are permanent, per-router placeholders in
    # the checked-in file once this repo went public - see
    # `normalized_config_fingerprint`'s own docstring. A raw sha256sum here
    # reported drift on every router, forever, which is the exact
    # false-positive this whole script exists to refuse.
    local_cfg_sha=$(PYTHONPATH="$(dirname "$PKG_LOCAL")" python3 -c "
from pathlib import Path
from zippie import build
print(build.normalized_config_fingerprint(Path('$CONFIG_LOCAL')))
" 2>/dev/null)
    remote_cfg_sha=$(PYTHONPATH="$(dirname "$PKG_LOCAL")" python3 -c "
from pathlib import Path
from zippie import build
print(build.normalized_config_fingerprint(Path('$remote_cfg')))
" 2>/dev/null)
    if [ -z "$local_cfg_sha" ] || [ -z "$remote_cfg_sha" ]; then
        config_note=" (config not compared: could not hash one side)"
    elif [ "$local_cfg_sha" != "$remote_cfg_sha" ]; then
        config_drifted=1
        config_note=" CONFIG: router $(echo "$local_cfg_sha" | cut -c1-16) vs $REF $(echo "$remote_cfg_sha" | cut -c1-16)"
    fi
fi

code_drifted=0
[ "$local_fp" = "$remote_fp" ] || code_drifted=1

if [ "$code_drifted" -eq 0 ] && [ "$config_drifted" -eq 0 ]; then
    log "no drift: router and $REF both $local_fp$config_note"
    exit "$identity_rc"
fi

if [ "$code_drifted" -eq 1 ]; then
    log "DRIFT: router is running $local_fp but $REF is $remote_fp$config_note"
    dd_event "Zippie router has drifted from $REF" \
        "The agent on the travel router fingerprints $local_fp; $REF fingerprints $remote_fp.$config_note Either a change was merged and never deployed, or the running copy was edited by hand. Deploy with scripts/deploy-openwrt.sh, or find out who wrote to the box." \
        "warning"
else
    # Code identical, config not. This is the #228 case exactly, and it is worth
    # its own message: "deploy the agent" is the wrong instruction when the
    # agent is already correct and only the config is stale.
    log "DRIFT: code matches $local_fp but the config does not.$config_note"
    dd_event "Zippie router config has drifted from $REF" \
        "The agent on the travel router matches $REF ($local_fp), but /etc/zippie/zippie.toml does not.$config_note A config change was merged and never deployed, or the file was edited on the box. Deploying changes the shape of the bond - which legs exist and what they are capped at - so run scripts/deploy-openwrt.sh with someone watching." \
        "warning"
fi
exit 2
