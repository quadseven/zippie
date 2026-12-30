# Runbook — first working trip

## Day 0 — home (30–60 min)

1. Pick always-on host on the home LAN (call it `bond-home`).
2. Install:

```bash
git clone https://github.com/quadseven/zippie.git && cd zippie
sudo ./scripts/install-home.sh
sudo zippie-home init --public-endpoint YOUR_DDNS_HOSTNAME
sudo zippie-home up
sudo systemctl enable --now zippie-home
```

3. On UniFi / gateway: forward UDP **51820–51823** → `bond-home` LAN IP.
4. After starting the travel client on an off-home link (such as a phone hotspot,
   not home Wi-Fi), confirm WireGuard handshakes on both the home server and
   travel host (WireGuard silently drops unauthenticated UDP probes, so check
   handshakes directly):

```bash
sudo wg show
```

5. Provision a travel client bundle:

```bash
sudo zippie-home add-client travel-pi | tee travel-pi.client.json
# OpenWrt: deploy via scripts/deploy-openwrt.sh (dropbear has no SFTP)
# Raspberry Pi: copy travel-pi.client.json to the Pi (scp / USB stick)
```

## Day 0 — travel router (OpenWrt / GL-MT3000, primary)

1. Run `scripts/deploy-openwrt.sh` from your workstation to deploy the agent,
   config, and `/etc/init.d/zippie` over SSH (dropbear has no SFTP).
2. Confirm the service is running: `ssh root@<router> '/etc/init.d/zippie status'`
   and `ssh root@<router> 'zippie status'`.
3. Inspect Wi-Fi associations with `iwinfo` and agent logs with `logread -e zippie`.
4. From the router (or a LAN client): `curl https://ifconfig.me` should show
   **home public IP**.

## Day 0 — travel Pi (Raspberry Pi, optional)

1. Flash Pi OS, boot, SSH in, and copy `travel-pi.client.json` via `scp` (or USB stick).
2. Install the agent (`sudo ./scripts/install-travel.sh`), run `sudo zippie import ./travel-pi.client.json`, and edit SSIDs + Wi-Fi secrets.
3. `sudo systemctl enable --now zippie`
4. `zippie status` — expect paths to come up as you join networks (check Wi-Fi with `nmcli dev wifi` and logs with `journalctl -u zippie -f`).
5. From Pi: `curl https://ifconfig.me` should show **home public IP**.

## Day 0 — connect a laptop and verify

1. **GL-MT3000 (primary):** Join the router's LAN Ethernet or Wi-Fi AP (enable
   the LAN AP first if running stock OpenWrt 24.10.8; see
   [laptop-bonding-guide.md](laptop-bonding-guide.md)).
2. **Raspberry Pi (alternative):** Configure Pi `eth0` as a shared LAN
   (see [travel/rpi/README.md](../travel/rpi/README.md)) and
   plug your laptop or a generic AP into `eth0`.
3. From the laptop, run `curl https://ifconfig.me` and confirm it returns your
   **home public IP**, then confirm carrying legs with `zippie status` or
   `/api/status`. (The UniFi UTR previously documented here is retired.)

## Before you rely on this (read first)

On OpenWrt, `scripts/deploy-openwrt.sh` **enables `zippie` at boot**
(`/etc/init.d/zippie enable` and `/etc/rc.d/S*zippie`) so a cold-booted router
brings the bond back unattended. If you need to disable boot startup before
rebooting with a suspect config, create the persistent safe-mode marker
`/etc/zippie/safe-mode` (checked by `travel/gl-mt3000/zippie.init`):

```bash
ssh root@<router> 'touch /etc/zippie/safe-mode'
# Later, remove it and start the service to resume the bond:
ssh root@<router> 'rm -f /etc/zippie/safe-mode && /etc/init.d/zippie start'
```

To start or stop the service manually on OpenWrt:

```bash
ssh root@<router> '/etc/init.d/zippie start'
ssh root@<router> '(/etc/init.d/zippie stop) >/dev/null 2>&1 &'
```

`travel/gl-mt3000/zippie.init` runs bounded `zippie down` teardown internally
inside `stop_service()`, so do not chain `zippie down` in front of it. Stopping
`zippie` over an active bonded SSH session drops SSH as the tunnel tears down,
so backgrounding `/etc/init.d/zippie stop` lets teardown finish cleanly.

Do NOT test from home -- the tunnel endpoint IS home, so a router on home WiFi
hairpins and tier 1 can never handshake. Use a phone hotspot.

