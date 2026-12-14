#!/usr/bin/env bash
# Install Zippie home exit server on Debian/Ubuntu (home LAN host).
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "run as root: sudo $0" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y wireguard wireguard-tools iptables iproute2 python3 curl ca-certificates

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
install -d /usr/local/bin
install -m 0755 "${REPO_ROOT}/home/bond-server/zippie_home.py" /usr/local/bin/zippie-home

# Install the stdlib-only zippie.home_transport package for bare-host packet mode.
# Kept in sync with PKG_MODULES in travel/bond-agent/tests/test_manifest_copy_in_sync.py.
install -d /opt/zippie-home/zippie
for mod in \
  __init__.py \
  auth.py \
  classify.py \
  datapath.py \
  egress.py \
  home_transport.py \
  retransmit.py \
  transport.py; do
  install -m 0644 "${REPO_ROOT}/travel/bond-agent/zippie/${mod}" "/opt/zippie-home/zippie/${mod}"
done

install -d /etc/systemd/system
install -m 0644 "${REPO_ROOT}/home/bond-server/systemd/zippie-home.service" /etc/systemd/system/zippie-home.service
install -m 0644 "${REPO_ROOT}/home/bond-server/systemd/zippie-home-transport.service" /etc/systemd/system/zippie-home-transport.service  # leak-guard-allow: repo path
systemctl daemon-reload

echo
echo "Installed zippie-home and zippie.home_transport."
echo "Initialize with your public DNS/IP (add --transport-port 51831 for packet mode):"
echo "  sudo zippie-home init --public-endpoint YOUR.DDNS.OR.IP --transport-port 51831"
echo "  sudo zippie-home up"
echo "  sudo systemctl enable --now zippie-home zippie-home-transport"
echo "  sudo zippie-home add-client travel-router --profile gl-mt3000"
