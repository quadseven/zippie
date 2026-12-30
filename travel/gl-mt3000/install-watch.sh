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
# or when the bond has no route although the internet answers without it. When nothing
# answers at all, the uplink is away and the minute says nothing about the install.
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

sum() {
  (cd "$1" 2>/dev/null && find . -name '*.py' -exec md5sum {} \; | sort -k2 | md5sum | cut -d' ' -f1)
}

# One write, so a lost line or a pulled plug leaves the old table or the new one.
table() {
  crontab - && "${R}/etc/init.d/cron" reload
}

leave() {
  crontab -l 2>/dev/null | grep -v install-watch | table
  rm -rf "${STATE}" "${COPY}" "${COPY}.toml"
}

if [ "${1:-}" = arm ]; then
  rm -rf "${COPY}" "${STATE}"
  if ! { [ -d "${KEPT}" ] && cp -a "${KEPT}" "${COPY}" &&
    [ "$(sum "${KEPT}")" = "$(sum "${COPY}")" ] &&
    cp "${BASE}/zippie.toml.deploy-rollback" "${COPY}.toml"; }; then
    rm -rf "${COPY}" "${COPY}.toml"
    echo "failed: no whole copy to go back to"
    exit 1
  fi
  mkdir -p "${BASE}/state"
  # minutes seen, good in a row, bad in a row, bad in all
  echo "$(sum "${LIVE}/zippie") 0 0 0 0" > "${STATE}"
  : > "${LOG}"
  { crontab -l 2>/dev/null | grep -v install-watch; echo "* * * * * ${ME}"; } | table
  crontab -l | grep -qF "* * * * * ${ME}" || { echo "failed: the watch is not in cron"; exit 1; }
  say "armed for ${MINUTES} minutes"
  echo "ok the router watches this install by itself"
  exit 0
fi

read -r new seen good bad all < "${STATE}" 2>/dev/null || { leave; exit 0; }
# The restart has not happened yet.
crontab -l | grep -q restart-once && exit 0
if [ "$(sum "${LIVE}/zippie")" != "${new}" ]; then
  say "another version is in place, so the watch ends"
  leave
  exit 0
fi

judge() {
  pgrep -f '[p]ython3 -m zippie' > /dev/null || { echo "bad no agent runs"; return; }
  _wrote=$(date -r "${STATUS}" +%s 2>/dev/null || echo 0)
  [ $(($(date +%s) - _wrote)) -lt 90 ] || { echo "bad the agent has written nothing for 90 seconds"; return; }
  ip route show default | grep -q ' dev pb' && { echo "good"; return; }
  for _host in 1.1.1.1 9.9.9.9 8.8.8.8; do
    ping -c 1 -W 3 "${_host}" > /dev/null 2>&1 && { echo "bad the internet answers, but the bond has no route"; return; }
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
echo "${new} ${seen} ${good} ${bad} ${all}" > "${STATE}.new" && mv "${STATE}.new" "${STATE}"

if [ "${bad}" -ge 3 ] || [ "${all}" -ge 8 ]; then
  say "GOING BACK after ${seen} minutes: ${bad} bad in a row, ${all} in all"
  if [ ! -d "${KEPT}" ]; then
    mv "${COPY}" "${KEPT}"
    mv "${COPY}.toml" "${BASE}/zippie.toml.deploy-rollback"
  fi
  leave
  ZIPPIE_ROLLBACK_REASON=install-watch exec "${BASE}/deploy-rollback.sh"
fi
if [ "${good}" -eq 4 ] && crontab -l | grep -q deploy-rollback; then
  crontab -l | grep -v deploy-rollback | table
  say "four good minutes, so the ten minute clock is taken away"
fi
if [ "${seen}" -ge "${MINUTES}" ]; then
  say "the install stays: ${all} bad minutes in ${seen}"
  leave
fi
