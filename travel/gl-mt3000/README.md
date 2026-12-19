# GL.iNet GL-MT3000 (Beryl AX)

The compact bond client. As of 2026-07-27 this is the **primary** travel target,
not an alternative to the UniFi UTR: the UTR cannot emit 2.4 GHz and 5 GHz
simultaneously, so it was dropped and the MT3000 now does double duty as both
the bond client AND the AP your devices join.

That double duty is the whole design constraint. Read the radio budget before
planning paths.

## The radio budget (read this first)

The MT3000 has **two** radios (2.4 GHz + 5 GHz). A radio acting as a station
(client) can still host an AP, but **the AP inherits the station's channel** -
you do not get free channel selection on a radio that is also a WAN.

| radio / port | role | yields |
|---|---|---|
| 2.4 GHz | STA -> hotspot A (+ AP on that channel) | Wi-Fi WAN 1 |
| 5 GHz | STA -> hotspot B (+ AP on that channel) | Wi-Fi WAN 2 |
| GbE WAN | Starlink dish / hotel ethernet | WAN 3 |
| USB 3.0 | phone tether (RNDIS/NCM) | WAN 4 |

**Two Wi-Fi WANs is the ceiling.** A third SSID does not become a third path;
it becomes one radio thrashing between two SSIDs. The agent enforces this
explicitly (`wifi_uci.assign_radios`) and logs what it skipped rather than
pretending. More paths must come from the ethernet WAN or USB tethering.

If you want three-plus Wi-Fi WANs, you need a Pi with USB Wi-Fi adapters, and
the MT3000 becomes AP-only. See `../../docs/hardware.md`.

## Stock firmware approach (fastest to a working trip)

GL firmware already ships repeater, tethering, multi-WAN failover, and a
WireGuard client. That gets you **failover, not aggregation** - good enough for
day one and worth having as the fallback you can reach from a phone.

1. **WAN1**: repeater to hotspot A
2. **WAN2**: tether or second-radio repeater to hotspot B
3. One WireGuard client to home (`pb-home0`) from a Zippie client bundle
4. WireGuard as the default route / full tunnel
5. GL multi-WAN handles uplink failover *underneath* the single tunnel

One tunnel over a failing-over uplink means every failover breaks existing
connections. Zippie's multi-tunnel mode exists to avoid exactly that.

## Full Zippie multipath on OpenWrt

Starting from a router flashed with stock OpenWrt, or rebuilding one after a
wipe? Use [docs/rebuild-from-clean-openwrt.md](../../docs/rebuild-from-clean-openwrt.md):
pinned image, first-boot script, deploy, and a repeatable proof. The steps below
describe the vendor firmware this directory was first written against.

### 1. Enable SSH and install your SSH key

All provisioning scripts (`scripts/install-runtime.sh`, `scripts/deploy-openwrt.sh`,
and `scripts/openwrt-first-boot.sh`) connect with `ssh -o BatchMode=yes` (key
authentication only, no interactive password prompt). Before running them,
enable SSH in the GL.iNet admin UI and copy your SSH public key into
`/etc/dropbear/authorized_keys` on the router:

```sh
# Install your SSH public key (enter the router's root password once):
ssh root@<router> 'mkdir -p /etc/dropbear && cat >> /etc/dropbear/authorized_keys && chmod 600 /etc/dropbear/authorized_keys' < ~/.ssh/id_ed25519.pub

# Verify non-interactive key login works:
ssh -o BatchMode=yes root@<router> true
```

### 1b. Install the pinned Python runtime

GL 4.8.1 is built on OpenWrt 21.02, which ships no Python by default and whose
frozen package feed only offers end-of-life Python 3.9. Do **not** install
`python3-*` from `opkg` or vendor `tomli` by hand. Instead, install the pinned
standalone CPython 3.13 runtime (which includes stdlib `tomllib` and PyNaCl)
from your workstation:

```sh
# from the repo root
scripts/install-runtime.sh <router>
```

