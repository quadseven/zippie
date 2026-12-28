# Zippie Companion for iOS

Contributor mode works on a travel router's LAN today (see
[docs/phone-setup.md](../docs/phone-setup.md) for the end-to-end phone setup
guide). Standalone Client mode is **planned and not runnable yet** (blocked on
`#31`, `#138`, and `#2246`; see [docs/ios-client-mode.md](../docs/ios-client-mode.md)
and [PRODUCT.md](PRODUCT.md)).

If you only need a cellular phone leg right away without installing or building
an iOS app, connect your phone to the travel router via Wi-Fi hotspot or USB
tethering (`RNDIS/NCM`) using [travel/gl-mt3000/README.md](../travel/gl-mt3000/README.md).

## Console setup

On first use, **Relay** opens **Pair this phone**. Enter the private LAN address and HTTPS port. For a self-signed P-256 listener, also enter its Base64 SHA-256 SPKI pin. The optional remote field accepts a full HTTPS status URL.

On devices with camera scanning support, **Scan router QR code** fills the form from a version 1 JSON object with `consoleLanHost`, `consoleSpkiSha256`, `homeHost`, numeric `homePort` and `listenPort`, optional `consoleUrl`, and optional `routerSSIDs` (an array of the router's wifi names). Review the addresses, pin and wifi names, or enter the names by hand. **Pair and start** saves the separate write token in Keychain and starts the relay. The code contains no credential. See the [phone setup guide](../docs/phone-setup.md) for manual setup and verification.

## When the relay starts and stops by itself

Wifi names are optional. The app cannot read the name of the current wifi, because that needs an entitlement it does not have, so a saved name is one that somebody entered or scanned.

| | Starts | Stops |
|---|---|---|
| Wifi names saved | On a wifi with a saved name, and where the router's console answers | On any other wifi, and on cellular |
| No names saved | Where the router's console answers | After 10 minutes in which the console has not answered the relay |

- iOS asks the console itself, with its own certificate trust. A console with a self-signed certificate is trusted only by this app's pin, so iOS asks it over plain HTTP instead: `http://<console address>:8787/api/status`. The router must keep answering that path on that port, with 200 and no credential. The answer only says that something like the router is here. The announce, the token and every console call use the pinned HTTPS connection.
- **Stop relaying** in the app switches the automatic start off until the next start by hand.
- Each time the app opens, and now and then in the background, it repairs a VPN profile that is disabled, not armed or has out-of-date rules. It leaves the profile alone after a stop by the owner, in the app or in iOS Settings, and while another VPN is up. iOS keeps the old rules until the new build has run once.
- If the relay ends itself while the phone stays on the router's network, for example because the router's agent was down for more than 10 minutes, iOS may not ask again until the network changes. The app starts it when it is open, or in a background refresh, and the console answers on its LAN address.
- A relay that stops tells the router why, in the fixed words of [docs/leg-report/schema.json](../docs/leg-report/schema.json). The app does the same when it finds the relay down at the router and cannot or must not start it. A phone that is not paired, or is refused local network access, cannot send a reason.

## Building and installing from source

Operator TestFlight builds are private. External users build and install the
iOS Companion app from source with their own Apple Developer Team ID and bundle
prefix.

### Prerequisites

- macOS with full **Xcode** installed (Command Line Tools alone do not include
  `xcodebuild`, `XCTest`, or the iOS SDK; confirm with `xcode-select -p` and
  `xcodebuild -version`).
- **Go** matching the version in `travel/datapath-go/mobile/go.mod`.
- **XcodeGen** (`brew install xcodegen`).
- **gomobile** and **gobind** (installed automatically at the pinned module
  version by `companion/scripts/setup-gomobile.sh`).
- An **Apple Developer Program** account with a Team ID.

### Required Apple Developer capabilities

Three targets ship together and share one App Group:

| Target | Bundle ID | Required capabilities |
|---|---|---|
| `ZippieCompanion` | `<prefix>.companion` | `Network Extensions` (`packet-tunnel-provider`, `dns-settings`), `App Groups` |
| `ZippieCompanionTunnel` | `<prefix>.companion.tunnel` | `Network Extensions` (`packet-tunnel-provider`), `App Groups` |
| `ZippieCompanionWidgetExtension` | `<prefix>.companion.widget` | `App Groups` |

Notes:
- `Network Extensions` (`packet-tunnel-provider` and `dns-settings`) is
  self-serve in the Apple Developer portal on a paid account, but free personal
  teams cannot sign `NEPacketTunnelProvider` extensions.
- Register the App Group `group.<prefix>.companion` and enable it on all three
  App IDs. The `Debug` build configuration uses `Automatic` signing so Xcode
  can manage development provisioning profiles once your Team ID and bundle
  prefix are configured.

### 1. Configure local signing and bundle identifiers

Copy the gitignored local override file and fill in your own Team ID and
reverse-DNS bundle prefix. You do not need to edit `project.yml`,
`.entitlements`, or Swift source files:

```bash
cp companion/Local.xcconfig.example companion/Local.xcconfig
```

Edit `companion/Local.xcconfig`:

```xcconfig
DEVELOPMENT_TEAM = YOUR_APPLE_TEAM_ID
ZIPPIE_BUNDLE_ID_PREFIX = com.example
```

`companion/Base.xcconfig` includes `Local.xcconfig` optionally (`#include?`)
for all three targets. Setting `ZIPPIE_BUNDLE_ID_PREFIX` automatically derives:
- `ZIPPIE_APP_BUNDLE_ID = $(ZIPPIE_BUNDLE_ID_PREFIX).companion`
- `ZIPPIE_APP_GROUP_ID = group.$(ZIPPIE_APP_BUNDLE_ID)`
- Tunnel bundle ID `$(ZIPPIE_APP_BUNDLE_ID).tunnel`
- Widget bundle ID `$(ZIPPIE_APP_BUNDLE_ID).widget`

These build settings flow into `PRODUCT_BUNDLE_IDENTIFIER`, all three
`.entitlements` files, and all three `Info.plist` files (`ZippieAppGroupIdentifier`
and `ZippieTunnelBundleIdentifier`), which `RelayConfiguration` reads at
runtime. Override `ZIPPIE_APP_GROUP_ID` explicitly in `Local.xcconfig` only if
you use a custom App Group name.

### 2. Build the Go datapath framework

From the repository root, install the pinned `gomobile` / `gobind` tools and
bind `Frameworks/Zippie.xcframework` (gitignored):

```bash
source companion/scripts/setup-gomobile.sh
companion/scripts/build-datapath-framework.sh
```

`setup-gomobile.sh` falls back to `mktemp -d` when `RUNNER_TEMP` is unset, so
no CI environment variables are required locally.

### 3. Generate the Xcode project

`ZippieCompanion.xcodeproj` is generated from `companion/project.yml` and
gitignored:

```bash
cd companion
xcodegen generate
```

### 4. Build and install on your iPhone

Open the generated project in Xcode:

```bash
open ZippieCompanion.xcodeproj
```

Select the `ZippieCompanion` scheme, choose your connected iPhone, and press
**Run** (the `Debug` configuration uses `Automatic` signing with your
`DEVELOPMENT_TEAM` from `Local.xcconfig`).

To verify an unsigned simulator build from the command line:

```bash
xcodebuild -project ZippieCompanion.xcodeproj \
  -scheme ZippieCompanion \
  -destination 'generic/platform=iOS Simulator' \
  CODE_SIGNING_ALLOWED=NO build
```

To run the Swift package unit tests (no Xcode project or signing required):

```bash
cd ZippieCompanionKit
swift test
```

To run the model tests, which drive the kit with generated, overlapping calls
(Swift 6 and Node required):

```bash
scripts/test-models.sh
```

A failure prints a token. `scripts/test-models.sh --test NAME --replay TOKEN` runs that
one failure again, and `scripts/test-models.sh --test NAME --plant-bug` shows that the test can
fail.

### 5. Configure Contributor mode on the phone

Once installed, follow [docs/phone-setup.md](../docs/phone-setup.md) to bind
`dashboard_host` on the travel router, read `<state_dir>/console_token`
(`/etc/zippie/state/console_token` on GL-MT3000 or
`/var/lib/zippie/console_token` on default Linux), tap the **Diagnostics**
stethoscope button on the **Status** tab to store the token, and configure
**Router console**, home host, and ports and start the relay from the **Relay**
tab.

## Operator TestFlight releases

Operator builds are distributed via private internal TestFlight using
`.github/workflows/app.companion-ios.testflight.yml`. The daily check at
09:07 UTC releases changes since the last delivery. A manual run from `main`
can release immediately. How it gets onto the phone, and how to see
which build a phone runs: [docs/iphone-delivery.md](../docs/iphone-delivery.md).
That workflow runs without `Local.xcconfig`, substitutes `__APPLE_TEAM_ID__` in
`project.yml` and `ci/ExportOptions.plist`, and builds the `Release`
configuration with manual `Apple Distribution` signing and operator provisioning
profiles.
