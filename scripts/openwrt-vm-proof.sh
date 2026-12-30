#!/usr/bin/env bash
# Prove the clean-rebuild path without the router: run first-boot and the deploy
# against an UNMODIFIED stock OpenWrt aarch64 rootfs in a container, and report
# each step. This is the same release and CPU architecture as the router; the
# packages come from the aarch64_generic feed instead of aarch64_cortex-a53 and
# the kernel is the container host's, so it proves the scripts and the userland,
# and cannot prove radios, ports, wireguard or the bond itself.
#
#   scripts/openwrt-vm-proof.sh            run it, print the step table, tear down
#   scripts/openwrt-vm-proof.sh --keep     leave the container running afterwards
#
# NEEDS: docker (Docker Desktop or colima) on an aarch64 or emulating host, and
# internet for the image and the packages.
#
# WHAT IS CHANGED FROM STOCK, AND WHY. Only what a container forces:
#   - netifd and the daemons that reconfigure eth0 are not started, because
#     docker owns eth0 here and netifd would take it down and cut ssh and the
#     package downloads off. (A router needs them; the container is not one.)
#   - eth0 is re-addressed after boot, because procd's early init flushes it.
# The root account stays on its stock EMPTY password, and the ssh key goes in
# through scripts/openwrt-first-boot.sh, so first access is exercised too.
#
# Everything is generated: a throwaway ssh key, a throwaway WireGuard key set and
# a made-up server identity. No real credential is used or needed.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME=zippie-openwrt-proof
PORT="${PROOF_SSH_PORT:-2222}"
KEEP=0
[[ "${1:-}" == "--keep" ]] && KEEP=1

WORK="$(mktemp -d)"
RESULTS=()
FAILED=0
cleanup() {
  [[ "${KEEP}" -eq 1 ]] || docker rm -f "${NAME}" >/dev/null 2>&1
  rm -rf "${WORK}"
}
trap cleanup EXIT

step() { # step "name" command...
  local name="$1"; shift
  printf '\n######## %s\n' "${name}"
  if "$@"; then RESULTS+=("PASS  ${name}")
  else RESULTS+=("FAIL  ${name}"); FAILED=1; return 1; fi
}

docker info >/dev/null 2>&1 || { echo "docker is not running" >&2; exit 2; }
docker rm -f "${NAME}" >/dev/null 2>&1

build_vm() {
  local rootfs
  rootfs="$(bash "${REPO_ROOT}/scripts/openwrt-image.sh" vm "${WORK}/img")" || return 1
  docker import --platform linux/arm64 "${rootfs}" zippie-openwrt-stock:proof >/dev/null || return 1
  cat > "${WORK}/Dockerfile" <<'DOCKERFILE'
FROM zippie-openwrt-stock:proof
RUN mkdir -p /var/lock /var/run
RUN rm -f /etc/rc.d/S20network /etc/rc.d/S19dnsmasq /etc/rc.d/S35odhcpd /etc/rc.d/S19firewall /etc/rc.d/S50uhttpd /etc/rc.d/S98sysntpd
CMD ["/sbin/init"]
DOCKERFILE
  docker build -q --platform linux/arm64 -t zippie-openwrt-proof:run "${WORK}" >/dev/null || return 1
}

boot_vm() {
  docker run -d --name "${NAME}" --privileged --platform linux/arm64 \
    -p "127.0.0.1:${PORT}:22" zippie-openwrt-proof:run >/dev/null || return 1
  # procd flushes eth0 early in init; wait for it, then give it back.
  local ip gw
  ip="$(docker inspect "${NAME}" --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}/{{.IPPrefixLen}}{{end}}')"
  gw="$(docker inspect "${NAME}" --format '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}')"
  sleep 8
  docker exec "${NAME}" sh -c "ip link set eth0 up; ip addr add ${ip} dev eth0; ip route add default via ${gw}; echo 'nameserver 1.1.1.1' > /etc/resolv.conf" || return 1
  for _ in $(seq 1 20); do nc -z 127.0.0.1 "${PORT}" 2>/dev/null && break; sleep 1; done
  nc -z 127.0.0.1 "${PORT}" || { echo "ssh port never opened"; return 1; }
  docker exec "${NAME}" sh -c '. /etc/openwrt_release; echo "booted OpenWrt ${DISTRIB_RELEASE} ${DISTRIB_ARCH}"'
}

make_inputs() {
  ssh-keygen -q -t ed25519 -N '' -f "${WORK}/key" -C zippie-proof || return 1
  cat > "${WORK}/ssh_config" <<EOF
Host *
  IdentityFile ${WORK}/key
  IdentitiesOnly yes
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  LogLevel ERROR
EOF
  export ZIPPIE_SSH_OPTS="-F ${WORK}/ssh_config -p ${PORT}"
  # A made-up server identity: a valid-shaped key and a name nothing resolves.
  printf 'endpoint = "bond.vm-proof.net"\nserver_public_key = "%s"\n' \
    "$(head -c 32 /dev/urandom | base64)" > "${WORK}/identity.toml"
}

