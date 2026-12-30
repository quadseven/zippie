# Rebuilding the travel router from clean OpenWrt

This is the path from a router with unknown firmware to a router running the
bond agent, using only an official OpenWrt image and this repository. It exists
so that wiping the router is safe: nothing on the old firmware is needed, and
every step that is not hands-on is a script that checks its own work.

Background and tracking: infra#8894. <!-- leak-guard-allow: deliberate bare ticket reference -->

Everything here is proven in two halves. The scripts and the userland are
proven against an unmodified stock OpenWrt container
(`scripts/openwrt-vm-proof.sh`, results below). What a container cannot show
(radios, the ports, the WireGuard kernel module, the flash itself) is listed
under [What only the real router can prove](#what-only-the-real-router-can-prove)
with the exact check for each.

## The image

| | |
|---|---|
| Release | OpenWrt 24.10.8 (the newest release of the last series that uses `opkg`; 25.12 moved to `apk` and the deploy script installs with `opkg`) |
| Target | `mediatek/filogic`, device profile `glinet_gl-mt3000` |
| File | `openwrt-24.10.8-mediatek-filogic-glinet_gl-mt3000-squashfs-sysupgrade.bin` |
| URL | `https://downloads.openwrt.org/releases/24.10.8/targets/mediatek/filogic/openwrt-24.10.8-mediatek-filogic-glinet_gl-mt3000-squashfs-sysupgrade.bin` |
| sha256 | `243aca6136dad4d56915d47fbf8eff344588389639cc7421fccde90ddb7286cb` |

Do not download it by hand. This fetches it, and refuses it unless it matches
both the hash pinned in the script and the hash OpenWrt publishes for the release:

```sh
bash scripts/openwrt-image.sh router ~/openwrt-image
```

The last line it prints is the path to flash. Python is 3.11 on this release, which
is newer than the 3.9 the vendor firmware had; the agent supports both.

## What the deploy needs, and where each piece comes from

No value is stored in this repository. Each is a file or an environment variable
on the machine that runs the scripts, and each travels to the router on ssh's
standard input, never as a command-line argument.

| Needed | Used by | Comes from |
|---|---|---|
| SSH public key(s) allowed to log in as root | `openwrt-first-boot.sh base --authorized-key` | The operator's deploy identity and the CI deploy identity: the public halves of the keys the agents and the deploy workflow use. Public keys, not secrets. |
| The router's complete login key set (`authorized_keys` file, with a comment on every key) | `deploy-openwrt.sh --ssh-keys` (or `ZIPPIE_AUTHORIZED_KEYS_FILE`) | The operator's secret store, never this repository: the comments name the estate's machines. The deploy installs exactly this set, reads it back by comment and refuses to finish on a mismatch. With no file given it keeps the set the router records, or, when none is recorded, adopts the router's own set with a warning; it refuses, before changing anything, when that set is missing, empty, has an invalid line or has drifted from the record; `drift-check.sh` reports a missing or extra key by comment. A flash keeps it (`zippie.keep`). |
| `TS_AUTHKEY` and `TS_HOSTNAME` | `openwrt-first-boot.sh base` | Optional. If `TS_AUTHKEY` is unset, `tailscaled` is enabled and started without joining a tailnet (continue using `${STOCK_ADDR}` in later steps). When set, provide a single-use, pre-authorised tailnet key and the `TS_HOSTNAME` the tailnet's access rules expect (remove any stale device of the same name first so the tailnet does not append a suffix). |
| `--identity FILE` or `--client-bundle FILE` (`endpoint`, `server_public_key`, optional `lan_endpoints`, `ports`, `home_port`) | `deploy-openwrt.sh` | The home server's operator (or `client.json` directly via `--client-bundle` when `lan_endpoints` and custom ports are not needed). The repository ships these scrubbed on purpose (see the comment above the renderer in the script). On a router that already has them the deploy preserves them; a freshly flashed router has none, so they come from this file. |
| Client bundle (`client.json`) | `openwrt-first-boot.sh secrets --client-bundle` | `zippie-home add-client` on the home server. It carries one WireGuard private key per leg, so it is a secret. |
| Wi-Fi passphrases (JSON map of SSID to passphrase) | `openwrt-first-boot.sh secrets --wifi-secrets` | The operator's password manager. |
| `NEXTDNS_PROFILE` | `openwrt-first-boot.sh base` | The resolver account's profile id. Required: `base` and the deploy refuse without one (the deploy keeps the router's own value when it already has one). The deploy also sets `report_client_info=1` and verifies dnsmasq's only upstream is the resolver client with `add-mac`. |
| `DD_API_KEY`, `DD_SITE`, `ZIPPIE_TAGS` | `openwrt-first-boot.sh secrets` | The operator's secret store for the telemetry key; the site and tags are plain settings. Optional: unset leaves telemetry off. |
| CI deploy key and target | `.github/workflows/deploy.travel-router.yml` | Repository secrets `ROUTER_DEPLOY_SSH_KEY_B64` and `ROUTER_DEPLOY_TARGET`. If the rebuilt router's tailnet address differs from the old one, update the target secret. Not needed for the rebuild itself, only for deploys on merge afterwards. |

