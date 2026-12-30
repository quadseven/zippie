#!/bin/sh
# The router watches a new install by itself for an hour, and goes back when it is worse.
#
# deploy-rollback.sh goes back when nobody says within ten minutes that all is well. That
# leaves two gaps for a router that is somebody's only way to the internet. A fault that
# shows later finds nobody, and whoever installed may have no line to the router, so a
# good install is taken back, which is a second cut for nothing.
#
#   install-watch.sh arm   by the deploy, when the new files are in place and the copy for
#                          the way back still exists, before the restart
#   install-watch.sh       from cron, once a minute
#
# A minute is BAD when no agent runs, when the agent has written nothing for 90 seconds,
# or when the internet answers over the uplink itself and not the way the devices go. When
# nothing answers at all, the uplink is away and the minute says nothing about the install.
# Nothing counts while the process from before the install still runs.
# Three bad minutes in a row, or eight in the hour, go back. Four good ones in a row
# take the ten minute clock away.
#
# In /etc/zippie/state, on flash: a start of the router in that hour must not end it.
R="${ZIPPIE_TEST_ROOT:-}"
LIVE="${R}/opt/zippie-agent"
BASE="${R}/etc/zippie"
STATE="${BASE}/state/install-watch"
STATUS="${R}/run/zippie/status.json"
COPY="${LIVE}/zippie.install-watch"
KEPT="${LIVE}/zippie.deploy-rollback"
ME=/etc/zippie/install-watch.sh
LOG="${BASE}/state/install-watch.log"
MINUTES=60

say() {
  logger -t zippie-install-watch "$*"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "${LOG}"
}

# The agent's number with its start time, because a number is given out again.
agent() {
  _pid=$(pgrep -f '[p]ython3 -m zippie up' | head -n 1)
  [ -n "${_pid}" ] && echo "${_pid}:$(cut -d' ' -f22 "/proc/${_pid}/stat" 2>/dev/null)"
}

sum() {
  (cd "$1" 2>/dev/null && find . -name '*.py' -exec md5sum {} \; | sort -k2 | md5sum | cut -d' ' -f1)
}

# without PATTERN [LINE]: takes lines out of the cron table and may add one. The watchdog
# stands in that table too: one that cannot be read, or reads empty, is left as it is.
# Read back, because other scripts write it as well and the last one wins.
without() {
  for _try in 1 2 3; do
    _table=$(crontab -l 2>/dev/null) && [ -n "${_table}" ] || { sleep 1; continue; }
    { printf '%s\n' "${_table}" | grep -v "$1"; [ -z "${2:-}" ] || echo "$2"; } > "${STATE}.cron"
    crontab - < "${STATE}.cron" && "${R}/etc/init.d/cron" reload
    rm -f "${STATE}.cron"
    [ "$(crontab -l 2>/dev/null | grep "$1")" = "${2:-}" ] && return 0
    sleep 1
  done
  say "the cron table could not be changed ($1)"
  return 1
}

# When the line stays, the next minute finds no state and tries again.
leave() {
  without install-watch
  rm -rf "${STATE}" "${COPY}" "${COPY}.toml" "${COPY}.build"
}

if [ "${1:-}" = arm ]; then
  rm -rf "${COPY}" "${COPY}.build" "${STATE}"
  if ! { [ -d "${KEPT}" ] && cp -a "${KEPT}" "${COPY}" &&
    [ "$(sum "${KEPT}")" = "$(sum "${COPY}")" ] &&
    cp "${BASE}/zippie.toml.deploy-rollback" "${COPY}.toml"; }; then
    rm -rf "${COPY}" "${COPY}.toml"
    echo "failed: no whole copy to go back to"
    exit 1
  fi
  # The status takes the name of the version from this file, and the deploy writes it at
  # its end. A router without one has nothing to put back.
  [ ! -f "${BASE}/build.json" ] || cp "${BASE}/build.json" "${COPY}.build" ||
    { echo "failed: no copy of build.json"; exit 1; }
  mkdir -p "${BASE}/state"
  # the new files, the process that runs now, minutes seen, good and bad in a row, bad in all
  before=$(agent)
  echo "$(sum "${LIVE}/zippie") ${before:-none} 0 0 0 0" > "${STATE}"
  : > "${LOG}"
  without install-watch "* * * * * ${ME}" || { echo "failed: the watch is not in cron"; exit 1; }
  say "armed for ${MINUTES} minutes"
  echo "ok the router watches this install by itself"
  exit 0
