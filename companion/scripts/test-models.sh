#!/usr/bin/env bash
# Runs the companion's model tests: generated, overlapping calls against the
# kit's real code. Needs Swift 6, Node and, for the first run, the network.
#
#   companion/scripts/test-models.sh                  200 runs, all must pass
#   companion/scripts/test-models.sh --plant-bug      the same with the planted
#                                                     bug: must fail, exit 1
#   companion/scripts/test-models.sh --replay TOKEN   one failure again; add
#                                                     --plant-bug for a planted one
set -euo pipefail
cd "$(dirname "$0")/../ModelTests"
[ -x node_modules/.bin/tear ] || npm ci --ignore-scripts --no-audit --no-fund
swift build --product relay-toggle-model
host="$(swift build --show-bin-path)/relay-toggle-model"
case " $* " in
  *" --replay "* | *" --runs "*) ;;
  *) set -- --runs 200 "$@" ;;
esac
exec node_modules/.bin/tear test --host "$host" --test relay-toggle "$@"
