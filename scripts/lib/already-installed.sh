# shellcheck shell=bash
# Does the router already hold everything this deploy would install? (#170)
# Sourced by scripts/deploy-openwrt.sh, whose variables it reads.
#
# An install restarts the bond, which can be the only internet of the people
# behind it, so repeating one must cost nothing. The stamp alone cannot answer:
# it says what an earlier deploy left, and somebody may have changed the router
# since. The live router is compared, and anything that differs or cannot be read
# means install. That is the safe direction, because an install repairs the
# router and arms its own rollback.

# "source in travel/gl-mt3000, path on the router, x when it must be executable".
# A new install path in the deploy belongs in this list too.
installed_files() {
  local f
  for f in "${HELPER_SCRIPTS[@]}"; do echo "${f} /etc/zippie/${f} x"; done
  cat <<LIST
deploy-rollback.sh /etc/zippie/deploy-rollback.sh x
restart-once.sh /etc/zippie/restart-once.sh x
ntp-stamp.sh /etc/hotplug.d/ntp/20-zippie-ntp-stamp x
zippie.init /etc/init.d/zippie x
zippie.wrapper /usr/bin/zippie x
zippie.keep /lib/upgrade/keep.d/zippie -
client-names.sh /usr/bin/zippie-client-names x
guest-deny.sh /usr/bin/zippie-guest-deny x
guest-deny.hotplug /etc/hotplug.d/net/90-zippie-guest-deny -
zippie_bond.qos /usr/lib/sqm/${BOND_QOS} -
LIST
}

