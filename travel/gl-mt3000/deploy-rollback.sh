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
# Before touching the package, a real rollback changes its daily job to a
# five-minute retry. Only a restored agent that answers disarms it.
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
ROOT=/opt/zippie-agent
CONFIG=/etc/zippie/zippie.toml
BUNDLE="${ROOT}/zippie.deploy-rollback-set"
PREVIOUS="${BUNDLE}.previous"
VOLATILE_ATTEMPTS="${LOG_FILE}.attempts"
LOCK="${LOG_FILE}.lock"

exec >>"${LOG_FILE}" 2>&1

# Compare file contents before publishing a staged snapshot. The package and
# config are one generation, so a failed refresh can't pair a new config with
# an earlier package. The previous directory also covers a cut between moves.
contents() {
  (cd "$1" && find . -type f -exec md5sum {} \; | sort)
}

check_package() {
  (cd "$1" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$1" python3 -c '
import os, sys
import zippie.agent
if os.path.exists(sys.argv[1]):
    from zippie.config import load_config
    load_config(sys.argv[1])
' "$2")
}

save_snapshot() {
  pending=$(mktemp -d "${BUNDLE}.new.XXXXXX") || return 1
  trap 'rm -rf "${pending}"' EXIT
  if [ -d "${ROOT}/zippie" ]; then
    cp -a "${ROOT}/zippie" "${pending}/zippie" || return 1
    [ "$(contents "${ROOT}/zippie")" = "$(contents "${pending}/zippie")" ] || return 1
  elif [ -d "${BUNDLE}/zippie" ] || [ -d "${PREVIOUS}/zippie" ]; then
    return 1 # A missing live package is not a first install if one was saved.
  fi
  if [ -d "${pending}/zippie" ] || [ -f "${CONFIG}" ] ||
      [ -f "${BUNDLE}/config" ] || [ -f "${PREVIOUS}/config" ]; then
    [ -f "${CONFIG}" ] || return 1
    cp -p "${CONFIG}" "${pending}/config" || return 1
    cmp -s "${CONFIG}" "${pending}/config" || return 1
  fi
  if [ -d "${pending}/zippie" ]; then
    check_package "${pending}" "${pending}/config" || return 1
  fi
  if [ -d "${BUNDLE}" ]; then
    rm -rf "${PREVIOUS}" && mv "${BUNDLE}" "${PREVIOUS}" || return 1
  fi
  mv "${pending}" "${BUNDLE}" || return 1
  rm -rf "${PREVIOUS}"
  rm -f "${VOLATILE_ATTEMPTS}" "${VOLATILE_ATTEMPTS}.capped" ||
    logger -t "${TAG}" "could not clear temporary restart count for new snapshot"
}

if [ "${MODE}" = snapshot ]; then
  save_snapshot
  exit $?
fi

# ONE RESTORE AT A TIME. A restore arms its own five-minute retry and then takes
# minutes, so cron can fire that retry while the first run still waits for the agent;
# a second run would stop the agent the first one just started. The kernel drops the
# lock when this shell ends, killed or not. Only a lock that somebody HOLDS stops a
# run: one that cannot be made must not cancel a rescue. /tmp, so a reboot clears it.
if [ "${MODE}" != rehearse ] && (: >>"${LOCK}"); then
  exec 9>>"${LOCK}"
  python3 -c '
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(75)
'
  if [ "$?" -eq 75 ]; then
    logger -t "${TAG}" "another restore is still running; leaving it alone"
    exit 0
  fi
fi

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

without_rollback_job() {
  awk -v mode="$1" '
    $6 ~ /(^|\/)deploy-rollback\.sh$/ {
      if (mode == "rehearse" && NF == 7 && $7 == "rehearse") next
      if (mode == "real" && (NF == 6 || (NF == 7 && $7 == "retry"))) next
    }
    mode == "real" && NF == 8 && $7 == "boot_rollback" && $8 ~ /(^|\/)deploy-rollback\.sh$/ { next }
    { print }
  '
}

disarm() {
  original=$(crontab -l) || return 1
  printf '%s\n' "${original}" | without_rollback_job "$1" | crontab - || return 1
  if /etc/init.d/cron reload 9>&-; then
    return 0
  fi
  # The table changed but the reload failed. Reinstall the pending line so a
  # restart of cron or the router still picks it up.
  printf '%s\n' "${original}" | crontab - ||
    logger -t "${TAG}" "could not restore cron table after reload failure"
  return 1
}

retry_soon() {
  tab=$(crontab -l) || return 1
  retry_line='*/5 * * * * /etc/zippie/deploy-rollback.sh retry'
  if printf '%s\n' "${tab}" | grep -Fqx "${retry_line}"; then
    return 0
  fi
  {
    printf '%s\n' "${tab}" | without_rollback_job real
    printf '%s\n' "${retry_line}"
  } | crontab - || return 1
  /etc/init.d/cron reload 9>&-
}

if [ ! -d "${BUNDLE}" ] && [ -d "${PREVIOUS}" ]; then
  BUNDLE="${PREVIOUS}"
fi
if [ -d "${BUNDLE}" ]; then
  saved_package="${BUNDLE}/zippie"
  saved_config="${BUNDLE}/config"
  attempt_file="${BUNDLE}/attempts"
else
  saved_package="${ROOT}/zippie.deploy-rollback"
  saved_config=/etc/zippie/zippie.toml.deploy-rollback
  attempt_file="${STATE_DIR}/deploy-rollback.attempts"
fi

# One whole path per line, and only a name this script makes: a name with a space or a
# line break in it must never become a second path to remove.
is_failed_copy() {
  case "$1" in "${ROOT}"/zippie.failed.*) ;; *) return 1 ;; esac
  case "${1#"${ROOT}"/zippie.failed.}" in ''|*[!0-9]*) return 1 ;; esac
}

