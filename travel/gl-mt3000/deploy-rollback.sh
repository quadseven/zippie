#!/bin/sh
# THE DEAD MAN'S SWITCH FOR A DEPLOY.
#
# A deploy restarts the agent. On this router the agent owns the default route
# at metric 1 and serves the bond, so restarting it can take away the very path
# the deploy is travelling over - and it did, on 2026-08-24: a CI runner reached
# the travel router over the tailnet, the tailnet needed the bond, the bond needed the agent,
# and `/etc/init.d/zippie stop` severed the connection before `start` could be
# sent. The router sat with the agent stopped and nothing scheduled to undo it.
#
# So this exists to be fired BY CRON, by the router, with nobody connected.
#
# IN /etc/zippie (overlayfs), NOT /tmp. A reboot mid-deploy must not wipe the
# thing whose job is to rescue the deploy.
#
# IT DISARMS ITSELF FIRST. A slow restore must not be started twice by the next
# minute's cron tick.
#
# ---------------------------------------------------------------------------
# IT SAYS OUT LOUD THAT IT RAN, IN TWO PLACES THAT SURVIVE (zippie#5).
#
# On 2026-08-29 this fired exactly as designed at 23:47:00, disarmed itself,
# restored package and config, and restarted the agent. It worked. And it was
# misdiagnosed during the incident as never having fired, because from outside
# the box there was no way to tell:
#
#   * it logged only to /tmp/zippie-deploy-rollback.log, and /tmp is tmpfs, so a
#     reboot erases the record of the rescue - which is precisely the situation
#     in which a rescue is most likely to have happened;
#   * it emitted nothing to `logread`, so the obvious `logread | grep rollback`
#     returned nothing for a successful run;
#   * and its crontab line is gone afterwards, correctly, because it disarms
#     itself - so the third place anybody looks also says "never ran".
#
# Three places to look, three of them saying no. So now:
#
#   `logger -t` puts a line in logread, which is what an operator greps and what
#   ships off the box, and FIRED_MARKER is an append-only record on overlayfs
#   that a reboot cannot erase and the next deploy reads back (see
#   scripts/deploy-openwrt.sh, "did a rollback fire since the last deploy").
#
# APPEND, NEVER TRUNCATE. Two firings in a week is a different story from one,
# and a marker that only holds the most recent firing erases the evidence of the
# first at the exact moment there is a pattern worth seeing.
#
# ---------------------------------------------------------------------------
# WITH THE ONE WORD `rehearse` IT PROVES ITSELF AND LEAVES THE AGENT ALONE (#783).
#
# Every deploy fires this once on purpose, before it changes anything. That used to
# be a full rollback, so every deploy took the bond down twice within a minute. The
# rehearsal still runs from the router's own cron, leaves the same evidence, disarms
# itself and restores the snapshot, but into a folder beside the live one. There it
# checks what a restart would need: the copy is complete, it imports, and it can read
# the saved config. The restart itself is proven by the deploy's own, a minute later.
#
# THE WORD COMES FROM THE CRONTAB LINE, never from a file or a setting. A leftover
# flag would turn the one firing that matters into a rehearsal; a line that has fired
# is gone.
LOG_FILE=/tmp/zippie-deploy-rollback.log
STATE_DIR=/etc/zippie/state
# SPELLED OUT IN FULL, not composed from ${STATE_DIR}. scripts/deploy-openwrt.sh
# reads this same file to report a rescue it did not perform, and a test pins the
# two literals equal - which it can only do if both are literals. A path assembled
# from a variable is a path that silently stops matching the moment either half
# moves, and the symptom would be a deploy that reports "no rollback fired",
# always, for ever.
FIRED_MARKER=/etc/zippie/state/deploy-rollback.fired
# The rehearsal's answer, "ok ..." or "failed ...", read by scripts/deploy-openwrt.sh.
REHEARSED=/etc/zippie/state/deploy-rollback.rehearsed
TAG=zippie-rollback
MODE="${1:-}"
REASON="${ZIPPIE_ROLLBACK_REASON:-deploy}"
[ "${MODE}" = rehearse ] && REASON=rehearsal

exec >>"${LOG_FILE}" 2>&1
echo "=== deploy rollback fired $(date) ==="

# BOTH RECORDS ARE WRITTEN BEFORE ANY RESTORE IS ATTEMPTED, not after. A restore
# that hangs or kills this shell must still leave evidence that the rescue
# started - "it fired and did not finish" and "it never fired" call for opposite
# responses from whoever is holding the router.
mkdir -p "${STATE_DIR}"
printf '%s fired reason=%s\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${REASON}" \
  >> "${FIRED_MARKER}"
if [ "${MODE}" = rehearse ]; then
  logger -t "${TAG}" "rollback rehearsal fired; the agent keeps running"
else
  logger -t "${TAG}" "deploy rollback FIRED (reason=${REASON}); restoring the previous package and config"
fi