Muster enrollment (docs/adr/0023-muster-delivered-router-secrets.md) is a
separate act with a person at the console and is not part of the rebuild.

## Steps

### 1. Flash (hands)

The router's own firmware is not used, so flash through the bootloader's
recovery page rather than the vendor web interface.

1. Cable a computer to the router's LAN port. Give the computer a static address
   in the same /24 as the recovery page, which lives at the stock address
   defined below (use the next address up, with a /24 mask).
2. Unplug the router's power. Hold the reset button, plug power in, and keep
   holding until the LED pattern changes (about ten seconds). Release.
3. Browse to the stock address. The recovery page appears. Choose the image
   file from the section above and upload it. Do not interrupt the flash.
4. The router reboots into OpenWrt after about three minutes. Put the computer
   back on automatic addressing; the router hands out an address on its LAN.

The LED pattern differs between bootloader versions. The signal that matters is
the recovery page answering at the stock address. If it does not appear after three
attempts, stop and report; the fallback is the serial console.

The stock address is the upstream OpenWrt default, the same on every router
flashed with it. It is the only literal address in this document:

```sh
export STOCK_ADDR=192.168.1.1   # leak-guard-allow: OpenWrt's published default
```

Then connect the router's WAN port to a network with internet, and leave the
computer on the LAN port.

### 2. First boot: key, packages, resolver, tailnet

A stock image has root with an empty password and accepts it over ssh, so the
first connection needs no credential. The script installs the key, arms a
router-side guard, turns password login off, proves a key-only connection works,
and only then removes the guard. If the key does not work, the guard turns
password login back on after four minutes.

```sh
export TS_AUTHKEY=...          # optional: omit to skip tailnet join
export TS_HOSTNAME=...         # optional: required only when TS_AUTHKEY is set
export NEXTDNS_PROFILE=...     # required
bash scripts/openwrt-first-boot.sh base "${STOCK_ADDR}" --authorized-key ~/keys.pub
```

`keys.pub` holds one public key per line. If you set `TS_AUTHKEY` and
`TS_HOSTNAME`, the router joins the tailnet and later steps can use its tailnet
name; if you omitted them, keep using `${STOCK_ADDR}` (the LAN address).

The package list is `travel/gl-mt3000/packages.list`. It is read by this script
and by the deploy script, so there is one list.

### 3. Deploy the agent

On a freshly flashed router, pass either `--client-bundle ~/client.json`
(extracts `home.endpoint` and `home.server_public_key` directly when you do not
need `lan_endpoints` or custom ports) or `--identity ~/identity.toml`:

```toml
# ~/identity.toml (replace placeholders with your real home server values)
[home]
endpoint = "vpn.your-home-domain.net"
server_public_key = "<your-home-server-public-key>"
# Optional: omit if you do not need home-LAN shortcut routing or custom ports
# lan_endpoints = [{ network = "<home-lan-cidr>", address = "<home-lan-ip>", port = 51931 }]
# ports = [51820, 51821, 51822, 51823]
#
# [policy]
# home_port = 51820
```

```sh
bash scripts/deploy-openwrt.sh <router> --identity ~/identity.toml
# Or, if you do not need lan_endpoints or custom ports:
bash scripts/deploy-openwrt.sh <router> --client-bundle ~/client.json
```

The first deploy takes about five minutes, most of it the rollback pre-test: the
script arms its own rollback, waits for the router's cron to fire it, and reads
back the log line and the self-disarm before it changes anything. The pre-test
restores into a side folder and checks the copy there, so it does not restart the
agent; a deploy restarts it once. On a first install there is no agent to restore,
and the script says so. The rest is unchanged: byte-for-byte transfer
check, restart from the router's own cron, and a check that the running process
is the one just installed.

