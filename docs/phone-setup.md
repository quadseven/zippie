# Phone setup guide (Contributor mode)

This guide covers connecting an iOS or Android phone to a Zippie travel router
in **Contributor mode**, where the phone joins the travel router's LAN Wi-Fi
(or USB-C Ethernet) and lends its cellular uplink as a dynamic leg in the
router's bond.

> **Standalone Client mode status:** Standalone Client mode (bonding a phone's
> own Wi-Fi and cellular away from the travel router) is **not proven on any
> phone yet**. The Android app has its datapath (`#139`) and takes the phone's
> identity from a managed setting; the iPhone is `#138`. See [docs/ios-client-mode.md](ios-client-mode.md),
> [ZippieVpnService.kt](../companion-android/app/src/main/java/app/zippie/companion/ZippieVpnService.kt),
> and [ADR 0022](adr/0022-zippie-companion-client-mode.md) for current status.

## Prerequisites

- A working travel router and home exit (see
  [docs/laptop-bonding-guide.md](laptop-bonding-guide.md)).
- Zippie Companion built and installed from source on the phone (see
  [companion/README.md](../companion/README.md) for iOS source build steps or
  [companion-android/README.md](../companion-android/README.md) for Android
  source build and sideload steps).
- SSH access to the travel router.

## 1. Bind `dashboard_host` to the router LAN bridge IP

By default, `[agent]` in `/etc/zippie/zippie.toml` binds the console to
loopback (`127.0.0.1`), which phones on the router's LAN cannot reach. Do not
bind `0.0.0.0` directly on a travel router, because that exposes the
unauthenticated read endpoints (`/api/status` and the dashboard) on untrusted
hotel, airport, or cafe WAN interfaces.

Instead, find the travel router's LAN bridge IP (on OpenWrt this is `br-lan`):

```bash
ssh root@<router-lan-ip> 'uci get network.lan.ipaddr || ip -4 addr show br-lan'
```

Both apps require the HTTPS listener. The example assumes an existing certificate and key, with a certificate valid for the router LAN IP. Confirm the paths and HTTPS port before changing the configuration. The HTTP port remains separate for legacy clients.

Edit `/etc/zippie/zippie.toml` on the router and set `dashboard_host` under
`[agent]` to that LAN bridge IP (`<router-lan-ip>`):

```toml
[agent]
dashboard_host = "<router-lan-ip>"
dashboard_port = 8787
dashboard_tls_port = 8788
dashboard_tls_cert = "/etc/zippie/tls/console.crt"
dashboard_tls_key = "/etc/zippie/tls/console.key"
```

`dashboard_host` **must** be under `[agent]`; a top-level `dashboard_host` key
is ignored. Restart the agent after changing `zippie.toml` so the listener
rebinds:

```bash
ssh root@<router-lan-ip> '/etc/init.d/zippie restart || systemctl restart zippie'
```

### Keeping the listener during a router update

On first install, supply the same `[agent]` settings in the private `--identity` file alongside the home settings. Install the certificate and key on the router before deployment. Only their paths belong in the configuration. Set the bind address explicitly. Omitting it retains the agent's loopback default for this secure listener. Check that authorized management clients can still reach that address.

On subsequent deployments the installed secure console settings take precedence even with a new home identity or client bundle. Change the installed settings directly to rotate the console identity. Keep the client CA and device records together if client authentication is configured. A router without secure settings retains the legacy default and cannot take HTTPS phone announcements.

## 2. Read `<state_dir>/console_token` from the router

Console reads (`GET /api/status`) are open, while writes
(`POST /api/legs/announce`, `POST /api/legs/withdraw`) require authentication.
The agent creates `<state_dir>/console_token` with `0600` permissions when the
dashboard starts:

- GL-MT3000 (`travel/gl-mt3000/zippie.toml` sets `state_dir = "/etc/zippie/state"`):
  `/etc/zippie/state/console_token`
- Default Linux (`state_dir = "/var/lib/zippie"`):
  `/var/lib/zippie/console_token`

A router that refreshes from muster takes the token from policy instead when `app-config` sets `console.token` under `zippie.datapath`. Each refresh rewrites the file if it is missing, has the wrong mode or holds another value, so a wiped router gets the same token back. Without that key the token the agent created stays.

Read the token over SSH:

```bash
# On GL-MT3000:
ssh root@<router-lan-ip> 'cat /etc/zippie/state/console_token'

# On default Linux:
ssh root@<router-lan-ip> 'cat /var/lib/zippie/console_token'
```

> **Note on `console token pairing`:** The router's ethernet
> `console token pairing` endpoints (`POST /api/legs/pair` and
> `POST /api/legs/pair/approve`) are **router-side only today**.
> `PairingClient` in
> [PairingClient.swift](../companion/ZippieCompanionKit/Sources/ZippieCompanionKit/PairingClient.swift)
> has no app UI caller, and `companion-android` has no pairing client. Pasting
> `<state_dir>/console_token` into the app is the working setup path today.

## 3. Configure the Companion app on your phone

Join the travel router's LAN Wi-Fi AP (or attach via USB-C Ethernet) so the
phone can reach `https://<router-lan-ip>:8788`.

For a self-signed P-256 certificate, get the Base64 SHA-256 digest of the certificate’s SubjectPublicKeyInfo from the trusted deployment record. Enter it in **LAN SPKI pin** on iOS or provision `consoleSpkiSha256` through Android managed configuration alongside `consoleLanHost`. Without a pin the device must trust the certificate. Use the HTTPS port configured above. The optional tailnet setting (`consoleUrl` on Android) takes a full HTTPS status URL and uses platform trust.