# THE NEWEST TWO FAILED COPIES STAY AS EVIDENCE, older ones go: each is about 5 MB on
# a small overlay. Only names this script makes itself, zippie.failed.<number>, so a
# copy somebody else put aside is never touched. Called last, when the agent runs.
prune_failed_copies() {
  kept=0
  ls -dt "${ROOT}"/zippie.failed.[0-9]* 2>/dev/null | while IFS= read -r old; do
    is_failed_copy "${old}" || continue
    kept=$((kept + 1))
    [ "${kept}" -le 2 ] && continue
    rm -rf "${old}"
    echo "removed the old failed copy ${old}"
  done
}

space_is_short() {
  free_kib=$(df -Pk "${CONFIG%/*}" | awk 'NR == 2 {print $4}')
  case "${free_kib}" in ''|*[!0-9]*) return 1 ;; esac
  # Reserve room for the small config and changes to directory entries.
  [ "${free_kib}" -lt 128 ]
}

make_restore_room() {
  space_is_short || return 0
  ls -dtr "${ROOT}"/zippie.failed.[0-9]* 2>/dev/null | while IFS= read -r old; do
    is_failed_copy "${old}" || continue
    if rm -rf "${old}"; then
      logger -t "${TAG}" "removed older failed copy to make room for rollback"
    fi
    space_is_short || break
  done
}

rehearse() {
  if [ ! -d "${saved_package}" ]; then
    echo "ok nothing to restore on a first install"
    return
  fi
  copy="${ROOT}/zippie.rehearsal"
  rm -rf "${copy}"
  mkdir -p "${copy}"
  if ! cp -a "${saved_package}" "${copy}/zippie"; then
    echo "failed: the package could not be copied"
  elif [ "$(contents "${saved_package}")" != "$(contents "${copy}/zippie")" ]; then
    echo "failed: the restored copy differs from the snapshot"
  # FROM INSIDE THE COPY: `python3 -c` looks in the current folder before PYTHONPATH.
  elif ! check_package "${copy}" "${saved_config}" >&2; then
    echo "failed: the restored package does not import or cannot read the saved config"
  else
    echo "ok the restored package imports and reads the saved config"
  fi
  rm -rf "${copy}"
}

