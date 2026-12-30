Last checked against the code: 2026-12-13.

# Setup reference

**No standalone laptop client exists.** Laptops bond by joining a travel
router's LAN Ethernet or Wi-Fi AP (typically the GL-MT3000, or a Raspberry Pi
`eth0` shared LAN / generic AP). For the end-to-end onboarding path from home
exit to verified laptop bonding, start with
[laptop-bonding-guide.md](laptop-bonding-guide.md).

## Operating modes

**1. Zippie agent (default, this repo).** A lightweight multipath stack you
control end-to-end:

- One **WireGuard** tunnel per WAN path back to home
- Continuous **latency / loss** probes
- **`prefer` mode (default):** one active path - health, data-cap soft
  limits, `cost_class`, then priority (pick the single best link)
- **`aggregate` mode:** weighted multipath across healthy paths (max
  multi-flow speed)
- Works on Raspberry Pi OS, Debian, and GL.iNet (OpenWrt)

Best for: always-up travel with Starlink + several 50GB phone lines (Operator
+ Co-operator) without burning every cap at once. Details:
[path-selection.md](path-selection.md).

**2. OpenMPTCProuter (optional, true single-flow bonding).** When you need
**true MPTCP channel bonding** of a single TCP stream, so one download spans
several WANs at once:

- Home: OMR server install on an always-on box with a public IP or
  port-forward at the home gateway
- Travel: OMR OpenWrt image on Pi (or custom build for MT3000-class hardware)

See [openmptcprouter.md](openmptcprouter.md). Zippie can sit in
front as WAN health / SSID joiner even when OMR owns the tunnels.

## Status dashboard

```bash
# the agent serves it; it does not run standalone
ssh root@<router> '/etc/init.d/zippie start'
```

- Default (loopback-only): `http://127.0.0.1:8787/` (bound to `127.0.0.1` by
  default in `travel/bond-agent/zippie/config.py` and `cli.py`). Reach it from
  a laptop over an SSH tunnel:
  `ssh -N -L 8787:127.0.0.1:8787 <user>@<travel-host>`.
- LAN access (optional): to let phones or LAN clients reach the dashboard on
  `<router-lan-ip>:8787`, follow [phone-setup.md](phone-setup.md) to bind
  `dashboard_host` to the router LAN bridge IP under `[agent]` and configure
  `<state_dir>/console_token`. Do not bind `0.0.0.0` on a travel router.
- Optional tailnet proxy: if fronted at `zippie.<your-tailnet-domain>` via a
  Caddy wildcard for `*.<your-tailnet-domain>`, proxy to the loopback listener.

It shows per-path RTT, loss, bytes, weight, tier and which path is primary.
The cap bar is currently a **placeholder**; see
[state-of-play.md](state-of-play.md).

`tailscale serve` cannot host the custom name: it only terminates TLS for the
node's own `*.ts.net` MagicDNS name, and GL's admin nginx already owns
`0.0.0.0:443` on this router. `dashboard_host` must be set under `[agent]`;
at top level it is silently ignored.

## Security

- All path traffic is **WireGuard** (Noise_IK, modern crypto).
- The home server only accepts provisioned peer public keys.
- Travel WireGuard private keys live in `/etc/zippie/keys.json` (0600, per
  `travel/bond-agent/zippie/cli.py`), travel runtime state lives in
  `/var/lib/zippie/`, and home server state lives in `/var/lib/zippie-home`
  (per `home/bond-server/zippie_home.py`). Never commit real keys.
- Optional: lock home `AllowedIPs` and use a separate LAN for travel exit.

## Device drift check

Run `python3 scripts/check-device-drift.py <status-url> ...` from a checkout
of `main` to compare live devices with that same checkout. See
[`scripts/device-drift.env.example`](../scripts/device-drift.env.example) for
the scheduled workflow's `ZIPPIE_STATUS_URLS` setting. The workflow requires
your own self-hosted runner with tailnet access and a repository secret
containing the device status URLs. Device-side GitHub credentials are
optional. See [`coldboot-testing.md`](coldboot-testing.md) for
result semantics.

## Configuration

`/etc/zippie/zippie.toml` (a full sample is in
[`configs/examples/zippie.toml`](../configs/examples/zippie.toml)):

```toml
[home]
endpoint = "home.example.com"   # Dynamic DNS to your home public IP
# one UDP port per path (recommended) OR single port with multi-peer
ports = [51820, 51821, 51822, 51823]

[policy]
mode = "prefer"  # prefer (one path) | aggregate (multipath) | redundant
probe_interval_ms = 500

[[paths]]
name = "starlink"
priority = 10
cost_class = "metered"
monthly_cap_gb = 50
match = { type = "ssid", ssid = "STARLINK" }

[[paths]]
name = "verizon"
priority = 30
cost_class = "throttle_ok"  # still usable after soft cap
monthly_cap_gb = 50
match = { type = "ssid", ssid = "PHONE-VZ" }
```

