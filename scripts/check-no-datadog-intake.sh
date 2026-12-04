#!/usr/bin/env bash
# Fail when a companion app names a Datadog intake again. Both companions had
# their direct reporting removed (#405); this keeps a copied snippet or a
# restored dependency from bringing it back.
#
# Usage: check-no-datadog-intake.sh [repo-root]
# Reads tracked files only, so local build output cannot fail it.
set -euo pipefail

root="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
pattern='datadoghq|http-intake\.logs'

for tree in companion companion-android; do
  # An empty or renamed tree would pass by scanning nothing.
  [ -n "$(git -C "$root" ls-files -- "$tree")" ] || {
    echo "::error::no tracked files under $tree - nothing was scanned"
    exit 1
  }
done

status=0
hits="$(git -C "$root" grep -n -i -E "$pattern" -- companion companion-android)" || status=$?
case "$status" in
  0)
    echo "::error::a companion tree names a Datadog intake (#405):"
    printf '%s\n' "$hits"
    exit 1 ;;
  1) echo "clean - no Datadog intake reference in companion/ or companion-android/" ;;
  *)
    echo "::error::git grep failed with status $status"
    exit 1 ;;
esac
