# shellcheck shell=bash
# The bond's shaper script and the uci section that names it (#763). Sourced by
# scripts/deploy-openwrt.sh, which provides ssh_run, die and md5_of.
#
# THE SHAPER IS OFF UNTIL SOMEBODY SWITCHES IT ON. Measured on a router on
# 2026-12-26 it cost up to half of a download's speed. A section that still names
# the package's script is as an earlier deploy made it, with the switch at 1 that
# nobody chose, so its first move to our script also switches it off. After that
# the section belongs to the operator: neither the switch nor the rate is written.

BOND_QOS=zippie_bond.qos

ship_bond_qos() {
  local src="$1" sqm_dir="${2:-/usr/lib/sqm}" want got script
  ssh_run "[ -d ${sqm_dir} ]" || die "${sqm_dir} is missing: sqm-scripts is not installed"
  ssh_run "cat > ${sqm_dir}/${BOND_QOS}.new" < "${src}" || die "could not write ${sqm_dir}/${BOND_QOS}"
  want="$(md5_of "${src}")"
  got="$(ssh_run "md5sum ${sqm_dir}/${BOND_QOS}.new 2>/dev/null | cut -d' ' -f1")"
  [[ "${want}" == "${got}" ]] || die "${sqm_dir}/${BOND_QOS} differs after copy (want ${want}, got ${got})"
  ssh_run "mv ${sqm_dir}/${BOND_QOS}.new ${sqm_dir}/${BOND_QOS}" || die "could not install ${BOND_QOS}"
  echo "  ${BOND_QOS}: ${got}"

  ssh_run "uci -q get sqm.pbz0 >/dev/null" || return 0
  script="$(ssh_run "uci -q get sqm.pbz0.script" || true)"
  case "${script}" in
    "${BOND_QOS}") : ;;
    piece_of_cake.qos | "")
      ssh_run "uci set sqm.pbz0.script=${BOND_QOS} && uci set sqm.pbz0.enabled=0 && uci commit sqm" \
        || die "could not set sqm.pbz0.script"
      echo "  sqm.pbz0.script: ${script:-unset} -> ${BOND_QOS}, and switched off" ;;
    *) echo "  sqm.pbz0.script is ${script}, chosen by hand - not touched" ;;
  esac
}

# Read back the QDISC, not the config: only the qdisc proves the shaper is there.
start_and_check_bond_shaper() {
  local qdisc
  qdisc="$(ssh_run "tc qdisc show dev pbz0 2>/dev/null" || true)"
  if [[ "$(ssh_run "uci -q get sqm.pbz0.enabled" || true)" != 1 ]]; then
    # Switched off just now, or by hand without the restart that takes it away.
    if grep -q '^qdisc cake .*root' <<< "${qdisc}"; then
      ssh_run "/etc/init.d/sqm restart >/dev/null 2>&1" || true
    fi
    echo "  sqm.pbz0 is switched off - left off. To switch it on:
     uci set sqm.pbz0.enabled=1; uci commit sqm; /etc/init.d/sqm restart"
    return 0
  fi
  if ! grep -q '^qdisc cake .*root' <<< "${qdisc}"; then
    ssh_run "/etc/init.d/sqm restart >/dev/null 2>&1" || true
    qdisc="$(ssh_run "tc qdisc show dev pbz0 2>/dev/null" || true)"
  fi
  if grep -q '^qdisc cake .*root' <<< "${qdisc}"; then
    echo "  pbz0 qdisc: cake"
  else
    echo "
   WARNING: pbz0 has no cake qdisc (got '${qdisc:-nothing}'). SQM is configured
   and is not running, which looks identical to working until a download makes
   everything else crawl. The agent tries again by itself. The reason:
     /etc/init.d/sqm restart; logread | grep SQM"
  fi
}