Full status, measurements and known-broken list:
[state-of-play.md](state-of-play.md).

## Rebooting the router

**Never `ssh root@<router> reboot`.** Use sysrq:

```bash
ssh root@<router> '/etc/zippie/boot-record.sh asked "by hand, WHY"; sync; sync; (sleep 1; echo b > /proc/sysrq-trigger) >/dev/null 2>&1 &'
```

On 2026-08-16 a graceful `reboot` took the travel router down and it **never came back** -
76 minutes, ended by a physical power cycle. `/proc/uptime` read 137 seconds
immediately after recovery, so it had not completed the reboot at all; it hung
in the shutdown sequence. An earlier graceful reboot the same day came back in
under a minute, so this is intermittent, which is worse: it will pass a test and
strand the router later. For a travel router whose whole job is coming back
unattended, that is the most severe failure available.

sysrq reboots from the kernel without running the shutdown sequence, so there is
nothing to hang in. The two syncs are not optional - they replace the flush a
graceful shutdown would have done. Backgrounding after a short sleep lets the
ssh command return before the box goes, rather than the connection dying
mid-write and looking like a failure.

**The hardware watchdog does not cover this, and that is the part worth knowing.**
It is running (`ubus call system watchdog` -> `{"status":"running","timeout":30}`),
but **procd deliberately releases it during shutdown** so the box can power down
without being reset mid-flight. A hang after that point has no safety net. So
"there is a watchdog" is not a mitigation for a hung reboot - the watchdog
protects a running system, and the shutting-down window is exactly what failed.

What hangs is still unattributed (zippie#175). Reproducing it costs a power
cycle per attempt, so sysrq is the mitigation rather than the fix.

Verified on the travel router 2026-08-19: `kernel.sysrq = 1`, `/proc/sysrq-trigger` present.

## No internet right after a start of the router

Devices behind the router wait until the bond carries, for 45 seconds at most from the moment the uplink is there (`/etc/zippie/boot-wait.sh`). A sign-in page of the network ends the wait too. The router itself and the relay phones do not wait.

```bash
ssh root@<router> 'logread | grep zippie-boot-wait; nft list table inet zippie_boot_wait'
```

The first shows how long the wait was and what ended it. The second fails when nobody waits. To open the way by hand: `nft delete table inet zippie_boot_wait`. The script then ends by itself.

## Why did the router start again?

```bash
ssh root@<router> 'cat /etc/zippie/state/boots.log; head -n 90 /etc/zippie/state/before-boot.1'
```

`boots.log` has a line for each start with the reason, and some minutes later the time of that start. `before-boot.1` has the last log lines of the run before, up to ten minutes old, with the free memory, the temperature and the load at that time. The log itself is in memory and does not outlive a restart.

- `reason=asked`: a `reboot`, or the command above.
- `reason=kernel`: the kernel crashed. Its text stands at the end of `before-boot.1`.
- `reason=watchdog`: the hardware watchdog said so. It is not known whether this router's watchdog ever tells.
- `reason=unknown`: nothing was left. A lost power supply, the reset button and a hang that the watchdog ended all look like this, so look at the plug and the cable first.

## Trip checklist

- [ ] Phone hotspots named exactly as in `zippie.toml`
- [ ] Hotspot passwords in `wifi-secrets.json`
- [ ] Phones plugged into power / battery packs
- [ ] Starlink powered and SSID known
- [ ] Dashboard open on a laptop bookmark
- [ ] Home DDNS still resolving (quick check)

## Debugging

| Symptom | Check |
|---|---|
| No paths up | OpenWrt: `iwinfo`, `/etc/zippie/wifi-secrets.json`; Raspberry Pi: `nmcli dev wifi`, secrets, `rfkill` |
| Paths up, wrong public IP | default route / AllowedIPs; `ip route` |
| Flapping | raise `failover_*` thresholds; sticky primary |
| One path never used | weight 0? state degraded? `zippie status` |
| Home unreachable | port forward, DDNS, home power, `wg show` on home and travel hosts |

### OpenWrt (GL-MT3000)

```bash
logread -e zippie -f
iwinfo
/etc/init.d/zippie status
wg show
ip route
cat /run/zippie/status.json
```

### Raspberry Pi and home server (systemd)

```bash
journalctl -u zippie -f        # travel Pi
journalctl -u zippie-home -f   # home server
nmcli dev wifi                 # travel Pi
sudo wg show
ip route
cat /run/zippie/status.json | jq .
```
