# Hardware guide (your kit)

## Recommended travel topology

Primary setup (GL-MT3000 does double duty as both bond client and LAN Wi-Fi AP):

```
[Starlink dish/router]    --WAN/Wi-Fi--> \
[T-Mobile phone hotspot]  --Wi-Fi------> +--> [ GL-MT3000 (Zippie agent + LAN AP) ] --LAN/Wi-Fi--> laptops/phones
[Verizon phone hotspot]   --Wi-Fi------> /
```

Alternative high-throughput or 3+ Wi-Fi WAN setup (Raspberry Pi 5 bond client with direct Ethernet or a generic AP on `eth0`):

```
[Starlink / phone hotspots] --Wi-Fi/USB--> [ Raspberry Pi 5 (Zippie agent) ] --eth0 LAN--> laptop or generic AP
```

See [laptop-bonding-guide.md](laptop-bonding-guide.md) for the end-to-end laptop connection flow.

### GL.iNet GL-MT3000 (Beryl AX — primary travel router)

- Pocketable, Wi-Fi 6, dual-duty bond client and LAN Wi-Fi AP
- Multi-WAN via Ethernet WAN, USB tether, Companion phone relays, and up to two Wi-Fi stations (see the two-radio channel inheritance rule in `travel/gl-mt3000/README.md`)
- Run Zippie agent via OpenWrt packages / scripts in `travel/gl-mt3000/` or clean OpenWrt 24.10.8 in `docs/rebuild-from-clean-openwrt.md`
- If CPU-bound on WireGuard at high rates, prefer Pi 5 for the bond and use MT3000 as AP only

### Raspberry Pi 5 (alternative high-throughput client)

- Pi 5 8GB + official PSU + good SD or NVMe
- Onboard Wi-Fi for one path (e.g. Starlink)
- USB Wi-Fi adapters for T-Mobile + Verizon hotspots (prefer chipsets with good Linux AP/client support: MT76, ATH9K/10K, RTL8821/8832 — avoid flaky RTL8152-class Wi-Fi)
- Optional: USB Ethernet for a wired modem/hotspot
- Share `eth0` (`10.50.0.1/24`) directly to a laptop or to a generic AP (see `travel/rpi/README.md`)

### UniFi UTR (retired)

- **Retired:** The UniFi UTR was dropped as a travel target because it cannot emit 2.4 GHz and 5 GHz simultaneously (see `travel/gl-mt3000/README.md` and `travel/unifi-utr/README.md`).
- Do not buy or configure a UniFi UTR for new setups. Use the GL-MT3000 built-in LAN/Wi-Fi AP, or connect laptops directly to a Raspberry Pi `eth0` LAN / generic AP.

## Home

| Piece | Recommendation |
|---|---|
| Bond server | Mini PC / NUC / Pi 5 with Ethernet to UniFi LAN |
| NIC | 2.5G if you want headroom toward a multi-gigabit uplink |
| Gateway | Port-forward UDP 51820–51823 → bond server |
| DDNS | UniFi DDNS or `cloudflared` / Route53 / DuckDNS to track the home public IP |

## Cabling tips

- Starlink router in bypass/bypass-ish if you want less NAT hairpin; not required for Zippie
- Keep phone hotspots on **AC power** while traveling (hotspot sleep kills paths)
- Name phone hotspots stably (`PHONE-TMO`, `PHONE-VZ`) so configs never churn

## Powering phone legs

A phone contributing its cellular runs the modem hot, continuously, with the
screen off. It must be on mains or a battery station, and **not on the
router's USB port**.

The MT3000 has one USB port, and at USB 3.0's 900 mA / 5 V it can supply about
**4.5 W**. That slows a relaying phone's drain; it does not beat it. Powering
phones from the router also serialises them behind a single connector and, for
Android, requires toggling USB tethering by hand every time - the tethering API
is `TETHER_PRIVILEGED`, so no app can enable it.

So phones join over **wifi** and charge from their own supply. What the cable
needs, given it carries power only:

- **USB-C to USB-C, 3A rated.** A Pixel 6a peaks near 18 W and a Pixel 7/8 near
  30 W, so 3A/60 W has large margin. An e-marker chip is only required above
  3A (5A/100 W) and buys nothing here.
- **Short.** 0.5-1 m. Resistance, not the printed wattage, is what determines
  charge rate and how much of the power is dissipated as heat in a hot vehicle.
  A short cheap cable beats a long thin "100 W" one for this job.
- **Both CC lines wired.** Without them PD never negotiates and the phone
  trickles at 5 V / 0.5 A.
- For **A-to-C** cables only: the pull-up must be **56k**. 10k or 22k is the
  known-dangerous defect - bin those rather than test them twice.

A cable claiming 100 W with no e-marker is mislabelled; it will run at 3A or
misbehave. Buy one spec of short C-to-C in quantity, so a phone charging badly
is diagnosable as the phone or the port rather than the cable.