if [ "${MODE}" = rehearse ]; then
  verdict="$(rehearse)"
  # Written whole, then renamed: the deploy polls this file.
  echo "${verdict}" > "${REHEARSED}.new" && mv "${REHEARSED}.new" "${REHEARSED}" || exit 1
  logger -t "${TAG}" "rollback rehearsal: ${verdict}"
  prune_failed_copies
  # An interrupted rehearsal leaves the arming alone. Never strip a real
  # rollback or retry when removing the successful rehearsal's own job.
  disarm rehearse
  exit $?
fi

# Arm first, even if killed between moving the live tree and installing the
# saved tree, or after stopping the service. Full flash can still refuse the
# cron write; the existing job is then the fallback, and startup proceeds.
retry_soon || logger -t "${TAG}" "could not shorten the rollback retry interval before restore"

fail_restore() {
  logger -t "${TAG}" "$*; rollback remains armed"
  retry_soon || logger -t "${TAG}" "could not shorten the rollback retry interval"
  exit 1
}

agent_pids() { pgrep -f 'python3 -m zippie up'; }

agent_answers() {
  status=$(curl -fsS --max-time 2 'http://localhost:8787/api/status') || return 1
  printf '%s' "${status}" | python3 -c 'import json, sys; sys.exit(0 if int(json.load(sys.stdin)["pid"]) > 0 else 1)'
}

finish_restore() {
  disarm real || fail_restore "restored agent answers but cron disarm failed"
  logger -t "${TAG}" "restored agent answers; default route: $(ip route show default | tr '\n' ' ')"
  prune_failed_copies
}

MAX_RESTARTS=3
attempts=0
if [ -f "${VOLATILE_ATTEMPTS}" ]; then
  attempt_file="${VOLATILE_ATTEMPTS}"
fi
if [ -f "${attempt_file}" ]; then
  if ! read -r attempts < "${attempt_file}"; then
    logger -t "${TAG}" "cannot read restart attempt count; using temporary accounting"
    attempts=0
    attempt_file="${VOLATILE_ATTEMPTS}"
  fi
  case "${attempts}" in
    0|1|2|3) ;;
    *)
      logger -t "${TAG}" "invalid restart attempt count; using temporary accounting"
      attempts=0
      attempt_file="${VOLATILE_ATTEMPTS}"
      ;;
  esac
fi

record_attempt() {
  (printf '%s\n' "${attempts}" > "$1.new") && mv -f "$1.new" "$1"
}

restart_cap_reached() {
  if [ ! -f "${attempt_file}.capped" ]; then
    logger -t "${TAG}" "restart budget exhausted (${MAX_RESTARTS}); leaving the agent running and checking for an answer only"
    : > "${attempt_file}.capped"
  fi
  retry_soon || logger -t "${TAG}" "could not schedule the follow-up status check"
}

# An earlier attempt may have started the agent just before the status deadline.
# Keep checking after the cap, but never stop a recovered agent or restart it again.
if [ "${attempts}" -gt 0 ] && agent_answers; then
  finish_restore
  exit 0
fi
if [ "${attempts}" -ge "${MAX_RESTARTS}" ]; then
  restart_cap_reached
  exit 1
fi

make_restore_room
# Stage only a changed config. If there is still no room for a copy, rename
# the saved config directly. Unlike mv, os.replace refuses to copy across mounts.
staged_config=""
if [ -f "${saved_config}" ] && ! cmp -s "${saved_config}" "${CONFIG}"; then
  staged_config="${CONFIG}.restore"
  if ! cp -p "${saved_config}" "${staged_config}"; then
    rm -f "${staged_config}"
    staged_config="${saved_config}"
  fi
