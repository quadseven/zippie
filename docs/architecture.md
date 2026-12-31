# Architecture

This file is the operational setup reference (datapath comparison, control-plane
setup, home server requirements, and router console device authorization). For
the canonical system design reference (wire format, reassembly, NACK recovery,
and self-healing design), see [ARCHITECTURE.md](../ARCHITECTURE.md).

## Goal

Always-on internet while traveling by bonding:

- Starlink Wi-Fi
- T-Mobile hotspot
- Verizon hotspot

...into encrypted tunnels that **exit at home on your own residential uplink**.

Multipath bonding, owned by you:

- no per-router license
- exit IP is your home (or whatever you NAT to)
- the full rate of your home uplink as the ceiling on the server side

## Two datapaths, and which one is running

Zippie has TWO datapaths and the difference reaches almost every section below,
so read this first.

- **Route mode** (`datapath = "route"`) is the code default
  (`zippie/models.py`, `Datapath.ROUTE`). One WireGuard tunnel per leg
  (`pb0`, `pb1`, ...), and the kernel splits traffic across them with weighted
  ECMP nexthops. A single TCP flow is pinned to one leg by hash.
- **Packet mode** (`datapath = "packet"`) is what the live travel router runs
  (`travel/gl-mt3000/zippie.toml`). ONE tunnel, `pbz0`, over a transport that
  sprays individual packets across the legs by weighted round-robin and
  reassembles at home. No per-leg tunnels exist at all.

Packet mode did not delete route mode: both ship, both are tested, and the
example config (`configs/examples/zippie.toml`) still starts you in route mode.
The sections below say which mode they describe wherever it matters.

## Data path (route mode)

```
App on laptop
    |
    v
Travel router LAN / Wi-Fi AP (GL-MT3000, or Pi eth0 + generic AP)
    |
    v
Zippie client (GL-MT3000 or Pi)
    |         |          |
    | WG0     | WG1      | WG2
    v         v          v
 Starlink   T-Mobile   Verizon
    \         |         /
     \        |        /
      v       v       v
   Internet (various last miles)
              |
              v
     Home public IP (DDNS)
     UDP 51820-51823
              |
              v
     zippie-home (pb-home0)
     WireGuard decrypt + NAT
              |
              v
      Residential WAN uplink
              |
              v
          Public Internet
```

## Data path (packet mode)

The legs stop being tunnels and become transport links under ONE tunnel. Every
leg sprays to the SAME home port - leaving them on per-leg ports sends most of
the traffic to the wg server, which discards it as malformed, and the loss is
silent (`zippie/models.py`, `home_port`).

```
App on laptop
    |
    v
Zippie client - ONE tunnel: pbz0
    |         |          |
    |  transport links, per-packet weighted round-robin (+ optional duplication)
    v         v          v
 Starlink   T-Mobile   Verizon
    \         |         /
     \        |        /
      v       v       v
   Internet (various last miles)
              |
              v
     Home public IP (DDNS)
     ONE UDP port (`home_port`)
              |
              v
     zippie-home: reassemble, then
     WireGuard decrypt + NAT
              |
              v
          Public Internet
```

## Control plane (travel agent)

Every `probe_interval_ms` the agent runs one loop. The default is 500ms; the
live travel router uses 1000ms and backs off to 2000ms when idle.

1. **Joins SSIDs** configured in `zippie.toml`, via NetworkManager (`nmcli`) or
   OpenWrt UCI, whichever the device has. The recommended GL-MT3000 runs
   OpenWrt and has no NetworkManager.
2. **Matches** each logical path to a live interface with IPv4. An interface
   claimed by one path is excluded from every other.
3. **Ensures** tunnels:
   - route mode: one WireGuard interface per path (`pb0`, `pb1`, ...), `Table = off`
   - packet mode: exactly ONE interface, `pbz0`, and no per-leg tunnels
4. **Pins** a `/32` host route for the home endpoint, so tunnel UDP really
   leaves the intended WAN. Route mode pins one per path; packet mode pins one,
   via the highest-weight carrying leg, to stop the endpoint recursing into
   `pbz0`.
5. **Probes** latency/loss per path - ICMP through per-leg tunnels in route
   mode, transport keepalives in packet mode.
6. **Classifies** paths: `probing` / `up` / `degraded` / `down`.
7. **Installs** the default route:
   - route mode, `prefer` (the default) or its alias `failover`: ONE path,
     ranked by state, then budget, then cost class, then priority, then RTT,
     with sticky hysteresis so it does not flap
   - route mode, `aggregate` or `redundant`: weighted multipath nexthops across
     the healthy paths in the active tier
   - packet mode: ONE nexthop (`default dev pbz0`, weight 1), installed only
     once the tunnel is actually delivering payloads. `[policy] mode` is not
     consulted - the weighting moved down into the transport, which spreads
     traffic per packet.

