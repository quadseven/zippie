#!/usr/bin/env bash
# Runs the companion's model tests: generated, overlapping calls against the
# kit's real code. Needs Swift 6, Node and, for the first run, the network.
#
#   test-models.sh                          each test, 200 runs, all must pass
#   test-models.sh --test NAME --plant-bug  one test with its planted bug: must
#                                           fail, exit 1
#   test-models.sh --test NAME --replay TOKEN
#                                           one failure again; add --plant-bug
#                                           for a planted one
#
# The tests: relay-toggle, tap-during-stop.
set -euo pipefail
cd "$(dirname "$0")/../ModelTests"
[ -x node_modules/.bin/tear ] || npm ci --ignore-scripts --no-audit --no-fund
swift build --product relay-toggle-model
host="$(swift build --show-bin-path)/relay-toggle-model"
case " $* " in
  *" --replay "* | *" --runs "*) ;;
  *) set -- --runs 200 "$@" ;;
esac
case " $* " in
  *" --test "*) exec node_modules/.bin/tear test --host "$host" "$@" ;;
esac
for name in relay-toggle tap-during-stop; do
  node_modules/.bin/tear test --host "$host" --test "$name" "$@"
done