fi

if [ -d "${saved_package}" ]; then
  failed="${ROOT}/zippie.failed.$$"
  if [ -d "${ROOT}/zippie" ]; then
    [ ! -e "${failed}" ] || fail_restore "failed-package slot already exists"
    mv "${ROOT}/zippie" "${failed}" || fail_restore "cannot set aside installed package"
    touch "${failed}"
  fi
  # Both paths are under ROOT. Move the complete tree rather than copying it
  # into the live path, which both needs space and exposes a partial install.
  # os.rename refuses a cross-filesystem move instead of silently copying.
  if ! python3 -c 'import os, sys; os.rename(*sys.argv[1:])' "${saved_package}" "${ROOT}/zippie"; then
    if [ -d "${failed}" ] && [ ! -e "${ROOT}/zippie" ]; then
      mv "${failed}" "${ROOT}/zippie" || fail_restore "cannot put installed package back"
    fi
    fail_restore "cannot activate saved package"
  fi
  logger -t "${TAG}" "restored package from ${saved_package}"
fi

if [ -n "${staged_config}" ]; then
  python3 -c 'import os, sys; os.replace(*sys.argv[1:])' "${staged_config}" "${CONFIG}" ||
    fail_restore "cannot activate saved config"
fi

# The source package is consumed on activation. A retry after this point starts
# the already restored tree rather than setting it aside a second time.
# From here to the start, whatever runs is the agent being replaced.
replaced=$(agent_pids)
# `timeout -k` works here: the router's timeout is GNU coreutils (read on the router
# 2026-12-26). busybox knows `-k` only from 1.35. `9>&-` from here on keeps a child
# that outlives a killed run from holding the lock against the next one.
if ! timeout -k 5 45 /etc/init.d/zippie stop 2>/dev/null 9>&- ||
    agent_pids >/dev/null 2>&1; then
  logger -t "${TAG}" "stop did not finish cleanly; removing leftover agent processes before start"
  for pid in $(agent_pids); do
    kill -9 "${pid}" 2>/dev/null || true
  done
fi

sleep 2 9>&-
# The restored agent and watchdog may be older than the upload hold and never clear it.
if tc qdisc show dev pbz0 2>/dev/null | grep -q '^qdisc htb 7a: root'; then
  tc qdisc del dev pbz0 root handle 7a: && logger -t "${TAG}" "took the upload hold away"
fi
timeout -k 5 15 /etc/init.d/zippie start 9>&- || logger -t "${TAG}" "start did not finish cleanly; waiting for the restored agent anyway"
# An old agent that would not die still answers, and its answer is no restore. So it is
# neither waited for nor counted: the next retry stops, kills and starts once more.
for pid in $(agent_pids); do
  case " $(echo ${replaced}) " in
    *" ${pid} "*) fail_restore "the replaced agent (process ${pid}) is still running" ;;
  esac
done
# COUNTED AFTER THE START, so a count means the restored agent has been started. Until
# the stop above, the agent that answers is the one being replaced: a run killed there
# must not let the next one take that answer for a restore and disarm.
attempts=$((attempts + 1))
if ! record_attempt "${attempt_file}"; then
  rm -f "${attempt_file}.new"
  logger -t "${TAG}" "cannot record restart attempt on flash; using temporary accounting"
  attempt_file="${VOLATILE_ATTEMPTS}"
  if ! record_attempt "${attempt_file}"; then
    logger -t "${TAG}" "cannot record restart attempt; waiting for the restored agent anyway"
  fi
fi
sleep 90 9>&-
if agent_answers; then
  finish_restore
  exit 0
fi
if [ "${attempts}" -ge "${MAX_RESTARTS}" ]; then
  restart_cap_reached
  exit 1
fi
fail_restore "restored agent did not answer"