Packet duplication is real and ships, but it is a packet-mode classifier
decision (`duplicate_enabled`, on by default), not the `redundant` mode.

## Why WireGuard multipath (not only MPTCP)?

| Concern | WireGuard multipath (Zippie) | MPTCP (OpenMPTCProuter) |
|---|---|---|
| Single TCP flow aggregation | Route mode: no (one flow pinned by hash). Packet mode: yes in principle - per-packet spray, reassembled at home | Yes |
| Many flows / browsing / calls | Excellent | Excellent |
| Failover speed | Sub-second with probes | Sub-second |
| Operational complexity | Low | Higher (custom kernel/images) |
| Works on stock Pi OS | Yes | OMR image preferred |
| GL-MT3000 | Yes (stock WireGuard) | Needs custom OpenWrt build |

**Practical recommendation**

1. Run **Zippie** as your daily driver for reliability + multi-flow throughput.
2. Add **OpenMPTCProuter** if you need more single-stream throughput than packet mode delivers in practice. Packet mode CAN aggregate a single flow; the reason to reach for OMR is the measured ceiling, not an architectural inability - see [state-of-play.md](state-of-play.md) for current numbers. See [openmptcprouter.md](openmptcprouter.md).

## Home server requirements

- Always-on host on the home LAN (NUC, mini PC, Pi 5, VM)
- Ability to port-forward UDP from the home gateway to that host
- Prefer a host with a **2.5G** NIC if you want to approach multi-gigabit rates
- Public endpoint: static IP or Dynamic DNS (`home.example.com`)

Throughput ceiling:

```
bonded_speed ~= min( sum(travel_WAN_rates), home_WAN_rate, server_NIC, CPU )
```

With Starlink (~50-200 Mbps typical) + two phone hotspots, you are almost always limited by **travel WANs**, not the home uplink.

## LAN / "be at home remotely"

Two complementary layers:

1. **Internet exit via home** - Zippie full-tunnel (`AllowedIPs = 0.0.0.0/0`).
2. **LAN presence** - the travel router's LAN Ethernet or Wi-Fi AP (GL-MT3000 primary, or Pi `eth0` with direct Ethernet / generic AP):
   - optional site-to-site WireGuard from the travel router into the home gateway for printer/NAS/LAN access
   - historical note: a separate UniFi UTR was previously used behind the bond client; that hardware is retired (see [../travel/unifi-utr/README.md](../travel/unifi-utr/README.md)).

## Security model

- WireGuard Noise protocol; only provisioned peer keys accepted
- Client private keys only on the travel device (`/etc/zippie/keys.json`, mode 0600)
- Home stores client **public** keys only (in `server.json` / wg conf)
- Dashboard binds to `127.0.0.1` in code and in the example config, which
  explicitly warns against `0.0.0.0`. The live travel router does bind
  `0.0.0.0`, behind a reverse proxy on the travel LAN - never a public WAN
- Console reads are open. Writes accept a home-authorized client certificate
  on the HTTPS listener or the legacy token in `state_dir/console_token` from
  clients that omit a certificate.

### Router console device authorization

Why it works this way, and what is still open, is in
[phone-identity.md](phone-identity.md).

Home issues the phone certificates and owns the authorization records. Use an
authenticated router administration channel, such as SSH with the router host
key verified, to install the home CA's PEM bundle and the records on the router.
Keep both on persistent storage in directories writable only by the operator
or root. On OpenWrt, `/etc/zippie` survives reboots. The router needs the CA
bundle and the records. Each phone keeps its own private key.

Enable the HTTPS listener and set `dashboard_client_ca` and
`dashboard_device_records` under `[agent]`. The example config shows the five
settings. Restart the agent after changing the settings or the CA bundle.
Clients using certificates must connect directly to the agent's HTTPS listener
or through TLS passthrough so the agent verifies the client itself.

#### Generating the CA, router certificate, and phone certificate

Run these commands on your home admin machine (keep `phone-ca.key` off the
travel router). Replace `ROUTER_LAN_IP` with your travel router's LAN bridge IP
(`192.0.2.1` below is an RFC 5737 documentation address):