### 4. Secrets that need the agent installed

```sh
bash scripts/openwrt-first-boot.sh secrets <router> \
  --client-bundle ~/client.json --wifi-secrets ~/wifi.json    # plus DD_API_KEY if set
```

The client bundle is imported into a scratch directory and only `keys.json` is
kept, so the `zippie.toml` the deploy installed is not overwritten.

### 5. Restart onto the keys and check

Restart from the router's own cron, never inline from the ssh session the
restart would cut (`/etc/zippie/restart-once.sh` runs `/etc/init.d/zippie stop`,
which tears down `pbz0` and kills the ssh session). Schedule a one-shot minute
matching `scripts/deploy-openwrt.sh`, reload cron, and read the crontab entry
back (busybox cron accepts malformed lines silently):

```sh
RESTART_WHEN="$(ssh root@<router> "python3 -c 'import time; t=time.localtime(time.time()+70); print(\"%d %d\" % (t.tm_min, t.tm_hour))'")"
ssh root@<router> "crontab -l 2>/dev/null | grep -v restart-once > /tmp/ct.\$\$; \
  echo '${RESTART_WHEN} * * * /etc/zippie/restart-once.sh' >> /tmp/ct.\$\$; \
  crontab /tmp/ct.\$\$; rm -f /tmp/ct.\$\$; /etc/init.d/cron reload"
ssh root@<router> "crontab -l 2>/dev/null | grep restart-once"
```