See [Python on the vendor firmware: the pinned runtime](#python-on-the-vendor-firmware-the-pinned-runtime)
below for what `scripts/install-runtime.sh` verifies and swaps into `/opt/python`.
`scripts/deploy-openwrt.sh` skips feed `python3-*` packages once `/opt/python` is
present, while still reading `travel/gl-mt3000/packages.list` as the
single-source-of-truth package list for base tools.

Base tool notes on GL 4.8.1:

- `wireguard-tools`, `kmod-wireguard`, and `iwinfo` already ship with GL 4.8.1.
  Check with `opkg list-installed | grep -E 'wireguard|iwinfo|ip-full'`.
- `iwinfo` is what the agent reads SSIDs with. There is **no `iwgetid`, no
  `iw`, and no `nmcli`** on this platform.
- **No NetworkManager.** OpenWrt has no `nmcli`; Wi-Fi lives in UCI (`zippie/wifi_uci.py`
  on stock OpenWrt, or GL's repeater UI on vendor firmware — see below).

### 2. Create the station network

Stations attach to a netifd network that must already exist:

```sh
uci set network.wwan=interface
uci set network.wwan.proto=dhcp
uci commit network
/etc/init.d/network reload
```

### 3. Install the agent

**Use the script. Do not copy files by hand.**

On a fresh router (no live `/etc/zippie/zippie.toml` yet), supply the home
server's identity so `deploy-openwrt.sh` can replace the scrubbed
`server_public_key` and `endpoint` placeholders in `travel/gl-mt3000/zippie.toml`.
You can either pass `--client-bundle ~/client.json` directly (if you do not need
`lan_endpoints` or custom ports), or write a small `~/identity.toml`:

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
# from the repo root
# Fresh router (option A): extract home.endpoint and home.server_public_key from client.json
scripts/deploy-openwrt.sh <router> --client-bundle ~/client.json --dry-run
scripts/deploy-openwrt.sh <router> --client-bundle ~/client.json

# Fresh router (option B): supply ~/identity.toml (supports optional lan_endpoints and ports)
scripts/deploy-openwrt.sh <router> --identity ~/identity.toml --dry-run
scripts/deploy-openwrt.sh <router> --identity ~/identity.toml

# Existing router that already has a live /etc/zippie/zippie.toml: omit
# --identity and --client-bundle so the deploy preserves the router's live identity values:
scripts/deploy-openwrt.sh <router> --dry-run   # what would change
scripts/deploy-openwrt.sh <router>             # deploy, then prove it
```

For a boot with a suspect config, create `/etc/zippie/safe-mode` on the router
before rebooting. The init service then leaves the agent stopped, and the
watchdog does not re-arm it. Physical WAN routes remain available. After fixing
the config, remove the marker and run `/etc/init.d/zippie start`. The deploy
script installs and verifies the init service as well as the Python package.

Hand-copying is how the deployed agent drifted. On **2026-08-06** six of
nineteen modules on the live router differed from the repo, `telemetry.py` was
three days stale and owned by uid 501 rather than root, and five metrics that
shipped Datadog monitors already queried were not being emitted at all. One of
those monitors had been in Alert for days as a direct consequence. Throughout,
`/api/status` reported `"version": "0.1.0"`, because that string is a
hand-edited constant and therefore cannot be wrong.

The script exists to make that state impossible to reach quietly. It refuses to
deploy an uncommitted tree without `--allow-dirty`, verifies the bytes on the
router equal the bytes here **before** restarting anything, re-reads
`/api/status` to confirm the RUNNING agent reports the fingerprint it just
installed, disarms the rollback, and only then records what it installed in
`/etc/zippie/build.json`. The stamp is last on purpose: until the rollback is
disarmed it can still put the previous package and config back, and a stamp
written earlier would describe a config the router is no longer running
(#21). A mismatch at any of those points is a hard failure, not a warning.

**Why it pipes tar rather than using `scp`:** `scp` does not work against this
device at all. dropbear ships no SFTP server, and OpenSSH 9+ `scp` speaks SFTP
by default:

```
ash: /usr/libexec/sftp-server: not found
scp: Connection closed
```

A short write over that pipe is silent, which is exactly why the script hashes
the result instead of trusting the exit code.

**Checking what a router is running**, without deploying anything:

```sh
ssh root@<router> "PYTHONPATH=/opt/zippie-agent python3 -c \
  'from zippie import build; print(build.build_info())'"
```

`matches_deploy: false` means someone edited the running copy after it was
deployed. `null` means there is no deploy record to compare against.

<details>
<summary>The manual procedure this replaced (reference only)</summary>

```sh
# from zippie/travel/bond-agent
ssh root@<router> 'mkdir -p /opt/zippie-agent'
tar czf - zippie/*.py | ssh root@<router> 'tar xzf - -C /opt/zippie-agent'
```

This is what drifted. It verifies nothing, records nothing, and leaves no way
to tell afterwards what is running.
</details>

No package manager is needed on the router - the agent runs directly off
`PYTHONPATH` using the pinned runtime's stdlib and PyNaCl:

```sh
ssh root@<router> 'PYTHONPATH=/opt/zippie-agent python3 -m zippie.cli status'
```

Config is rendered from `travel/gl-mt3000/zippie.toml` and pushed by
`scripts/deploy-openwrt.sh`, which refuses to ship a placeholder value. Do not
`cat | ssh` it by hand.

### 4. Import keys and start

Do **not** run bare `zippie import /etc/zippie/client.json` after deploying:
`zippie import` overwrites `[home]`, `[policy]`, and `[agent]` in
`/etc/zippie/zippie.toml` (preserving only `[[paths]]`), wiping the deployed
router config. Instead, import the client bundle with
`scripts/openwrt-first-boot.sh secrets` from your workstation (preferred), which
imports into a scratch `--dest` directory and copies only `keys.json` (mode
`0600`) and `client.json`:

```sh
bash scripts/openwrt-first-boot.sh secrets <router> --client-bundle ~/client.json
```

Or, if running manually on the router, import into a scratch `--dest` directory
and copy only `keys.json` so `/etc/zippie/zippie.toml` stays intact:

```sh
umask 077
zippie import /etc/zippie/client.json --dest /tmp/zippie-import
cp /tmp/zippie-import/keys.json /etc/zippie/keys.json
chmod 600 /etc/zippie/keys.json
rm -rf /tmp/zippie-import
/etc/init.d/zippie enable
/etc/init.d/zippie start
zippie status
```

### 5. Install the dead-man watchdog

**This step was undocumented until 2026-08-01** and the watchdog was hand-installed,
so the running copy could drift from git with nothing to catch it. Install it
from the repo, never by editing in place:

```sh
# from zippie/travel/gl-mt3000
cat watchdog.sh | ssh root@<router> 'cat > /etc/zippie/watchdog.sh; chmod 0700 /etc/zippie/watchdog.sh'
# verify the transfer - dropbear has no SFTP and a truncated copy is silent
wc -l watchdog.sh
ssh root@<router> 'wc -l < /etc/zippie/watchdog.sh; sh -n /etc/zippie/watchdog.sh && echo SYNTAX_OK'

# cron entry (idempotent)
ssh root@<router> 'grep -q zippie-watchdog /etc/crontabs/root || \
  echo "* * * * * /etc/zippie/watchdog.sh >/dev/null 2>&1 # zippie-watchdog" >> /etc/crontabs/root
  /etc/init.d/cron reload'
```

What it does, in one line each:

- Pings two NextDNS anycast addresses once a minute. Three consecutive failures
  tear zippie down, because netifd's per-WAN routes underneath ours restore
  service by themselves.
- After a trip it re-arms **automatically** once the internet has been
  reachable for 10 consecutive checks - but at most twice per 24h. Exhausting
  that budget is the genuine flapping case and stays down for a human (#2137).
- Trip, re-arm, re-arm failure, and budget exhaustion all emit Datadog events
  (`aggregation_key: zippie-watchdog`). Verified live: the events API returns
  HTTP 202. A bond that is down must never be silent - both 2026-08-01 outages
  were invisible except as a 502 on the console.

State lives in two places on purpose: the re-arm budget in `/etc/zippie`
(overlayfs, survives reboot, or a reboot loop would reset the cap and re-arm
forever) and the fail/stable counters in `/tmp` (tmpfs, cleared on reboot,
which is correct because zippie starts clean after a boot anyway).

The state machine is covered by `tests/test_watchdog_rearm.py`, which runs the
real script against stubbed `ping`/`pgrep`/init.d. It is tested that way
because proving the re-arm by hand means killing the agent, and the agent
carries the bond that the SSH session driving the test rides on - the test
kills its own harness.

### 6. Connect a laptop and verify bonded traffic

Because the GL-MT3000 acts as both the bond client and your LAN AP, laptops
bond by joining the router's LAN Ethernet or Wi-Fi AP (no standalone laptop
binary exists). If you flashed stock OpenWrt 24.10.8, enable the LAN Wi-Fi AP
first per Step 6 of
[docs/rebuild-from-clean-openwrt.md](../../docs/rebuild-from-clean-openwrt.md)
— remember that any radio also acting as a Wi-Fi WAN forces its AP onto the
station's channel.

From a laptop on the router's LAN or Wi-Fi AP (with the router on an external
WAN, not home Wi-Fi):

```sh
# Must return your home public IP:
curl https://ifconfig.me

# Confirm legs are up and carrying traffic:
ssh root@<router> 'zippie status'
# Or inspect /api/status over an SSH tunnel to http://127.0.0.1:8787/api/status
```

See [docs/laptop-bonding-guide.md](../../docs/laptop-bonding-guide.md) for the
complete zero-to-verified laptop onboarding flow.

## Python on the vendor firmware: the pinned runtime

The vendor's current firmware ships no Python, and its frozen package feed only offers an end-of-life interpreter. `scripts/install-runtime.sh <host>` installs a standalone CPython 3.13 for aarch64 musl under `/opt/python`, with PyNaCl from pinned wheels, and points `/usr/bin/python3` at it. Every input and its sha256 are in `runtime.lock`; bump a line there and re-run. The script stages the build in a root-only directory beside `/opt/python` and, before it swaps anything, runs a check on the router: the agent's imports, PyNaCl encryption, an HTTPS request, and an import of every remaining compiled module, so a prune that removes a library something still links fails the install. A re-run on a current router changes nothing. The script prints the pruned size on its `size:` line (35M for the current lock), and the check runs on the firmware's older musl 1.1.

`scripts/deploy-openwrt.sh` skips the feed's `python3-*` packages once the pinned runtime is in place. Stock OpenWrt keeps using its own feed's Python.

## Who owns the WANs: mwan3 or the agent?

**Pick one. Do not run both.** They both write default routes and both believe
they are authoritative; run together, the symptom is a default route that flaps
on every health check.

- **Agent owns routing (recommended for Zippie):** do NOT install `mwan3`.
  The agent builds the weighted multipath default route itself
  (`ip route replace default nexthop ... weight N`), which is what makes
  `aggregate` mode work at all. mwan3 cannot express per-path WireGuard tunnels.
- **mwan3 owns routing:** Zippie degrades to the stock single-tunnel failover
  above. Choose this only if you want GL's UI to stay in charge.

GL firmware may enable mwan3 for its own multi-WAN UI. Check
`/etc/init.d/mwan3 status` before starting the agent.

## Sections the agent owns

The UCI backend only writes sections it named itself, prefixed `pb_`
(e.g. `wireless.pb_STARLINK`). A GL.iNet factory repeater profile on the same
radio is never disabled by us - pinned by
`tests/test_wifi_uci.py::test_try_join_never_disables_sections_we_do_not_own`.

To see what the agent created:

```sh
uci show wireless | grep '\.pb_'
```

## Interface naming

Match paths by **interface only** in `zippie.toml` (for example
`match = { type = "interface", interface = "apclix0" }`), never by SSID. SSIDs
are user-editable and can change at any time, which causes SSID-matched paths to
drop out (see the rule at the top of `travel/gl-mt3000/zippie.toml`). Because
interface names differ between vendor firmware (`apclix0`, `apcli0`, `eth0`,
`usb0`) and stock OpenWrt (`phy0-sta0`, `phy1-sta0`, `eth0`), verify the exact
names on your router with `ip -br link` and `iwinfo`.

## CPU / throughput

WireGuard on the MT3000 handles typical travel rates (tens to a few hundred Mbps
aggregate). If you routinely push multi-hundred Mbps bonded, move the bond engine
to a Pi 5 and use the MT3000 as AP only.

## Surveyed on the real device (2026-07-27)

Read-only survey of the live unit (GL-MT3000, firmware 4.8.1, OpenWrt
21.02-SNAPSHOT, target mediatek/mt7981, kernel 5.4.211), reached over GoodCloud
remote SSH. These supersede the assumptions this file previously carried.

| check | result | so what |
|---|---|---|
| `mwan3` | **not enabled** | the agent can own routing uncontested |
| `ip -j addr` | **works** | the agent's JSON parsing is fine as-is |
| WireGuard | `kmod-wireguard` + `wireguard-tools` **already installed** | nothing to add |
| `/overlay` free | **138.9 MB of 159.8 MB** | ample room for python3 |
| python3 | **NOT installed**, and `/var/opkg-lists/` empty | needs `opkg update` first, over metered cellular |

Live interface map (`iwinfo`), showing AP and Client concurrent on BOTH radios:

```
apcli0    ESSID: unknown          Mode: Client  ch 3    PHY ra0     <- idle, free slot
apclix0   ESSID: "example-hotspot"  Mode: Client  ch 149  PHY rax0    <- phone hotspot
ra0       ESSID: "example-router"           Mode: Master  ch 3    PHY ra0
ra1       ESSID: "example-router-iot"       Mode: Master  ch 3    PHY ra0
rax0      ESSID: "example-ap-1"   Mode: Master  ch 149  PHY rax0
rax1      ESSID: "example-ap-2"   Mode: Master  ch 149  PHY rax0
```

**The AP-inherits-the-station-channel rule above is confirmed, not theoretical:**
`ra0` (AP) and `apcli0` (client) both sit on ch 3; `rax0` (AP) and `apclix0`
(client) both on ch 149.

Live routing table - a working two-path setup already exists:

```
default via 192.0.2.1    dev apclix0 metric 20   <- phone hotspot (5 GHz station)
default via 198.51.100.1 dev eth2    metric 30   <- USB 4G dongle
```

With `apcli0` idle, that is **three** usable paths today: 5 GHz station, 2.4 GHz
station, and the USB dongle - without touching the ethernet WAN.

## IMPORTANT: the UCI station backend does NOT drive this firmware

`zippie/wifi_uci.py` creates stations as `wifi-iface` sections with
`mode='sta'`. That is correct for **stock mac80211 OpenWrt** (and a Pi), and
wrong here. GL's build is MediaTek proprietary (`iwinfo` reports `Type: mtk`)
and its stations are dedicated `apcli0` / `apclix0` interfaces owned by GL's own
repeater manager - `uci show wireless` on this device contains **no sta section
at all**.

So `auto_join_configured()` now **detects the MediaTek stack and refuses**,
rather than writing config that would look successful and join nothing. Until an
apcli-native joiner exists, join upstream SSIDs through the GL UI (or its
repeater config) and match their station interfaces (`apclix0` / `apcli0`) by
interface in `zippie.toml`.

Two bugs this survey caught, both of which would have shipped silently:

1. `scan_ssids()` was passing UCI device names (`mt798111`) to `iwinfo`, which
   takes **interface** names (`ra0`, `apcli0`). It returned an empty set, the
   caller read that as "nothing visible", and every join was skipped.
2. The `mode='sta'` model above, which does not exist on this driver.

Both are pinned by tests using output captured verbatim from this device.

## Status: the agent RUNS here (2026-07-27)

Deployed and executed on the live unit. It loads the config, recognises both
real WANs, and starts its dashboard:

```
zippie.agent: dashboard on http://127.0.0.1:8787
zippie.agent: zippie agent starting mode=aggregate paths=['hotspot', 'dongle4g'] home=...
zippie.agent: loop error: missing home server_public_key; import a client bundle first
```

That final line is the correct stopping point, not a bug: there is no home bond
server yet, so there is no client bundle to import and no peer key to build
tunnels against. **The client half is proven; the home exit is what remains.**

Live path set on the test bed (phone hotspot + USB 4G dongle, both cellular):

```
apclix0  192.0.2.2     ssid=example-hotspot   <- matched by SSID
eth2     198.51.100.2             <- matched by interface
apcli0   (idle)                   <- a third path slot, free
```

SSID matching only works because `net.wifi_ssid()` now understands `iwinfo`.
Before that it tried `iwgetid` / `iw` / `nmcli`, **none of which exist here**, so
every path reported `ssid=None` and SSID-matched paths could never bind.

Still open: `wifi_uci.py`'s UCI station backend cannot drive this firmware (see
above) - joining upstream SSIDs is still manual via the GL UI.