crontab -l 2>/dev/null | grep -v 'deploy-rollback' | crontab -
/etc/init.d/cron reload 2>/dev/null || true
echo "disarmed"

ROOT=/opt/zippie-agent

# One line per file, so a copy that stopped part way does not match.
contents() {
  (cd "$1" && find . -type f -exec md5sum {} \; | sort)
}

# THE NEWEST TWO FAILED COPIES STAY AS EVIDENCE, older ones go: each is about 5 MB on
# a small overlay. Only names this script makes itself, zippie.failed.<number>, so a
# copy somebody else put aside is never touched. Called last, when the agent runs.
prune_failed_copies() {
  kept=0
  # shellcheck disable=SC2045  # the names are ours and hold no spaces
  for old in $(ls -dt "${ROOT}"/zippie.failed.[0-9]* 2>/dev/null); do
    case "${old##*/zippie.failed.}" in *[!0-9]*) continue ;; esac
    kept=$((kept + 1))
    [ "${kept}" -le 2 ] && continue
    rm -rf "${old}"
    echo "removed the old failed copy ${old}"
  done
}

rehearse() {
  if [ ! -d "${ROOT}/zippie.deploy-rollback" ]; then
    echo "ok nothing to restore on a first install"
    return
  fi
  copy="${ROOT}/zippie.rehearsal"
  rm -rf "${copy}"
  mkdir -p "${copy}"
  if ! cp -a "${ROOT}/zippie.deploy-rollback" "${copy}/zippie"; then
    echo "failed: the package could not be copied"
  elif [ "$(contents "${ROOT}/zippie.deploy-rollback")" != "$(contents "${copy}/zippie")" ]; then
    echo "failed: the restored copy differs from the snapshot"
  # FROM INSIDE THE COPY: `python3 -c` looks in the current folder before PYTHONPATH.
  elif ! (cd "${copy}" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${copy}" python3 -c '
import os, sys
import zippie.agent
from zippie.config import load_config
if os.path.exists(sys.argv[1]):
    load_config(sys.argv[1])
' /etc/zippie/zippie.toml.deploy-rollback >&2); then
    echo "failed: the restored package does not import or cannot read the saved config"
  else
    echo "ok the restored package imports and reads the saved config"
  fi
  rm -rf "${copy}"
}

if [ "${MODE}" = rehearse ]; then
  verdict="$(rehearse)"
  # Written whole, then renamed: the deploy polls this file.
  echo "${verdict}" > "${REHEARSED}.new"
  mv "${REHEARSED}.new" "${REHEARSED}"
  logger -t "${TAG}" "rollback rehearsal: ${verdict}"
  prune_failed_copies
  exit 0
fi

if [ -d "${ROOT}/zippie.deploy-rollback" ]; then
  # MOVE ASIDE, NEVER DELETE FIRST. The old order removed the package and
  # then copied the backup, so a copy that failed part way (the overlay
  # has about 8 MB free) left no package at all for the restart below:
  # the rescuer stranded the router it was armed to rescue. A move costs
  # no extra space, keeps a restorable copy, and keeps the evidence of
  # what was installed when the deploy went wrong.
  if [ -d "${ROOT}/zippie" ]; then
    mv "${ROOT}/zippie" "${ROOT}/zippie.failed.$$"
    # A move keeps the old time, and the pruning below goes by age.
    touch "${ROOT}/zippie.failed.$$"
    echo "moved the installed package aside to ${ROOT}/zippie.failed.$$"
  fi
  cp -a "${ROOT}/zippie.deploy-rollback" "${ROOT}/zippie"
  echo "restored package from ${ROOT}/zippie.deploy-rollback"
  logger -t "${TAG}" "restored package from ${ROOT}/zippie.deploy-rollback"
else
  echo "NO PACKAGE SNAPSHOT - leaving the package alone"
  # NOT SILENT. A rollback with nothing to restore still has to restart the
  # agent, and an operator reading logread needs to know it restarted onto
  # whatever was already there rather than onto a known-good copy.
  logger -t "${TAG}" "NO PACKAGE SNAPSHOT - restarting on whatever is installed"
fi

if [ -f /etc/zippie/zippie.toml.deploy-rollback ]; then
  cp /etc/zippie/zippie.toml.deploy-rollback /etc/zippie/zippie.toml
  echo "restored config"
  logger -t "${TAG}" "restored /etc/zippie/zippie.toml"
fi

# RESTART LAST, and unconditionally. Even with nothing to restore, an agent that
# was stopped by a half-finished deploy has to be started again - that is the
# state this fired for.
/etc/init.d/zippie stop 2>/dev/null || true
sleep 2
/etc/init.d/zippie start
echo "agent restarted"
ip route show default

# THE LAST LINE, AFTER THE RESTART, AND IT CARRIES THE DEFAULT ROUTE. "The
# rollback finished" and "the router has a way out again" are different claims,
# and the second is the one anybody actually cares about at 23:47.
logger -t "${TAG}" "agent restarted; default route: $(ip route show default | tr '\n' ' ')"
prune_failed_copies
