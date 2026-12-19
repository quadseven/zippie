# Laptop bonding guide

**There is no standalone laptop client binary.** `travel/datapath-go/cmd/` ships
only `zippie-datapath` (the router datapath) and `zippie-clienthome` (server
side, no client yet). To put a laptop on a bonded connection, you deploy a
travel router that bonds your WAN links to your home exit and join the router's
LAN Ethernet or Wi-Fi AP from your laptop.

The primary travel router is the **GL.iNet GL-MT3000 (Beryl AX)**, which runs
both the Zippie bond client and the LAN Wi-Fi AP your laptop joins. If you use a
Raspberry Pi as the bond client instead, plug your laptop directly into Pi
`eth0` or attach a generic AP to `eth0` (see
[travel/rpi/README.md](../travel/rpi/README.md)). The UniFi UTR is retired and
not used for new setups.

```
WANs (Starlink, hotel Ethernet, phone hotspots, Companion phones)
        |
        v
Travel router (GL-MT3000 running Zippie agent + LAN AP)
        |
   LAN Ethernet or Wi-Fi AP
        |
        v
Laptop / work devices  -->  bonded exit at home public IP
```

## 1. Set up the home exit

Pick an always-on Debian or Ubuntu host on your home LAN and forward UDP ports
`51820-51823` at your home gateway to that host.

```bash
git clone https://github.com/quadseven/zippie && cd zippie
sudo scripts/install-home.sh
sudo zippie-home init --public-endpoint home.example.com --transport-port 51831
sudo systemctl enable --now zippie-home zippie-home-transport
sudo zippie-home add-client travel-router --profile gl-mt3000
```

Passing `--transport-port 51831` enables packet mode on the bare host: `zippie-home up` writes `/var/lib/zippie-home/transport.env` and redirects UDP `51820-51823` to `51831`, and `zippie-home-transport.service` runs `python3 -m zippie.home_transport` after `zippie-home.service`. (Hosts that omit `--transport-port` stay in route mode and skip `zippie-home-transport.service` automatically.) Passing `--profile gl-mt3000` provisions the `ethernet,hotspot,hotspot-2ghz` path names expected by `travel/gl-mt3000/zippie.toml`.

Copy the generated client bundle
(`/var/lib/zippie-home/clients/travel-router.client.json`) to your workstation
for the travel router setup. Confirm from a phone on cellular (not home Wi-Fi)
that your home UDP port is reachable:

```bash
nc -vzu home.example.com 51820
```

## 2. Set up the travel router (GL-MT3000)

When deploying a GL-MT3000 against a bare-host home exit with
`scripts/deploy-openwrt.sh --identity ~/identity.toml`, include matching `ports`
and `home_port` in your identity file so the router targets your bare-host ports
(`51820-51823` / `51820`) instead of the `51900-51903` / `51902` defaults in
`travel/gl-mt3000/zippie.toml`:

```toml
[home]
endpoint = "home.example.com"
server_public_key = "<server-public-key>"
ports = [51820, 51821, 51822, 51823]

[policy]
home_port = 51820
```

Choose the path that matches your router's firmware:

- **Stock OpenWrt 24.10.8 (recommended clean rebuild):** Follow Steps 1 through
  5 in [docs/rebuild-from-clean-openwrt.md](rebuild-from-clean-openwrt.md) to
  flash the pinned OpenWrt 24.10.8 image, run `scripts/openwrt-first-boot.sh`,
  deploy the agent with `scripts/deploy-openwrt.sh`, import your client bundle,
  and restart the agent onto the keys.
- **Vendor GL firmware:** Follow
  [travel/gl-mt3000/README.md](../travel/gl-mt3000/README.md) to install
  packages, deploy the agent, import your client bundle, and install the
  watchdog.

If you are using a Raspberry Pi instead of a GL-MT3000, follow
[travel/rpi/README.md](../travel/rpi/README.md) to install the agent and share
`eth0` as a LAN to your laptop or a generic AP.

## 3. Enable the LAN Wi-Fi AP (stock OpenWrt 24.10.8)

Stock OpenWrt 24.10.8 ships with **both Wi-Fi radios disabled** (`disabled='1'`)
until you configure them. If you flashed clean OpenWrt, enable at least one LAN
AP interface over SSH before trying to join wirelessly:

```sh
# On the router (replace country code, SSID, and passphrase with your own values):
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
```

Check that the AP interfaces are up:

```sh
iwinfo
```

**Two-radio channel inheritance rule:** The GL-MT3000 has only two radios
(2.4 GHz and 5 GHz). A radio acting as both a Wi-Fi WAN station and a LAN AP
**forces the AP to inherit the station's channel** (see
[travel/gl-mt3000/README.md](../travel/gl-mt3000/README.md#the-radio-budget-read-this-first)).
Two Wi-Fi WANs is the ceiling on this hardware; additional WAN legs must come
from Ethernet WAN, USB tethering, or phones running the Companion app on the
router's Wi-Fi.

## 4. Connect your laptop

1. Join the travel router's LAN Wi-Fi AP (or plug your laptop into the router's
   LAN Ethernet port).
2. Confirm your laptop received a DHCP address from the router's LAN (for
   example, `192.168.1.x` on stock OpenWrt or `10.50.0.x` behind a Raspberry Pi
   `eth0` shared LAN).
3. **Do not test from home Wi-Fi as the router's only WAN.** The tunnel
   endpoint is your home public IP, so testing on home Wi-Fi hairpins and
   prevents a clean external handshake. Use a phone hotspot, cellular tether, or
   an external network for the router's WAN.

## 5. Verify bonded traffic

Run both checks to confirm your laptop is exiting at home and that the bond has
active carrying legs.

### Check the laptop's exit IP

From the laptop connected to the travel router LAN or Wi-Fi AP:

```bash
curl https://ifconfig.me
```

The returned address must match your **home public IP**, not the cellular or
hotel WAN IP.

### Check carrying legs and bond health

On the travel router (or over SSH), run `zippie status`:

```bash
ssh root@<router> 'zippie status'
```

Or open an SSH tunnel to the loopback-only status API and inspect `/api/status`:

```bash
ssh -N -L 8787:127.0.0.1:8787 root@<router>
# In another terminal on your laptop:
curl -s http://127.0.0.1:8787/api/status
```

Verify that at least one leg is up and carrying traffic in the bond (and that
multiple healthy legs are active when running in `aggregate` mode). You can also
open `http://127.0.0.1:8787/` in a browser over the same SSH tunnel to view the
status dashboard.