### iOS

Open **Relay** on the router’s Wi-Fi. Under **Pair this phone**, scan the administrator’s setup code or enter **Router console** (`<router-lan-ip>:8788`), the LAN pin, home host and ports by hand. Check the address and pin against the trusted setup record. The optional remote status URL can stay blank.

Paste the separate **Router write token** from the previous section and tap **Pair and start**. Allow local network access, cellular data and the tunnel when prompted. The phone stores the token in Keychain before the tunnel takes its settings. It renews its 45-second lease every 15 seconds. The code alone never authorizes a write. A different console or pin requires a fresh token entry.

The names under **Router wifi** are optional. Without them, iOS starts the relay where the router's console answers. It asks a pinned console over plain HTTP on the default `dashboard_port`, 8787, so keep that port and leave `/api/status` open on it. If you enter names, enter every name the router broadcasts, exactly: the relay then stops on any other wifi. The administrator may include them as `routerSSIDs` in the version 1 setup code. The note under **Router wifi** shows what the system has armed. For a field check, leave and rejoin the router's wifi without opening the app, then confirm renewed announcements and increasing traffic in both directions. **Stop relaying** switches the automatic start off until the next start by hand. See [when the relay starts and stops by itself](../companion/README.md#when-the-relay-starts-and-stops-by-itself).

On an older build, open the **Status** tab and tap the **Diagnostics** stethoscope ([BondScreen.swift](../companion/ZippieCompanionApp/Design/BondScreen.swift) and [DiagnosticsScreen.swift](../companion/ZippieCompanionApp/Design/DiagnosticsScreen.swift)). Use **Write token** and **Store token**, then save the router console in **Relay** and start.

### Android

1. Open **Zippie Companion** and grant the notification permission when asked
   so the foreground relay notification stays visible.
2. Switch to the **Relay** tab
   ([MainActivity.kt](../companion-android/app/src/main/java/app/zippie/companion/MainActivity.kt)).
3. Under **Endpoint settings** in **This phone**, enter **Home host**, **Home
   port**, and **Router console (host:port)** (`<router-lan-ip>:8788`, private
   IP literal or `localhost` only), then tap **Save endpoint settings**. (On
   MDM-managed handsets, fields controlled by `app_restrictions` show as
   **Controlled by MDM** and take precedence over local values.)
4. Below **Endpoint settings**, paste the value of `<state_dir>/console_token`
   into **Console write token** and tap **Save the token**. The token is never
   read back onto the screen and never logged; saving an empty field clears it.
5. Tap **Start contributing**. Without a stored token the app relays locally
   without announcing, so the router will not add it as a leg until the token
   is saved.

### A phone that roams

A phone on another carrier's network is not used, because its data there may cost extra or be limited.

**Android** does this by itself. The app reads what Android says of the cellular network (`NET_CAPABILITY_NOT_ROAMING`). The moment the phone starts to roam it carries nothing more for the bond, takes its leg away and says so on the **Relay** screen; when the roaming ends it comes back by itself. **Relay while roaming** on that screen allows it by hand and is off by default. Each announcement carries `roaming` and, when the switch is on, `roaming_allowed`. A router with this version refuses a leg that says it roams without that permission, so it is no reserve either. Two limits: the app looks up the home host once on every cellular network it gets, also a roaming one, and it believes Android, whose word comes from the carrier.

**The iPhone cannot do this.** Apple gives an app no way to know: [`NWPath`](https://developer.apple.com/documentation/network/nwpath) and [`CTTelephonyNetworkInfo`](https://developer.apple.com/documentation/coretelephony/cttelephonynetworkinfo) have nothing about roaming, and `CTCarrier`, which describes the home carrier, is [deprecated with no replacement](https://developer.apple.com/forums/thread/714876). Before a trip, switch off **Data Roaming** for the line in the iPhone's cellular settings, or stop the relay by hand.

To take any leg out by hand, set `enabled` to `false` for it in the router's console. The router then drops the link, and with it the keepalives.

## 4. Verify leg announcement and carrying state

Check `/api/status` on the router LAN address (or run `zippie status` over SSH):

```bash
curl --cacert console.crt -s https://<router-lan-ip>:8788/api/status
```

Or on the router:

```bash
ssh root@<router-lan-ip> 'zippie status'
```

Confirm:

- The phone appears as a dynamic leg (no static `[[paths]]` entry in
  `zippie.toml` is needed; static entries for phones block dynamic
  announcements).
- Announcing is working when the router logs `leg announced name=...` and the
  leg stays present across the 15-second announce cadence (45-second lease).
- Carrying is working when the leg reports `in_bond: true`,
  `effective_weight > 0`, and increasing `link_tx_bytes` / `link_rx_bytes`
  counters (in packet mode). Announcing alone proves registration; rising byte
  counters prove the phone is carrying traffic.

## 5. Optional: per-device mTLS certificates

To replace the shared `<state_dir>/console_token` bearer secret with
home-issued per-device HTTPS client certificates on the router console, follow
the [router console device authorization](architecture.md#router-console-device-authorization)
guide in `docs/architecture.md`. That guide includes runnable OpenSSL commands
for creating the home CA, router TLS certificate, phone client certificates,
and DER SHA-256 fingerprints, along with current mobile app support boundaries.