# The settings a deploy makes that are not files. Prints the first one that is
# not as a deploy leaves it, and "as deployed" when all are, so that a connection
# that drops is not read as a good answer.
router_state() {
  local wanted="" pkg
  for pkg in ${REQUIRED_PKGS}; do wanted="${wanted} ${pkg}"; done
  ssh_run "
    no() { echo \"\$1\"; exit 0; }
    ls /etc/rc.d/ 2>/dev/null | grep -q '^S[0-9]*zippie\$' || no 'the agent does not start at boot'
    crontab -l 2>/dev/null | grep -qE 'deploy-rollback|restart-once' && no 'a rollback or a restart is still scheduled'
    pinned=no
    [ -x /opt/python/bin/python3 ] && [ \"\$(readlink /usr/bin/python3)\" = /opt/python/bin/python3 ] && pinned=yes
    have=\$(opkg list-installed 2>/dev/null)
    for p in ${wanted}; do
      case \"\$pinned \$p\" in 'yes python3-'*) continue ;; esac
      echo \"\$have\" | grep -q \"^\$p \" || no \"a package is missing: \$p\"
    done
    for r in mt798111 mt798112; do
      uci -q get wireless.\$r >/dev/null || continue
      [ \"\$(uci -q get wireless.\$r.random_bssid)\" = 0 ] || no 'a radio changes its BSSID at every boot'
    done
    uci -q get sqm.pbz0 >/dev/null || no 'the bond has no shaper section'
    # Any other name was chosen by hand, and ship_bond_qos leaves it alone.
    case \"\$(uci -q get sqm.pbz0.script)\" in ''|piece_of_cake.qos) no 'the shaper names the old script' ;; esac
    ls /www/*TESTKEY*.apk /www/*throwaway*.apk 2>/dev/null | grep -q . && no 'a test build is in the web root'
    echo 'as deployed'"
}

# Prints how our part of the router's cron table differs from cron_lines, or
# nothing. Each line must be there whole and exactly once, with no other line that
# names one of our scripts. A table that cannot be read differs.
cron_differs() {
  local have line
  have="$(ssh_run "crontab -l 2>/dev/null | grep -E '${CRON_OURS}'" || true)"
  while IFS= read -r line; do
    [[ "$(grep -cFx -e "${line}" <<< "${have}")" == 1 ]] \
      || { echo "not in the cron table exactly once: ${line}"; return; }
  done < <(cron_lines)
  [[ "$(grep -c '' <<< "${have}")" -eq "$(cron_lines | grep -c '')" ]] \
    || echo "the cron table has another line that names one of our scripts"
}

# What the running agent and the stamp say, judged here. Prints the first
# difference, or nothing. The page counts the sums from the files on the disk, so a
# process older than its files is not seen here. The stamp covers that: a deploy
# writes it only after it saw the process change.
running_agent_differs() {
  local status stamp
  status="$(ssh_run "wget -q -O - ${STATUS_URL} 2>/dev/null" || true)"
  stamp="$(ssh_run "cat ${STAMP} 2>/dev/null" || true)"
  python3 - "${status}" "${stamp}" "${COMMIT}" "${LOCAL_FP}" "${CONFIG_SHA}" "${ENGINE_SHA}" "${REMOTE_CONFIG}" <<'PY'
import json
import sys

commit, fingerprint, config, engine, config_path = sys.argv[3:]
try:
    page = json.loads(sys.argv[1])
    build = page["build"]
    running = (build["fingerprint"], build["config_matches_deploy"], build["matches_deploy"])
    # The agent of a snapshot can have the same bytes, and runs on its own config.
    installed = page["config_path"] == config_path
    same_engine = not engine or build["engine_sha256"] == engine
except (KeyError, TypeError, ValueError):
    sys.exit(print("the running agent does not say what it runs"))
try:
    stamp = json.loads(sys.argv[2])
    stamped = (stamp["commit"], stamp["fingerprint"], stamp["config_sha256"])
except (KeyError, TypeError, ValueError):
    sys.exit(print("no finished deploy is recorded on the router"))
if stamped != (commit, fingerprint, config) or (stamp.get("engine_sha256") or "") != engine:
    print("the last finished deploy was of something else")
elif running != (fingerprint, True, True) or not same_engine or not installed:
    print("the running agent is not the one that was deployed")
PY
}

# Prints why an install is needed, or nothing when there is nothing to install.
why_install() {
  local sums src path mode want answer
  [[ "${COMMIT}" != *-dirty && "${COMMIT}" != unknown ]] || { echo "this tree is not a commit"; return; }
  [[ -z "${EXTRA//[[:space:]]/}" ]] || { echo "the router has modules to prune"; return; }
  [[ "${KEYS_MODE}" == recorded ]] || { echo "the login key set is to be written"; return; }
  [[ "${RESOLVER_AS_WANTED}" -eq 1 ]] || { echo "the resolver client's options are to be set"; return; }
  [[ "${ROLLBACKS_FIRED}" == "${ROLLBACKS_AT_LAST_DEPLOY}" ]] \
    || { echo "a rollback has fired since the last deploy"; return; }
  [[ "${CONFIG_WAS}" == "${CONFIG_SHA}" ]] || { echo "the config differs"; return; }

  answer="$(running_agent_differs)" || answer="the running agent could not be judged"
  [[ -z "${answer}" ]] || { echo "${answer}"; return; }

  # One read for all of them: "path sum x" per file, "-" when not executable.
  sums="$(ssh_run "for f in $(installed_files | cut -d' ' -f2 | tr '\n' ' '); do
    [ -f \$f ] || continue
    x=-; [ -x \$f ] && x=x
    echo \"\$f \$(md5sum \$f | cut -d' ' -f1) \$x\"
  done" || true)"
  while read -r src path mode; do
    want="$(md5_of "${REPO_ROOT}/travel/gl-mt3000/${src}")"
    # The whole path: three of them end in the same word.
    grep -qFx -e "${path} ${want} x" <<< "${sums}" \
      || { [[ "${mode}" == - ]] && grep -qFx -e "${path} ${want} -" <<< "${sums}"; } \
      || { echo "${path} is not the file of this commit"; return; }
  done < <(installed_files)

  answer="$(cron_differs)" || answer="the cron table could not be compared"
  [[ -z "${answer}" ]] || { echo "${answer}"; return; }

  answer="$(router_state || true)"
  [[ "${answer}" == "as deployed" ]] || echo "${answer:-its settings could not be read}"
}
