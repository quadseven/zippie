#!/bin/sh
# Keeps an agent running, and goes back to the previous one when the new one does not
# answer (#806). procd starts this instead of the agent, and only when the config has
# `engine_outlives_agent = true` (zippie.init). Then the engine and the tunnel run on
# while no agent does, so changing agents is no cut, and it is safe to try another one.
#
# "Answers" is the status page naming the process started here. A process that runs is
# not enough, and an answer without the number could come from a leftover agent.
#
# The previous agent is the snapshot the last deploy took (deploy-rollback.sh). It is run
# WHERE IT LIES, not moved: the rollback of a deploy moves it, under its own lock, and
# stays what it is. This keeper writes nothing the rollback reads.
LIVE_ROOT="${ZIPPIE_LIVE_ROOT:-/opt/zippie-agent}"
LIVE_CONFIG="${ZIPPIE_LIVE_CONFIG:-/etc/zippie/zippie.toml}"
SAVED="${ZIPPIE_SAVED:-${LIVE_ROOT}/zippie.deploy-rollback-set}"
RUN_DIR="${ZIPPIE_RUN_DIR:-/run/zippie}"
ENV_FILE="${ZIPPIE_ENV_FILE:-/etc/zippie/env}"
STATUS_URL="${ZIPPIE_STATUS_URL:-http://localhost:8787/api/status}"
MARKER="${ZIPPIE_KEEPER_MARKER:-/etc/zippie/state/previous-agent.used}"
# How long an agent may be away. The engine ends by itself after 180 s alone, so two
# tries fit. The first start gets longer: after a boot the router is slow, and there is
# no bond yet that a change of agents could save.
AWAY_S="${ZIPPIE_AWAY_S:-60}"
FIRST_S="${ZIPPIE_FIRST_S:-150}"
STOP_S="${ZIPPIE_STOP_S:-10}"
AGAIN_S="${ZIPPIE_AGAIN_S:-5}"

TAG=zippie-keeper
child=""
which=live
again=""
marked=""

now() {
  # Not `date`: the clock jumps when the router gets its time.
  read -r _up _ < /proc/uptime
  echo "${_up%%.*}"
}

# A process that ended and was not waited for still has a number, so ask for its state.
runs() {
  [ -n "$1" ] || return 1
  _state=$(sed 's/^.*) //; s/ .*//' "/proc/$1/stat" 2>/dev/null)
  [ -n "${_state}" ] && [ "${_state}" != Z ]
}

# Field 22, when it started. The number alone is given out again.
born() { sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20; }

begin() {
  if [ "${which}" = previous ]; then
    root="${SAVED}" config="${SAVED}/config"
  else
    root="${LIVE_ROOT}" config="${LIVE_CONFIG}"
  fi
  # The command line stays the one that the watchdog and the rollback look for.
  (
    trap - TERM INT USR1
    cd / || exit 1  # `python3 -m` looks in the current folder before PYTHONPATH
    [ -f "${ENV_FILE}" ] && . "${ENV_FILE}"
    export PYTHONPATH="${root}" ZIPPIE_CONFIG="${config}"
    exec python3 -m zippie up --wifi-secrets /etc/zippie/wifi-secrets.json
  ) &
  child=$!
  echo "${child} $(born "${child}")" > "${RUN_DIR}/keeper.agent"
}

answers() {
  curl -fsS --max-time 2 "${STATUS_URL}" 2>/dev/null |
    grep -Eq "\"pid\": ?${child}[^0-9]"
}

end_child() {
  runs "${child}" || return 0
  kill "${child}" 2>/dev/null
  _until=$(($(now) + STOP_S))
  while runs "${child}" && [ "$(now)" -lt "${_until}" ]; do sleep 1; done
  if runs "${child}"; then
    logger -t "${TAG}" "the agent (${child}) does not end, killing it"
    kill -9 "${child}" 2>/dev/null
  fi
}

# Only one that takes a running engine over: another would start its own beside it.
previous_fits() {
  [ -f "${SAVED}/config" ] &&
    grep -q engine_outlives_agent "${SAVED}/zippie/models.py" 2>/dev/null &&
    grep -Eq '^[[:space:]]*engine_outlives_agent[[:space:]]*=[[:space:]]*true' "${SAVED}/config"
}

change() {
  if [ "${which}" = previous ]; then
    which=live
    logger -t "${TAG}" "the previous agent does not answer either; trying the installed one again"
  elif previous_fits; then
    which=previous
    logger -t "${TAG}" "the installed agent did not answer in time; starting the previous one from ${SAVED}"
    # On flash, for whoever asks later why an old version runs. Once an outage.
    [ -n "${marked}" ] || { mkdir -p "${MARKER%/*}" && date -u +%Y-%m-%dT%H:%M:%SZ >> "${MARKER}"; } 2>/dev/null
    marked=1
  else
    logger -t "${TAG}" "the installed agent did not answer in time, and no previous one fits; trying on"
  fi
}

# `stop` in zippie.init takes the tunnel down before it ends the agents. An agent started
# after that would build it up again, so while it stops nothing is started.
stopping() { [ -e "${RUN_DIR}/keeper.stop" ]; }

drop_own() {
  read -r _owner _ 2>/dev/null < "${RUN_DIR}/$1" && [ "${_owner}" = "$2" ] && rm -f "${RUN_DIR}/$1"
}

finish() {
  trap '' TERM INT USR1
  end_child
  # At a restart the next keeper may be there already, and then these are its files.
  drop_own keeper.pid "$$"
  drop_own keeper.agent "${child}"
  exit 0
}
trap finish TERM INT
trap 'again=1' USR1

mkdir -p "${RUN_DIR}"
echo "$$" > "${RUN_DIR}/keeper.pid"
# A keeper that was killed left its agent behind, which would hold the page and the
# engine against every other one.
if read -r _left _born 2>/dev/null < "${RUN_DIR}/keeper.agent" &&
    [ -n "${_born}" ] && [ "$(born "${_left}")" = "${_born}" ]; then
  child="${_left}"
  end_child
fi
limit=$(($(now) + FIRST_S))
while :; do
  while stopping; do sleep 1; done
  begin
  answered=""
  while runs "${child}" && [ -z "${again}" ]; do
    if [ -n "${answered}" ]; then
      wait "${child}"  # until it ends, or a signal comes
      continue
    fi
    if answers; then
      answered=$(now)
      logger -t "${TAG}" "the ${which} agent (${child}) answers"
      continue
    fi
    [ "$(now)" -ge "${limit}" ] && break
    sleep 1
  done
  if [ -n "${again}" ]; then
    # Somebody asked for the installed agent, so it gets the whole time.
    again="" which=live
    limit=$(($(now) + AWAY_S))
    end_child
    continue
  fi
  if [ -n "${answered}" ]; then
    logger -t "${TAG}" "the ${which} agent (${child}) ended"
    # An answer alone proves little: the agent opens its page before it starts the
    # transport. Only one that then lived on was back; for any other the time runs on.
    if [ $(($(now) - answered)) -ge "${AWAY_S}" ]; then
      limit=$(($(now) + AWAY_S))
      marked=""
    fi
  fi
  if [ "$(now)" -ge "${limit}" ]; then
    end_child
    change
    limit=$(($(now) + AWAY_S))
    continue
  fi
  _next=$(($(now) + AGAIN_S))
  while [ "$(now)" -lt "${_next}" ] && [ -z "${again}" ]; do sleep 1; done
done