Then the live checks in the tickets that wait on this router (the list is in
infra#8894 <!-- leak-guard-allow -->). Before them, read the deploy's "checking the configured legs" block:
a leg that matches an interface this router does not have is printed as a
warning.

### 6. Enable the LAN Wi-Fi AP and configure stock OpenWrt Wi-Fi WAN stations

Stock OpenWrt 24.10.8 ships with **Wi-Fi radios disabled** (`disabled='1'`).
Before connecting a laptop wirelessly, enable the LAN AP on the router with
OpenWrt `uci` commands (or plug the laptop into the router's LAN Ethernet port):

```sh
# Replace country code ('US'), SSID, and passphrase with your own values:
ssh root@<router> "
uci set wireless.radio0.country='US'
uci set wireless.radio0.disabled='0'
uci set wireless.default_radio0.disabled='0'
uci set wireless.default_radio0.network='lan'
uci set wireless.default_radio0.mode='ap'
uci set wireless.default_radio0.ssid='Zippie-2G'
uci set wireless.default_radio0.encryption='psk2'
uci set wireless.default_radio0.key='change-this-passphrase'

uci set wireless.radio1.country='US'
uci set wireless.radio1.disabled='0'
uci set wireless.default_radio1.disabled='0'
uci set wireless.default_radio1.network='lan'
uci set wireless.default_radio1.mode='ap'
uci set wireless.default_radio1.ssid='Zippie-5G'
uci set wireless.default_radio1.encryption='psk2'
uci set wireless.default_radio1.key='change-this-passphrase'

uci commit wireless
wifi reload
"
```

**Radio budget warning:** The GL-MT3000 has two radios (2.4 GHz and 5 GHz). On
a radio that also runs a Wi-Fi WAN station, **the AP inherits the station's
channel** (see [travel/gl-mt3000/README.md](../travel/gl-mt3000/README.md#the-radio-budget-read-this-first)).

Next, configure stock OpenWrt Wi-Fi WAN stations (skip to Step 7 if you are only
testing over Ethernet WAN). Stock OpenWrt does not have the vendor firmware's
`apclix0` and `apcli0` station interfaces (`travel/gl-mt3000/zippie.toml`
defaults to those vendor names). On stock OpenWrt, Wi-Fi WAN stations are
standard UCI `wifi-iface` sections with `mode=sta` attached to a DHCP
`network.wwan` interface (matching `travel/bond-agent/zippie/wifi_uci.py`).

1. Create the `network.wwan` DHCP client interface that stations attach to:

```sh
ssh root@<router> "
uci set network.wwan=interface
uci set network.wwan.proto='dhcp'
uci commit network
/etc/init.d/network reload
"
```

2. Add a UCI station section (`mode=sta`) on the radio you want to use for a
   Wi-Fi WAN (remembering that each radio supports one station and any AP on
   the same radio inherits the station's channel). To let the agent's
   `wifi_uci.py` manage stations automatically from
   `/etc/zippie/wifi-secrets.json`, leave `wireless.pb_*` sections to the
   agent; to join an upstream SSID manually with UCI:

```sh
ssh root@<router> "
uci set wireless.pb_upstream=wifi-iface
uci set wireless.pb_upstream.device='radio1'
uci set wireless.pb_upstream.mode='sta'
uci set wireless.pb_upstream.network='wwan'
uci set wireless.pb_upstream.ssid='<upstream-ssid>'
uci set wireless.pb_upstream.encryption='psk2'
uci set wireless.pb_upstream.key='<upstream-passphrase>'
uci set wireless.pb_upstream.disabled='0'
uci commit wireless
wifi reload
"
```

3. Discover the stock OpenWrt station interface names (for example `phy1-sta0`
   or `wlan1-1`) with `ip -br link` and `iwinfo`:

```sh
ssh root@<router> "ip -br link; iwinfo"
```

4. Update the Wi-Fi `[[paths]]` entries in `travel/gl-mt3000/zippie.toml` to
   match those exact interface names (`match = { type = "interface", interface = "<sta-ifname>" }`)
   instead of vendor `apclix0` / `apcli0`. Because `scripts/deploy-openwrt.sh`
   refuses uncommitted changes to `travel/gl-mt3000/zippie.toml` by default,
   either **commit** the edit before re-deploying, or pass `--allow-dirty`:

```sh
# Option A: commit your zippie.toml edit first, then re-deploy
git add travel/gl-mt3000/zippie.toml && git commit -m "Match stock OpenWrt Wi-Fi station interfaces"
bash scripts/deploy-openwrt.sh <router>

# Option B: test an uncommitted edit with --allow-dirty
bash scripts/deploy-openwrt.sh <router> --allow-dirty
```

### 7. Verify bonded traffic from a laptop

Join the router's LAN Wi-Fi AP (or LAN Ethernet) from your laptop, ensure the
router is using an external WAN (Ethernet WAN and/or the Wi-Fi WAN station
configured in Step 6, not home Wi-Fi), and verify both the home exit IP and
active carrying legs:

```sh
# On the laptop: must return your home public IP
curl https://ifconfig.me

# On the router (or via SSH tunnel to http://127.0.0.1:8787/api/status):
ssh root@<router> 'zippie status'
```

For the full end-to-end onboarding flow, see
[docs/laptop-bonding-guide.md](laptop-bonding-guide.md).

## Proof run

`scripts/openwrt-vm-proof.sh` runs steps 2 to 5 against the stock aarch64 rootfs
of the same release in a container, with throwaway keys and a made-up server
identity. Run on 2026-12-10 on an aarch64 Mac with colima. The container uses the
`aarch64_generic` package feed and the container host's kernel; the router uses
`aarch64_cortex-a53` and its own kernel.

| # | Step | Result |
|---|---|---|
| 1 | Fetch the stock aarch64 rootfs, check the pinned sha256 and OpenWrt's published one | PASS |
| 2 | Boot it (unmodified except what a container forces) | PASS |
| 3 | Generate throwaway ssh key, server identity, WireGuard keys | PASS |
| 4 | `openwrt-first-boot.sh base`: empty-password first access, key installed and read back, lock guard armed and removed, password login off and a no-key connection refused, packages, Python imports, resolver profile, tailscaled running (`NeedsLogin`, not joined: no real key) | PASS |
| 5 | `base` run again changes nothing and installs nothing | PASS |
| 6 | `deploy-openwrt.sh --identity`: config rendered, rollback armed and fired by the router's cron, logged and self-disarmed (restart half skipped on a first install), bytes verified, boot service and wrapper installed, agent restarted from cron, running pid and fingerprint verified, helpers, cron entries, boot enable, rollback disarmed | PASS |
| 7 | Deploy over itself | PASS |
| 8 | `openwrt-first-boot.sh secrets`: client bundle imported (`keys.json` for all three legs, `zippie.toml` untouched), Wi-Fi passphrases and telemetry env written mode 0600 | PASS |
| 9 | Agent restarted from cron onto the keys: past "packet mode needs a client key", serving `/api/status` with the deployed fingerprint, legs down as expected with no radios | PASS |
| 10 | Boot persistence: `S99zippie`, cron and tailscale enabled in `/etc/rc.d`, cron table holds the watchdog, lan-guard, drift-check and muster-refresh entries | PASS |

Warnings the deploy printed on the clean router, all expected in a container and
all pointing at real-hardware checks below: no vendor radios to pin the BSSID on;
`sqm` configured but `pbz0` does not exist so no cake qdisc; legs `hotspot` and
`hotspot-2ghz` match interfaces `apclix0` and `apcli0` that stock OpenWrt does
not have.

### Failures the proof found, and the fix for each

| Step | What failed | Fix shipped |
|---|---|---|
| deploy | `python3: not found` while computing the rollback time; the deploy installs packages near its end, but arms the rollback with python first. | `openwrt-first-boot.sh base` installs the packages first; the deploy now stops early with a message that says so. |
| deploy | The rollback pre-test failed with "the agent did not come back" on a router that has no agent yet, refusing a deploy with nothing wrong with it. | Skipped only when there is demonstrably no agent to restore; the other proofs in the pre-test still run. |
| deploy | `/etc/init.d/zippie` and `/usr/bin/zippie` were installed after the restart that needs them, so the first restart started nothing. | Both are installed before the restart. |
| deploy | `ssl` is missing from stock Python (`No module named '_ssl'`), so the agent could not import. | `python3-openssl` added to the package list, plus an import check in first-boot. |
| deploy | The package list in the script lacked Python's split packages, the WireGuard tools and module, `ip-full`, `iwinfo`, the resolver and the shaper (`sqm-scripts`, `kmod-sched-cake`). | One list, `travel/gl-mt3000/packages.list`, read by both scripts. |
| deploy | A leftover `md5sum` built for another CPU was found by `command -v` and then failed ("Bad CPU type"). | The checksum helpers run the tool before trusting it. |
| deploy | `uci: Entry not found` when pinning the BSSID on radios named for the vendor firmware, which a stock image does not have. | Only radios that exist are touched, and the script says when none matched. |
| deploy | A configured leg can name an interface the router does not have and the deploy still passes. | A non-fatal warning per such leg after the restart. |
| deploy | A clean router has no identity values to preserve, so the renderer refused to ship the config. | `--identity FILE`. |
| first-boot | A `while read` loop around ssh swallowed the package list after the first package. | A `for` loop. |
| first-boot | The first version proved the key with an ordinary ssh connection. With a blank root password dropbear accepts ssh's "none" authentication, so that connection succeeds whether or not the key works; the router's log read "Auth succeeded with blank password" on every one. | The key is proven only after password login is off, behind a router-side one-shot cron guard that turns password login back on after four minutes unless a key-only connection has worked. |
| first-boot | busybox has no `install` or `stat`. | `cp` and `chmod`, `ls -l`. |
| deploy | Rollback helper scripts arrived with `._` AppleDouble copies when run from a Mac. | `COPYFILE_DISABLE=1` on that tar, as on the package tar. |

## What only the real router can prove

The container cannot show these. Each has the check to run once the router is
flashed and on the tailnet.

| Needs the router | Why | Check |
|---|---|---|
| The flash itself and the bootloader recovery page | Hardware and the bootloader | The recovery page answers, the router boots, `cat /etc/openwrt_release` reads `24.10.8` and `mediatek/filogic`. |
| Interface names for the legs | The repository config names the vendor firmware's station interfaces (`apclix0`, `apcli0`); stock OpenWrt names its station interfaces differently, and its WAN port is `eth0`. The deploy prints a warning for each leg whose interface is missing. | `ip -br link`, `iwinfo`, then correct `travel/gl-mt3000/zippie.toml` in a pull request (match by the new interface names — interface-only matching, never SSID) before the live proofs. |
| Radios and Wi-Fi station mode | No radios in a container | `iwinfo`; the agent's UCI station backend (`wifi_uci.py`) targets stock OpenWrt, so this is the first time it runs on the real hardware. |
| BSSID pinning | The radio names in the deploy are the vendor firmware's; on stock OpenWrt the deploy skips them | Decide from the new radio names whether the option is needed at all, and add the names. |
| WireGuard and the bond (`pbz0`, SQM cake qdisc) | The container host's kernel has no `pbz0`, and the deploy's SQM warning shows exactly that | `wg show`, `tc qdisc show dev pbz0`, `/api/status` shows paths in the bond. |
| Tailnet join | Needs the real tailnet key | `tailscale status` reads Running and the name is not suffixed. |
| Reboot persistence | A container restart is not a router reboot | `reboot`, then the agent, cron and tailscale are up again; `ls /etc/rc.d` shows `S99zippie`. |
| Resolver watchdog, carrying detection, lan-guard | They act on real routes and ports | The live checks in the tickets that wait on this router. |