make_secrets() {
  # Throwaway WireGuard keys for the three legs the repo config names.
  python3 - "${WORK}" <<'PY' || return 1
import json, subprocess, sys
work = sys.argv[1]
def gen():
    priv = subprocess.run(["docker", "exec", "-i", "zippie-openwrt-proof", "wg", "genkey"],
                          capture_output=True, text=True, check=True).stdout.strip()
    pub = subprocess.run(["docker", "exec", "-i", "zippie-openwrt-proof", "sh", "-c", f"echo {priv} | wg pubkey"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return priv, pub
paths = []
for n, name in enumerate(["ethernet", "hotspot", "hotspot-2ghz"], start=2):
    priv, pub = gen()
    paths.append({"name": name, "private_key": priv, "public_key": pub,
                  "address_cidr": f"10.99.0.{n}/32", "port": 51820 + n,
                  "match": {"type": "any"}})
bundle = {"home": {"endpoint": "bond.vm-proof.net", "ports": [51820],
                   "server_public_key": open(f"{work}/identity.toml").read().split('"')[3]},
          "client": {"paths": paths}}
json.dump(bundle, open(f"{work}/client.json", "w"))
json.dump({"proof-ssid": "proof-passphrase"}, open(f"{work}/wifi.json", "w"))
PY
}

first_boot_base() {
  NEXTDNS_PROFILE=abc123 bash "${REPO_ROOT}/scripts/openwrt-first-boot.sh" base 127.0.0.1 \
    --authorized-key "${WORK}/key.pub"
}

first_boot_base_again() {
  # Idempotence: a second run must change nothing and still pass.
  NEXTDNS_PROFILE=abc123 bash "${REPO_ROOT}/scripts/openwrt-first-boot.sh" base 127.0.0.1 \
    --authorized-key "${WORK}/key.pub" | tee "${WORK}/base2.log"
  ! grep -q ': installing' "${WORK}/base2.log"
}

deploy() {
  # THE REAL PRE-TEST RUNS: cron fires the rollback on the router, which is the
  # slow part (about three minutes). Nothing is skipped except the agent restart
  # half of it, and only because a first install has no agent to restore.
  # PROOF_FAST=1 skips the pre-test while iterating on the later steps. A recorded
  # proof run never sets it.
  bash "${REPO_ROOT}/scripts/deploy-openwrt.sh" 127.0.0.1 --identity "${WORK}/identity.toml" \
    --ssh-keys "${WORK}/key.pub" --allow-dirty ${PROOF_FAST:+--no-pretest-rollback} | tee "${WORK}/deploy.log"
  [[ "${PIPESTATUS[0]}" -eq 0 ]] && grep -q "deployed and verified" "${WORK}/deploy.log"
}

deploy_again() {
  bash "${REPO_ROOT}/scripts/deploy-openwrt.sh" 127.0.0.1 --identity "${WORK}/identity.toml" \
    --allow-dirty --no-pretest-rollback | tee "${WORK}/deploy2.log"
  [[ "${PIPESTATUS[0]}" -eq 0 ]] && grep -q "deployed and verified" "${WORK}/deploy2.log"
}

first_boot_secrets() {
  DD_API_KEY=proof-not-a-key ZIPPIE_TAGS=device:proof bash "${REPO_ROOT}/scripts/openwrt-first-boot.sh" \
    secrets 127.0.0.1 --client-bundle "${WORK}/client.json" --wifi-secrets "${WORK}/wifi.json"
}

agent_after_keys() {
  docker exec "${NAME}" sh -c '/etc/zippie/restart-once.sh >/dev/null 2>&1; sleep 12; logread | grep zippie | tail -6; wget -q -O - http://127.0.0.1:8787/api/status | head -c 120; echo'
  ! docker exec "${NAME}" sh -c 'logread | tail -40' | grep -q "needs a client key"
}

reboot_survival() {
  # What a reboot restores is the rc.d links and the cron table, not a process.
  docker exec "${NAME}" sh -c 'ls /etc/rc.d | grep -E "zippie|tailscale|cron"; crontab -l | grep -c zippie'
  docker exec "${NAME}" sh -c 'ls /etc/rc.d | grep -q S99zippie && ls /etc/rc.d | grep -q S50cron'
}

step "boot the stock image (openwrt-image.sh vm, sha256-pinned)" build_vm && \
step "boot container" boot_vm && \
step "generate throwaway inputs" make_inputs && \
step "first-boot base: empty-password first access, key, packages, resolver, tailscaled" first_boot_base && \
step "first-boot base again is a no-op" first_boot_base_again && \
step "deploy-openwrt.sh on the clean router (full rollback pre-test)" deploy && \
step "deploy again over itself" deploy_again && \
step "generate throwaway client bundle" make_secrets && \
step "first-boot secrets: client bundle, Wi-Fi PSKs, telemetry env" first_boot_secrets && \
step "agent restarts onto the imported keys" agent_after_keys && \
step "boot persistence: S99zippie and cron enabled" reboot_survival

printf '\n==================== step table ====================\n'
printf '%s\n' "${RESULTS[@]}"
exit "${FAILED}"