```bash
mkdir -p zippie-tls && cd zippie-tls
ROUTER_LAN_IP="192.0.2.1"

# 1. Create the home CA (EC P-256)
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout phone-ca.key -out phone-ca.pem -days 3650 \
  -subj "/CN=Zippie Home Phone CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

# 2. Generate the router console TLS certificate (serverAuth + SAN IP)
cat > server.ext <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectAltName=IP:${ROUTER_LAN_IP}
EOF

openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout console.key -out console.csr \
  -subj "/CN=zippie-travel-console"

openssl x509 -req -in console.csr -CA phone-ca.pem -CAkey phone-ca.key \
  -CAcreateserial -out console.crt -days 825 -extfile server.ext

# 3. Issue a phone client certificate (clientAuth)
cat > client.ext <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
EOF

openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout phone.key -out phone.csr \
  -subj "/CN=example-phone"

openssl x509 -req -in phone.csr -CA phone-ca.pem -CAkey phone-ca.key \
  -CAcreateserial -out phone.crt -days 825 -extfile client.ext

# 4. Extract the lowercase DER SHA-256 fingerprint for authorized-devices.json
openssl x509 -in phone.crt -outform DER | openssl dgst -sha256 | awk '{print $NF}'
```

Copy `phone-ca.pem`, `console.crt`, and `console.key` (mode `0600`) to
`/etc/zippie/tls/` on the travel router, and install `authorized-devices.json`
under `/etc/zippie/state/`. Never copy `phone-ca.key` or `phone.key` to the
travel router.

Home supplies a versioned JSON snapshot of its phone records.

```json
{
  "version": 1,
  "devices": [
    {
      "device_id": "example-phone",
      "fingerprint_sha256": "<lowercase SHA-256 of the DER client certificate>",
      "status": "active",
      "migration_status": "not_migrated"
    }
  ]
}
```

Use a unique stable `device_id` of 1-128 ASCII letters, digits, dots, underscores,
or hyphens, starting with a letter or digit. Use `active` or `revoked` for
`status` and `not_migrated` or `migrated` for `migration_status`. A phone awaiting
a certificate can have a record without a fingerprint. Compute the fingerprint
with `openssl x509 -in phone.crt -outform DER | openssl dgst -sha256` and use just
the lowercase digest. For certificate replacement, keep the device ID and
update its fingerprint. Publish updates by staging the complete snapshot in the
same directory, then renaming it over the configured file. The agent reads the
current snapshot on each certificate-backed write, so updates take effect
without restarting it. A presented certificate must pass TLS verification and
match exactly one active record with a unique device ID. An unauthorized
certificate cannot fall back to a bearer token on that request.

#### Verifying certificate authorization on the router

Before completing #344, verify the expected fingerprint and ID on the router.
With the phone's certificate and no bearer header, send a test write over HTTPS
and confirm HTTP 200 and `by=device:<device_id>` in the agent log:

```bash
# Active client cert write (expect HTTP 200)
curl -i --cacert phone-ca.pem --cert phone.crt --key phone.key \
  -H 'Content-Type: application/json' \
  -d '{"name":"example-phone","host":"192.0.2.2","port":51999}' \
  "https://${ROUTER_LAN_IP}:8788/api/legs/announce"

# Open status read with no client cert (expect HTTP 200)
curl -i --cacert phone-ca.pem "https://${ROUTER_LAN_IP}:8788/api/status"
```

Change the test record to `revoked` in the home snapshot and install the update
by atomic rename. Confirm a write with that certificate gets HTTP 403, a second
active certificate still gets HTTP 200, and `/api/status` returns HTTP 200 with
no certificate. Repeat after an agent restart. Home can mark a verified phone
`migrated`; migration status tracks rollout progress independently of the
authorization status.

#### Current mobile app support boundaries

- **Router side (implemented):** The travel agent's HTTPS mTLS listener,
  `dashboard_client_ca` verification, and `authorized-devices.json` fingerprint
  and revocation checks are implemented and tested in `travel/bond-agent`.
- **iOS and Android Companion apps (not wired yet):** Neither mobile app
  currently ships client-certificate presentation UI or automated
  `client home enrollment`. Today, both iOS and Android Companion apps
  authenticate writes with the shared `<state_dir>/console_token` bearer token
  (see [docs/phone-setup.md](phone-setup.md)).
- **Shared bearer fallback:** The shared bearer path, including plain HTTP,
  stays available to clients that omit a certificate. Revocation blocks writes
  that present the revoked phone's certificate. Anyone who still has the shared
  bearer can use the legacy path. The local bearer rollback and its field
  verification are tracked by #344.

## Failure modes

| Event | Behavior |
|---|---|
| Starlink rain fade | Path degrades/down; weight shifts to cellular |
| Phone hotspot sleep | Path down; others carry traffic |
| Hotel captive portal | Path has L2/L3 but probe fails -> down until portal cleared |
| Home IP change | DDNS update; clients reconnect via keepalive |
| All travel WANs dead | Hard down (nothing to bond) |
| All bonded tunnels down, a WAN still alive | Default `on_all_paths_down = "degrade"`: the bonded route is withdrawn, so the internet still works but exits at the carrier, OUTSIDE the tunnel. `killswitch` does NOT block this today - it only withdraws the route; a real kill switch needs a firewall rule |
| Home power loss | Hard down until home returns (consider a tiny cloud VPS failover later) |