`[policy] datapath_impl` names the engine that moves the packets in packet
mode: `python`, the default, or `go`, which runs `zippie-datapath` as a child
of the agent. If the Go engine keeps failing, Python takes over until the agent
restarts. `datapath_engine` in `/api/status` says which one runs now, and
`links_behind_s` for how many seconds it has not had the links the agent wants.
`scripts/deploy-openwrt.sh` builds the engine from the commit it deploys and
installs it in the package at `zippie/bin/zippie-datapath`, whichever engine is
named. `build.engine_matches_deploy` in the status says whether it is still that
file.

`[policy] engine_outlives_agent` (default `false`) leaves the Go engine, its legs
and the default route in place when the agent restarts, and the next agent takes
them over. It does so only when the settings, the program and the key file are the
same; otherwise it starts a new engine, which cuts the bond for a moment. The
default route stays for at most 12 seconds without proof, and not at all after a
second takeover in a row that no answer followed. An engine without an agent ends
after 3 minutes. Set to `false` again, the next agent ends an engine that was left
and starts its own. `zippie once` or a second `zippie up` beside a running agent gets
no engine. If the fixed legs have an MTU above 1280 and a phone joins after the
takeover, the firewall is built again once. `/etc/init.d/zippie stop` and `restart` still take everything down.
On a router the setting also starts the agent under `agent-keeper.sh`. An agent
that has not answered on its status page for 60 seconds (150 at the first start) is
replaced by the one before the last deploy, with the config saved beside it, and
`/etc/zippie/state/previous-agent.used` gets a line with the time. The engine runs
on meanwhile. `/etc/init.d/zippie restart_agent` changes only the agent and goes
back to the installed one.
Before you set it on a router, measure there how long an agent takes from its start
to its first answer: it has to be well under 60 seconds. A deploy also has to learn
to wait: an agent that answers and only then fails passes today if the deploy ends its
rollback before the keeper changes agents. Then check two things: `/etc/init.d/zippie` has the
function `end_engine`, and procd, when it ends the agent, leaves other processes of
the service alone (`kill` the agent once and look whether the engine still runs).

In packet mode, `[policy] adaptive_duplicate_loss_pct` sets
the per-leg loss percentage above which duplicate fan-out can widen. The
default is 10; values from 5 inclusive to 100 exclusive are supported. Set it
to 0 to disable widening; other values outside that range also disable it.
The decision uses recent keepalive outcomes for every carrying leg, requires
enough samples, and returns to the configured `duplicate_fanout` after
sustained recovery. Unknown or stale loss keeps fan-out bounded. Widening
sends extra copies and can increase bandwidth and CPU use.

`[policy] first_devices` lists the MAC addresses of devices whose packets go first
inside the bond in packet mode, in both directions, for example a voice device:
`first_devices = ["its MAC address"]`. A phone that changes its
address on every network cannot be listed. `first_max_kbps` (2000) bounds what they
send together, and home has the same bound for the answers. A device over it is
treated like any other. Both ends have to run a version that knows the setting.
Write the list into the router's own `/etc/zippie/zippie.toml`, not into the file you
deploy from. A deploy carries a well-formed list over. It stops before it sends
anything when an entry is no MAC address. `first_max_kbps` is not carried over, so a
value of your own belongs into the file you deploy from.

## What you bring

What you bring (none of it ships with the repo):

| Role | Device | Notes |
|---|---|---|
| Primary bond client + travel LAN AP | [GL-MT3000 (Beryl AX)](https://www.gl-inet.com/en-us/products/gl-mt3000) | Dual-band Wi-Fi 6, OpenWrt-based; does double duty as bond client and LAN Wi-Fi AP. **One** USB port (the 2.0 and 3.0 buses share one connector) |
| Optional bond client | Raspberry Pi 4/5 | Optional alternative: USB NICs / Wi-Fi dongles for 3+ Wi-Fi WANs; connect a laptop or generic AP to `eth0` (see `travel/rpi/README.md`). The UniFi UTR previously used here is retired |
| WAN sources | Starlink, phone hotspots (T-Mo, VZ) | Agent auto-joins preferred SSIDs |
| **Phone legs** | iPhone / Android on the router's wifi | Run the Companion relay; the phone lends its cellular. **Both platforms announce**; a phone that is present is a leg and a phone that is absent is not |
| **Phone power** | USB-C PD source, not the router | The router cannot keep a relaying phone charged ([why](hardware.md#powering-phone-legs)) |
| Bond server | Mini PC / Pi / NUC on the home LAN | Port-forward UDP 51820+; 2.5G NIC preferred |

Why phones need their own supply, and which cable to buy, is in
[hardware.md](hardware.md#powering-phone-legs).

## Compared with commercial bonding

| Typical commercial bonding | Zippie |
|---|---|
| Per-router / seat license | Free, self-hosted |
| Vendor cloud exit nodes | **Your own** home exit (low latency to home, full rate) |
| Black-box bonding | Inspectable agent + WireGuard + optional OpenMPTCProuter |
| Extra SKU for travel routers | Designed for GL-MT3000 and Raspberry Pi |
