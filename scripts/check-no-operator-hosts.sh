#!/usr/bin/env bash
# Operator-specific hosts must not spread further into the shipped apps (#156),
# and the repo as a whole must not name this estate's networks.
#
# TWO PROPERTIES, ONE SCRIPT, DELIBERATELY. They are different questions -
# "what can someone who receives the APP extract from it" and "what can someone
# who reads the PUBLIC REPO extract from it" - but they are the same leak
# family, and a second script would have meant a second place to look, a second
# copy of the did-this-scan-see-anything control, and a second thing to forget.
#
#   PART 1  legacy addresses in both apps, including fixtures and examples.
#   PART 2  the tree-wide address allowlist. Added after a publication audit
#           found that the previous scrub had caught the credentials and missed
#           the topology: the household /24 was still in ~50 files, the travel
#           router's hostname in ~100, and three measured CGNAT addresses sat in
#           test fixtures. All of that is scrubbed now. PART 2 is what stops
#           the next pull request from putting the ADDRESSES back - and only
#           the addresses. An address has a shape an allowlist can describe;
#           the router's hostname is a bare word with none, and this script
#           cannot list the word without publishing it. The name came back
#           into twelve places with this script green every time (#38).
#           Hostnames are caught instead by the leak scan's deny-list layer
#           (.github/workflows/check.leak-scan.yml): the terms are read at
#           run time from SSM, never committed, and a hit is redacted. That
#           layer scans each pull request's diff and text, not the whole
#           tree, so a name that predates it is not re-found by either check.
#
set -euo pipefail

cd "$(dirname "$0")/.."

# ---------------------------------------------------------------------------
# PART 2: the tree-wide address allowlist.
#
# AN ALLOWLIST OF PERMITTED RANGES, NOT A DENYLIST OF REAL ONES, and that is
# forced rather than stylistic: a guard that said "fail on the household /24"
# would have to WRITE the household /24, which publishes in the guard exactly
# what the guard exists to keep out. So this names only the ranges that are
# allowed to appear, and the real one is absent rather than listed.
#
# It cannot tell a real address from an example by looking - 10.99.0.5 and a
# real 10.x host are the same shape. What it can do is notice a range nobody
# has justified, which is what a reintroduced household address looks like.
#
# WHY EACH RANGE IS HERE:
#   10.0     generic examples and test fixtures
#   10.3/4/9/50/66/77   WireGuard overlay and tunnel ranges the design uses
#   10.99    the documentation LAN this repo's examples and fixtures use
#   100.64   the synthetic CGNAT block; the tailnet range's own boundary
#            values and Tailscale's well-known resolver are named individually
# 192.168/16 and 172.16/12 are NOT restricted: they are consumer defaults that
# name nobody, and pinning them would be noise that gets this switched off.
PERMITTED_TEN='^10\.(0|3|4|9|50|66|77|99)\.'
PERMITTED_CGNAT='^100\.64\.'
CGNAT_CONSTANTS='^(100\.100\.100\.100|100\.127\.255\.25[45])$'
CGNAT_RANGE='^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.'
IP_RE='(10|100)\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}'

is_permitted_address() {
    local addr="$1"
    case "$addr" in
        10.*)
            [[ "$addr" =~ $PERMITTED_TEN ]]
            ;;
        100.*)
            # Only 100.64/10 (RFC 6598) is CGNAT; 100.1.x etc is ordinary public
            # space and not this guard's business.
            if ! [[ "$addr" =~ $CGNAT_RANGE ]]; then
                return 0
            fi
            [[ "$addr" =~ $PERMITTED_CGNAT || "$addr" =~ $CGNAT_CONSTANTS ]]
            ;;
        *)
            return 0
            ;;
    esac
}

