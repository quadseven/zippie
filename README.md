# Zippie

Self-hosted multipath internet bonding that exits at your own home uplink.

Last checked against the code: 2026-12-14.

Zippie spreads traffic across every link a traveling household has, such as
Starlink, hotel ethernet, repeated wifi and phones, and reassembles it at one
exit. It runs on one travel router today: see [Status](#status). Device
identity lives in [muster](https://github.com/quadseven/muster).
`muster` handles device certificate issuance and key rotation. New to the
project? Read [CONTEXT.md](CONTEXT.md) first for the vocabulary (legs, bond,
home transport, fleet hub, console, and relay).

## What it does

- Keeps connections up when a link dies. Address-loss failover measured in the
  tens of milliseconds on 2026-09-01; a captive portal or half-dead wifi waits
  for the periodic health probes (keepalive pings that detect dead links).
- Phones can join as cellular legs (individual WAN links in the bond) with zero
  app install via Wi-Fi hotspot
  or USB tethering (`RNDIS/NCM`; see
  [travel/gl-mt3000/README.md](travel/gl-mt3000/README.md)), or by running a
  self-built Companion app on the router's wifi so the phone becomes a leg when
  present and stops being one when absent, on both iPhone and Android.
- Bonded uplink is limited by the sum of travel links. Downlink is also limited
  by the home uplink and server NIC.

## Quick start

There is no standalone laptop binary (`travel/datapath-go/cmd/` contains only
the router datapath and server-side `zippie-clienthome`, the standalone home
exit for direct phone clients). Laptops bond by
joining a travel router's LAN Ethernet or Wi-Fi AP. For the end-to-end path
from home exit setup through LAN AP activation and laptop verification
(`curl https://ifconfig.me` and `/api/status` or `zippie status`), follow
[docs/laptop-bonding-guide.md](docs/laptop-bonding-guide.md).

The installers read files from the checkout, so `curl | bash` fails. Debian or
Ubuntu at home, Raspberry Pi OS or Debian on the road. Unverified: neither
installer was run for this check, and the live exit does not use them.

```bash
# Home server: forward UDP 51820-51823 at the home gateway.
git clone https://github.com/quadseven/zippie && cd zippie
sudo scripts/install-home.sh
sudo zippie-home init --public-endpoint home.example.com
sudo systemctl enable --now zippie-home
sudo zippie-home add-client travel-pi
# Copy /var/lib/zippie-home/clients/travel-pi.client.json to the travel host.

# Travel client: clone on the travel host, import, configure, and enable.
git clone https://github.com/quadseven/zippie && cd zippie
sudo scripts/install-travel.sh
sudo zippie import /path/to/travel-pi.client.json
# Edit SSIDs in /etc/zippie/zippie.toml and PSKs in /etc/zippie/wifi-secrets.json.
sudo systemctl enable --now zippie
# Open the loopback-only dashboard over SSH:
# ssh -N -L 8787:127.0.0.1:8787 <user>@<travel-host>
```

The GL-MT3000 is the primary target and acts as both the bond client and LAN
Wi-Fi AP. See [travel/gl-mt3000/README.md](travel/gl-mt3000/README.md) and
[docs/laptop-bonding-guide.md](docs/laptop-bonding-guide.md) to enable the AP,
connect a laptop, and verify the home exit IP and carrying legs. To add a phone
cellular leg without installing an app, connect the phone via Wi-Fi hotspot or
USB tethering (`RNDIS/NCM`) using the radio and USB port layout in
[travel/gl-mt3000/README.md](travel/gl-mt3000/README.md). For dynamic phone leg
announcement and budget tracking, build the Companion app from source
([companion/README.md](companion/README.md) for iOS,
[companion-android/README.md](companion-android/README.md) for Android) and
follow [docs/phone-setup.md](docs/phone-setup.md).

## How it works

```mermaid
flowchart LR
  L[Starlink, ethernet, wifi] --> C
  PH[Phone: Wi-Fi hotspot, USB tether RNDIS/NCM, or Companion] --> C
  C[Agent on the travel router] -->|WireGuard inside the bond| S[Home exit]
  S -->|NAT| NET[Internet]
  C --> D[Status dashboard]
  H[Hub] -->|polls| C
```

The agent in `travel/bond-agent/` watches each leg and sends packets across
them. Phones can supply a leg with zero app install over Wi-Fi hotspot or USB
tethering (`RNDIS/NCM`; see
[travel/gl-mt3000/README.md](travel/gl-mt3000/README.md)), or over the router's
LAN Wi-Fi with the Companion app. WireGuard encrypts once, above the bond; the
home end (`zippie-home`, the home transport) reorders packets, recovers losses
and passes them to its WireGuard server. It uses Noise_IK (WireGuard's
authenticated key-exchange handshake). An optional fleet hub (`zippie-hub`,
labeled Hub above) polls routers from home to report status when the bond
itself is down.
WireGuard keys live in `/etc/zippie/keys.json` and runtime state lives in
`/var/lib/zippie/`. [ARCHITECTURE.md](ARCHITECTURE.md) follows one packet end
to end.

In route mode (`datapath = "route"`, the default in `zippie/models.py`),
`prefer` mode (default) uses one path and `aggregate` mode uses all healthy
ones. The live travel router runs `datapath = "packet"`
(`travel/gl-mt3000/zippie.toml`), where traffic is sprayed per packet over
`pbz0` (the bonded WireGuard interface) and `[policy]` `mode` is not consulted. See
[docs/path-selection.md](docs/path-selection.md) and
[docs/architecture.md](docs/architecture.md).
[docs/openmptcprouter.md](docs/openmptcprouter.md) covers the optional
OpenMPTCProuter route. The agent binds the dashboard loopback-only on
`http://127.0.0.1:8787/`, reached over an SSH tunnel.

## Run and test locally

The offline proof needs no root and no real WANs: `./scripts/smoke-test.sh` or
`make smoke`.

To compare live devices with a checkout, run
`python3 scripts/check-device-drift.py <status-url>`. The nightly workflow
reads the same URLs from `ZIPPIE_STATUS_URLS`.

## How to test

These are the core pull request checks, from the repo root. AGENTS.md lists the
rest. They pass on macOS too; CI runs Linux and is the judge.

```bash
uvx ruff@0.15.10 check . && uvx ruff@0.15.10 format --check .
(cd travel/datapath-go && go vet ./... && go test ./... -race -count=1)
(cd travel/bond-agent && uv run --with 'pytest>=8.0' --with tomli \
  --python 3.9 python -m pytest -q)
bash scripts/check-no-operator-hosts.sh --self-test
bash scripts/check-no-operator-hosts.sh
python3 travel/bond-agent/tests/test_readme_standard.py
```

## Configuration

The agent reads `/etc/zippie/zippie.toml`. Start from
[configs/examples/zippie.toml](configs/examples/zippie.toml). Set the home
endpoint, its UDP ports and one `[[paths]]` entry per link.
`dashboard_host` must be set under `[agent]`; at top level it is ignored.
To connect an iOS or Android phone as a Contributor leg, follow
[docs/phone-setup.md](docs/phone-setup.md) to bind `dashboard_host` to the
router LAN bridge IP and configure `<state_dir>/console_token`.
For home-issued phone certificates, see the
[console authorization setup](docs/architecture.md#router-console-device-authorization).

Nothing ships with the repo: bring a router, a home exit with inbound UDP, and
USB-C power for phones ([why](docs/hardware.md#powering-phone-legs)).
[docs/setup-reference.md](docs/setup-reference.md) holds the older long text.

## Status

This section tracks the maintainer's live reference deployment (not a
prerequisite for self-hosting; self-hosted setups only need a travel router and
a home exit host from [Quick start](#quick-start)).

- Live: the GL-MT3000 travel router, plus `zippie-home` (home transport) and
  `zippie-hub` (fleet hub) as pods in a private Oracle Kubernetes Engine (OKE)
  cluster (both 1/1 on 2026-11-01). The exit pod uses host networking (binding
  directly to the node's network stack instead of a pod overlay), so
  `home/bond-server/` systemd setup is not what runs.
- Android: operator binaries for Zippie Companion (`app.zippie.companion`) live
  in private managed Google Play Production (last updated 2026-08-18, per the
  operator; no public store page, 404 on 2026-11-01). `app.muster.agent` is
  also registered privately. External users build and sideload the Android
  Companion app from source ([companion-android/README.md](companion-android/README.md)),
  or use Wi-Fi hotspot / USB tethering (`RNDIS/NCM`) with no app install.
- iOS: operator binaries are private internal TestFlight only (last upload run
  2026-09-22). External users build and install the iOS Companion app from
  source with their own Apple Team ID ([companion/README.md](companion/README.md)),
  or use Wi-Fi hotspot / USB tethering (`RNDIS/NCM`) with no app install.
- Stubbed: the dashboard data-cap bar shows typed-in numbers.
- Deployed, no client yet: `zippie-clienthome`, running beside `zippie-home`
  since 2026-12-01 with one test client; phone clients come with #138
  (standalone phone client tracking issue).
- Retired: the Fleet MDM (mobile device management for test handsets; retired
  2026-10-16, `fleet/` is history) and the UniFi UTR (Ubiquiti travel router
  hardware) as primary target. The nightly device drift check and the agent
  tests were green on `main` on 2026-12-12.

Open work: [goal issue](https://github.com/quadseven/zippie/issues/205).
Measurements: [docs/state-of-play.md](docs/state-of-play.md). Conventions:
[docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

## How it deploys

This section describes the maintainer's automated reference deployment to a
live router and private OKE cluster; self-hosted users deploy manually using
the [Quick start](#quick-start) installers or scripts. A merge deploys the
hub by itself. The router and both home ends wait for a start by hand. The apps check for changes daily. There is no staging device.

| Change | After a merge |
|---|---|
| `travel/**` except docs and tests, `scripts/deploy-openwrt.sh`, `scripts/lib/**` | Nothing on the router. `check.device-drift.yml` lists what is merged and not installed. A person starts `deploy.travel-router.yml` with the commit to install, which restarts the bond |
| `deploy/oke/zippie-hub/**` | `deploy.oke-manifests.yml` applies to the cluster; it also reconciles every 6 hours |
| `deploy/oke/zippie-home/**`, `deploy/oke/zippie-clienthome/**` | Nothing at the home ends. A person starts `deploy.oke-manifests.yml` with `target=zippie-home` or `target=zippie-clienthome`, which rolls that pod |
| `travel/datapath-go/**`, `deploy/oke/zippie-clienthome/**` | `build.clienthome-image.yml` publishes an image and deploys nothing |
| App sources in `companion-android/`, the Go core in `travel/datapath-go/` | `app.companion-android.release.yml` publishes a signed APK as a GitHub release |
| App sources in `companion/`, the Go core in `travel/datapath-go/` | `app.companion-ios.testflight.yml` releases a build to the internal testers |

The daily checks run at 09:07 UTC for iOS and 09:17 UTC for Android. Each
compares `main` with its last successful delivery using the signing job's
`sparse-checkout` list up to `/.gitignore`. A successful publish or distribution job marks the delivered revision.
Unchanged inputs skip the build. Missing history requests a build. A failed
release leaves its changes for the next check.
Both can also be started by hand from `main`. No workflow uploads to
Google Play, so a Play release is a manual console upload.

## Contributing

Changes land through a pull request. `zippie datapath go test`,
`android verdict` and `Grug - Chief` (the PR plan/metadata check) are the
required checks; review by `grug-tribe[bot]` and the leak
scan also run. Read [AGENTS.md](AGENTS.md) first: this repository is public,
and the router's only uplink is the bond itself.

## Layout

```
travel/bond-agent/   multipath agent (Python 3.9)
travel/datapath-go/  Go datapath and mobile bind module
travel/gl-mt3000/    router scripts and rollback
travel/rpi/, travel/unifi-utr/  older target notes
home/bond-server/    self-hosted home exit
deploy/oke/          Kubernetes manifests; targets.tsv lists what deploys
hub/                 hub page for every node
dashboard/           status UI served by the agent
companion/           iOS app
companion-android/   Android app
design/              tokens and icon generator
fleet/               retired MDM policy fragments
configs/, scripts/   samples, installers, deploy, guards
```

## Docs

- [docs/laptop-bonding-guide.md](docs/laptop-bonding-guide.md): end-to-end
  home exit, travel router, LAN AP, and laptop verification guide.
- [docs/phone-setup.md](docs/phone-setup.md): end-to-end iOS and Android
  Contributor-mode phone setup, LAN `dashboard_host` binding, and
  `console_token` configuration.
- [companion/README.md](companion/README.md): build and install the iOS
  Companion app from source with your own Apple Team ID and bundle prefix.
- [companion-android/README.md](companion-android/README.md): build and
  sideload the Android Companion app from source.
- [ARCHITECTURE.md](ARCHITECTURE.md): the system and a packet's path.
- [DECISIONS.md](DECISIONS.md): decisions and the incidents behind them.
- [CONTEXT.md](CONTEXT.md): the vocabulary.
- [docs/](docs/architecture.md): design notes, runbook and hardware guides.

## License

AGPL-3.0. Not affiliated with GL.iNet or any commercial bonding vendor.