fi

# The other scripts that write the cron table start with the minute too.
sleep "${ZIPPIE_WATCH_WAIT:-20}"
read -r new before seen good bad all < "${STATE}" 2>/dev/null || { leave; exit 0; }
if [ "$(sum "${LIVE}/zippie")" != "${new}" ]; then
  say "another version is in place, so the watch ends"
  leave
  exit 0
fi

# THE FILES ARE NEW AND THE PROCESS IS OLD until the restart. Taking that one for a good
# install would take the clock away, and the new files would start unwatched some day.
runs=$(agent)
crontab -l | grep -q restart-once && exit 0
[ -n "${runs}" ] && [ "${runs}" = "${before}" ] && exit 0

# Several tries: the line this is for is slow, and loses packets, when it is not dead.
answers() {
  for _try in 1 2 3; do
    for _host in 1.1.1.1 9.9.9.9; do
      # shellcheck disable=SC2086  # nothing, or an option and its value
      ping -c 1 -W 3 ${1:+-I $1} "${_host}" > /dev/null 2>&1 && return 0
    done
  done
  return 1
}

judge() {
  [ -n "${runs}" ] || { echo "bad no agent runs"; return; }
  _wrote=$(date -r "${STATUS}" +%s 2>/dev/null || echo 0)
  [ $(($(date +%s) - _wrote)) -lt 90 ] || { echo "bad the agent has written nothing for 90 seconds"; return; }
  # A route on the bond is no proof that the bond carries.
  _bond=$(ip route show default | grep -c ' dev pb')
  [ "${_bond}" -gt 0 ] && answers && { echo "good"; return; }
  for _uplink in $(ip route show default | grep -v ' dev pb' | sed -n 's/.* dev \([^ ]*\).*/\1/p'); do
    answers "${_uplink}" || continue
    [ "${_bond}" -gt 0 ] && echo "bad the uplink answers, but nothing comes back over the bond"
    [ "${_bond}" -gt 0 ] || echo "bad the uplink answers, but the bond has no route"
    return
  done
  echo "none"
}

verdict=$(judge)
seen=$((seen + 1))
case "${verdict}" in
  good) good=$((good + 1)) bad=0 ;;
  bad*) good=0 bad=$((bad + 1)) all=$((all + 1)); say "minute ${seen}: ${verdict#bad }" ;;
  *) good=0; say "minute ${seen}: nothing answers, the uplink is away" ;;
esac
echo "${new} ${before} ${seen} ${good} ${bad} ${all}" > "${STATE}.new" && mv "${STATE}.new" "${STATE}"

if [ "${bad}" -ge 3 ] || [ "${all}" -ge 8 ]; then
  say "GOING BACK after ${seen} minutes: ${bad} bad in a row, ${all} in all"
  if [ ! -d "${KEPT}" ]; then
    mv "${COPY}" "${KEPT}"
    mv "${COPY}.toml" "${BASE}/zippie.toml.deploy-rollback"
  fi
  # Before the restart, because the agent reads it when it starts.
  if [ -f "${COPY}.build" ]; then
    cp "${COPY}.build" "${BASE}/build.json.new" && mv "${BASE}/build.json.new" "${BASE}/build.json"
  fi
  leave
  ZIPPIE_ROLLBACK_REASON=install-watch exec "${BASE}/deploy-rollback.sh"
fi
if [ "${good}" -ge 4 ] && crontab -l | grep -q deploy-rollback; then
  without deploy-rollback && say "four good minutes, so the ten minute clock is taken away"
fi
if [ "${seen}" -ge "${MINUTES}" ]; then
  say "the install stays: ${all} bad minutes in ${seen}"
  leave
fi