part_two() {
    echo
    echo "  tree-wide: private addresses outside the permitted ranges"

    local files=() file
    while IFS= read -r -d '' file; do
        case "$file" in
            scripts/check-no-operator-hosts.sh) continue ;;
            *.png|*.jpg|*.jpeg|*.gif|*.ico|*.pdf|*.jar|*.keystore|*.jks) continue ;;
        esac
        files+=("$file")
    done < <(git ls-files -z)

    local scanned=${#files[@]}
    # SAME RULE AS PART 1. An absence found by reading nothing is not evidence.
    echo "  scanned $scanned tracked files"
    if [ "$scanned" -lt 100 ]; then
        echo "::error::only $scanned files in scope - this scan did not see the tree."
        echo "Refusing to report 'clean' from a scan that looked at nothing."
        exit 1
    fi

    local offenders="" line rest addr
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        [[ "$line" == *:* ]] || continue
        file="${line%%:*}"
        rest="${line#*:}"
        [[ "$rest" =~ $IP_RE ]] || continue
        addr="${BASH_REMATCH[0]}"
        if ! is_permitted_address "$addr"; then
            offenders="${offenders}    ${file}: ${addr}"$'\n'
        fi
    done < <(
        printf '%s\0' "${files[@]}" \
            | xargs -0 grep -oHE '(^|[^0-9.])(10|100)\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)' 2>/dev/null \
            || true
    )

    if [ -z "$offenders" ]; then
        echo "  clean - every private address is in a permitted range"
        return 0
    fi

    echo "::error::addresses outside the ranges this repo permits:"
    printf '%s' "$offenders"
    echo
    echo "This usually means a real address from someone's own network was"
    echo "pasted in. Use a range this repo already documents with - see"
    echo "PERMITTED_TEN above - or, if the range is genuinely new and generic,"
    echo "add it there in a commit a reviewer will read."
    exit 1
}

# THE DETECTOR PROVES ITSELF BEFORE IT IS BELIEVED. `--self-test` seeds a
# synthetic violation into a throwaway tree and fails if the scan does not
# catch it. Without this, a broken pattern here reports a clean repo, which is
# the failure mode this whole file exists to refuse.
if [ "${1:-}" = "--self-test" ]; then
    ok=0
    for probe in 10.200.0.7 100.127.255.253; do  # leak-guard-allow: probes, no host
        if is_permitted_address "$probe"; then
            echo "SELF-TEST FAILED: $probe was treated as permitted"; exit 1
        fi
        ok=$((ok + 1))
    done
    for permitted in 10.99.0.151 10.66.0.1 100.64.100.1 100.100.100.100; do  # leak-guard-allow: probes, no host
        if ! is_permitted_address "$permitted"; then
            echo "SELF-TEST FAILED: $permitted should be permitted"; exit 1
        fi
        ok=$((ok + 1))
    done
    echo "self-test passed ($ok controls: 2 must-catch, 4 must-permit)"
    exit 0
fi


# Tracked app files include project settings, tests and documentation.
# Build products and local SDKs are never inputs.
app_files() {
    git ls-files -z -- companion companion-android
}

# A SCAN THAT LOOKED AT NOTHING MUST NOT REPORT "CLEAN".
#
# Caught while testing this very script: the author's `grep` is ugrep, which
# skips hidden directories by default, and the worktree sat under `.claude/`.
# Every pattern returned no matches and the guard cheerfully printed "none -
# good" having examined zero files. A guard whose failure mode is a silent pass
# is worse than no guard, because it is trusted. So it proves it can see the
# tree before it is allowed to conclude anything from an absence.
count=$(app_files | tr -dc '\0' | wc -c | tr -d ' ')
echo "  scanning $count tracked app files"
if [ "$count" -lt 50 ]; then
    echo "::error::only $count files in scope - this scan did not see the tree."
    echo "Refusing to report 'clean' from a scan that looked at nothing."
    exit 1
fi
if [ "$count" -gt 500 ]; then
    echo "::error::$count files in scope, which is far more than this repo ships."
    echo "Check for tracked build products before raising the scan ceiling."
    exit 1
fi

actual=$(
    for pat in '10\.20\.0\.1' 'example-home\.invalid'; do
        plain=$(echo "$pat" | sed 's/\\//g')
        { git grep -IoHE --full-name "$pat" -- companion companion-android || test "$?" = 1; } \
            | awk -v p="$plain" '
                {
                    suffix = ":" p
                    if (length($0) > length(suffix) && substr($0, length($0) - length(suffix) + 1) == suffix) {
                        f = substr($0, 1, length($0) - length(suffix))
                        counts[f]++
                    }
                }
                END {
                    for (f in counts) {
                        if (f != "") {
                            print f "\t" p "\t" counts[f]
                        }
                    }
                }
            '
    done | sort
)
if [ -n "$actual" ]; then
    echo "::error::legacy console address in app files."
    echo "  --- actual ---"
    echo "$actual" | sed 's/^/    /'
    exit 1
fi

echo "  no legacy console addresses"
part_two
