# Zippie Companion for Android

Contributor mode works on a travel router's LAN today (see
[docs/phone-setup.md](../docs/phone-setup.md) for the single end-to-end phone
setup guide). **Verified on hardware (Pixel 6a):** builds `0.1.0-157-735a31b`
(installed 2026-08-23; proven announcing, carrying traffic, and recovering
across unattended cold boots on 2026-09-01) and `195` (upgraded in place over
157 on 2026-09-03 with `DataBudget` counters preserved and
`MY_PACKAGE_REPLACED` auto-restart observed — see "The upgrade path" and
"Getting a build onto the handsets" below). Standalone Client mode is **built
and not proven on any phone yet** (`#139`, the iPhone `#138`); see "CLIENT"
below, `ZippieVpnService.kt` and
[docs/ios-client-mode.md](../docs/ios-client-mode.md).

If you only need a cellular phone leg right away without building or installing
an app, connect your phone to the travel router via Wi-Fi hotspot or USB
tethering (`RNDIS/NCM`) using
[travel/gl-mt3000/README.md](../travel/gl-mt3000/README.md).

## Building and installing from source

Operator releases are distributed privately through managed Google Play.
External users build and sideload the debug APK from source.

### Prerequisites

- **JDK 17** (or JDK 21; AGP 8.11.1 and Gradle 8.13 via the checked-in `./gradlew`
  wrapper).
- **Android SDK** with platform 36 (`compileSdk = 36`, `targetSdk = 36`) and
  build-tools 36, plus `adb`.
- **Android NDK `26.3.11579264`** installed under `$ANDROID_HOME/ndk/26.3.11579264`.
- **Go** matching `travel/datapath-go/mobile/go.mod` (`scripts/bind-datapath-aar.sh`
  installs the pinned `gomobile` / `gobind` tools automatically).

### 1. Point the build at your Android SDK

Export `ANDROID_HOME` (and `JAVA_HOME` if your default JDK is not 17), and
create `companion-android/local.properties` (gitignored):

```properties
sdk.dir=/path/to/your/Android/Sdk
```

### 2. Configure the HTTPS console

Set `consoleLanHost` to `<router-lan-ip>:<https-port>` through managed configuration or enter the address in Relay. Leave it empty to disable LAN polling. For a self-signed listener, provision `consoleSpkiSha256` with the Base64 SHA-256 digest of the certificate's SubjectPublicKeyInfo. The certificate must cover the LAN IP. Without a pin the platform must trust the certificate.

The optional `consoleUrl` is the full HTTPS status URL over the tailnet. It uses platform trust. An HTTP-only deployment needs a TLS listener before upgrading.

### 3. Bind the Go datapath library

From `companion-android/`, build the gitignored gomobile `.aar` into
`app/libs/zippie.aar` (required to compile `GoPeerCrypto.kt`):

```bash
cd companion-android
bash scripts/bind-datapath-aar.sh
```

By default this binds ARM targets (`android/arm64,android/arm`), matching
`defaultConfig.ndk.abiFilters` in `app/build.gradle.kts`. To build for another
ABI—for example, a local `x86_64` emulator—set `ZIPPIE_ANDROID_TARGETS` to a
comma-separated list from `android`, `android/arm`, `android/arm64`,
`android/386`, `android/amd64` for both the bind and Gradle commands (for
example, `ZIPPIE_ANDROID_TARGETS=android/amd64 bash scripts/bind-datapath-aar.sh`
and `ZIPPIE_ANDROID_TARGETS=android/amd64 ./gradlew assembleDebug`).

### 4. Build and test the debug APK

```bash
./gradlew assembleDebug
./gradlew testDebugUnitTest
```

### 5. Install on your phone

```bash
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

On the phone, grant the notification permission when asked (so the foreground
relay notification stays visible), open the **Relay** tab, enter **Home host**,
**Home port**, and **Router console (host:port)** (`<router-lan-ip>:<https-port>`), and
follow [docs/phone-setup.md](../docs/phone-setup.md) to configure
`<state_dir>/console_token`.

## What it does

**CONTRIBUTE (`RelayService`)** - on the router's own network, lend this phone's
cellular to the bond. A foreground service, because Android stops background
network access minutes after the screen goes off and a relay that dies in a
pocket is a leg the bond counts on and does not have.

**ANNOUNCE (`LegAnnouncer`)** - tell the router this phone is a leg, and keep
saying so. Without it the relay carries perfectly and is invisible to the bond,
which is indistinguishable from a broken relay when you are looking at the leg
list. See "Announcing" below.

**STATUS (`StatusScreen`)** - the whole bond, read from the router console. This
is the part that ships working today.

**CLIENT (`ZippieVpnService`)** - **built, not yet tried on a phone** (`#139`).
The service hands the descriptor of its tunnel to the Go core
(`AttachTunnel` in `travel/datapath-go/mobile/tunnel.go`) and gives it one leg
on wifi and one on cellular. `ClientTunnel.kt` holds the order of things and
its test runs without a phone.

- It starts only with an identity: the managed setting `clientMode`, a JSON
  object with `client_id`, `key_hex`, `host`, `port`,
  `address` and `dns` (a list of name servers that home reaches). Home must
  know the same client. The app cannot make a key of its own yet, as the iPhone
  does.
- It captures all of the phone's traffic. While home does not answer, the phone
  has no internet; the iPhone releases its routes then, this app does not yet.
- Each leg's socket is kept out of the VPN with `protect` and tied to its
  network with `Network.bindSocket`. Android has no interface names to give the
  core, so the core asks the app (`SocketPin`).

## The three things that are easy to get wrong

1. **`requestNetwork(TRANSPORT_CELLULAR)` + `Network.bindSocket` is the whole
   design.** Without it the forward leaves by whichever interface holds the
   default route - on a phone joined to the router's wifi, that is the same wifi,
   and the "second path" is a loop into the first. It also needs
   `CHANGE_NETWORK_STATE`, without which it throws `SecurityException` at
   runtime: a relay that installs, starts, shows a notification and never
   carries a byte.

2. **In the bond and having weight are different facts.** The live router
   reports `ethernet` with `effective_weight: 40` and `in_bond: false`. Deciding
   "carrying" from weight showed four legs carrying while the transport held
   exactly one. `BondStatus.isCarrying` requires both, and
   `BondStatusTest` fails if that is relaxed.

3. **A reserve leg is doing its job.** A leg on a tier above the one currently
   carrying is held back on purpose; drawing it like a failure trains the reader
   to ignore the one signal that matters. It is rendered quietly, with the
   router's reason. One divergence from iOS: a leg that is DOWN or has no
   interface at all is NOT called "held in reserve", because it could not be
   called on if everything above it failed.

## What the packet datapath actually reports

In `datapath: "packet"` the per-leg `tx_bytes` / `rx_bytes` are hard 0 on every
leg while traffic flows; the real counters are `link_tx_bytes` /
`link_rx_bytes`. Verified live on 2026-08-05: the carrying leg showed
`tx_bytes: 0` with `link_tx_bytes: 11018643` and `link_rx_bytes: 31703754`, and
the transport's own `reassembly.delivered_bytes` agreed with the latter. This
app reads the link counters and falls back to the old pair. **The iOS app reads
only the old pair**, so it draws a leg that has carried 30 MB as having carried
nothing - worth fixing there.

## Android specifics that are decisions, not defaults

- **No `ACCESS_FINE_LOCATION`.** It would be needed to read the SSID, which is
  how iOS arms its on-demand rule. This app decides contribute vs client by
  asking the router's LOCAL console (`RouterProximity`) - evidence, rather than a
  name any cafe could also use - so the scary prompt buys nothing.
- **Cleartext stays disabled** in `network_security_config.xml`. Changing the console address requires no rebuild.
- **The carrier name is surfaced** (`TelephonyManager`, no permission needed).
  iOS cannot: Apple removed `CTCarrier`'s name in iOS 16, which is why the two
  iPhone legs are labelled by hand in the router config and keep saying
  "Verizon" after a SIM swap.
- **The `NetworkCallback` gets its own `HandlerThread`.** By default it runs on
  the main thread, and opening a socket or resolving a host there is exactly what
  `NetworkOnMainThreadException` punishes.
- **The home host is resolved on the cellular `Network`**, not with the default
  resolver, for the captive-portal reason above.

## The home-screen widget

A small and a medium tile, on Glance, answering "is it working, and on what"
without opening the app. Add it from the launcher's widget picker; there is
nothing to configure.

It renders `RelayVerdict` and derives none of it. `WidgetContent.from` is the one
place that turns evidence into something readable, and `WidgetContentTest` /
`WidgetBondTest` hold it honest - the same rule that keeps the app's own screens
from telling an operator they are connected to a router that has never dialled
them (#44).

Three things about it are decisions rather than defaults, and each one is a way
the widget could have lied:

- **It reads from disk, never from memory.** Android starts a fresh process for
  a widget broadcast far more often than not. `RelayStatusStore.report` is an
  in-memory `StateFlow` that answers `null` in every process that has not itself
  published, which would render a confident "Off" while the relay, in its own
  process, was carrying traffic. `RelayReportFile` exists for that read.
- **It has two staleness thresholds, not one.** The relay report is rewritten
  every two seconds (ten on an idle leg) by the relay's own heartbeat and stays fresh however long the
  app is closed. The router's view of the bond is fetched by `BondViewModel`,
  which only exists while a screen is on top, so it goes stale after
  `WidgetBondSnapshot.STALENESS_MS` (20s) and the widget falls back to the single
  "This phone" row. That is the honest answer rather than a defect - the price of
  not polling a router from a background task for the sake of a glance.
- **It draws no click target, and says nothing while loading.** The loading
  layout is deliberately empty. Interactivity is out of scope (#244), and the
  iOS widget has none either; two surfaces behaving differently about the same
  fact is the failure the whole feature is guarded against.

Colours come from `design/tokens.json` through `design/Tokens.generated.kt`, so
a token change moves this tile along with the hub and the iOS app.
`WidgetPaletteWiringTest` fails if a colour here stops coming from `Tok` - the
obvious implementation, `GlanceTheme.colors`, is the Material palette and would
have been the one surface a token change never reached.

## Announcing

A phone is not a fixed address, so it does not belong in the router's
`zippie.toml`. Static `companion-*` entries were deleted (#34) because they were
worse than stale: `match_interfaces` excludes companion legs on their relay
ENDPOINT rather than on the shared `br-lan`, so a static entry that claims a
phone's address takes the endpoint and the announced leg is then refused the
bridge and left DOWN with no interface. Announcing is the only route in.

- `POST /api/legs/announce` every 15 seconds against a 45 second lease
  (`DEFAULT_LEASE_S`), so two missed renewals do not drop the leg.
- The address is re-read on every pass. An announcement is also a RENEWAL of the
  address: a phone that moves on DHCP must not leave the router dialling the
  endpoint it used to have.
- A relay that lost its cellular network or its leg holds a wake lock for at most
  60 seconds to get back, because its retry timers stop while the phone sleeps.
- `POST /api/legs/withdraw` with a reason (`user_stop`, `self_check`,
  `network_lost`, `data_cap`, `service_stopped` or `off_by_choice`) on stop, so
  the leg goes at once instead of waiting out the lease. It runs on the announce thread, because `onDestroy` is the main
  thread and any network call there is `NetworkOnMainThreadException`.
- The leg name is `<model>-<4 hex>`, minted once and persisted (`LegName`). It
  satisfies the router's `^[a-z0-9][a-z0-9-]{0,30}[a-z0-9]$` exactly - a name
  that fails it is a 400 and a phone that can never join. The hex is what keeps
  two phones of the same model apart: `Build.MODEL` is a model name, not a
  device name.
- The service mints the name and the Relay and Diagnostics screens show it, all
  through `LegNameStore`. It is kept in device-protected storage, which is a
  different store from `RelayConfiguration.prefs` once the phone is unlocked.
- The label carries the REAL carrier (`LegLabel` + `CarrierInfo`). This is the
  thing iOS cannot do, and it is why the two iPhone legs are hand-labelled in
  the router config and keep saying "Verizon" after a SIM swap.

### The token

For the full router LAN `dashboard_host` bind and phone onboarding sequence,
see [docs/phone-setup.md](../docs/phone-setup.md).

Announce is authenticated - unauthenticated is a 401, and a public (non-RFC1918)
host is a 400. The token is the router's `<state_dir>/console_token`
(`/etc/zippie/state/console_token` on GL-MT3000, `/var/lib/zippie/console_token`
on default Linux), which the agent creates on dashboard startup with `0600`
permissions. On the **Relay** tab, paste it into **Console write token** under
"This phone"; it is masked, never read back onto the screen, and never logged.
Saving an empty field clears it. Without a token the phone still relays and
simply does not announce, which the screen says in as many words.

## Faults on the Relay screen

`RelayFaults` keeps one record per operation: the send and the receive on each
side, the cellular bind and the Wi-Fi pin. Only the operation that failed can end
its own fault, so a LAN send that works says nothing about cellular.

- **Red** is a fault that is still happening. A send or receive stays red until it
  has worked again and 30 seconds have passed since it last failed, so a fault
  that comes and goes is one steady red line with a rising count. A fault with no
  success since it stays red however old it is.
- **"Earlier: ..."** in the supporting colour is a fault that is over, with how
  many times it happened since the relay started and how long ago.

`RelayStats.lastError` is the most important fault that is still happening, and
null when none is.

## Data budget

`DataBudget` / `BudgetLedger` count BOTH directions - the carrier bills for the
download too, and on a phone that is the larger half. Zero means unlimited,
because inventing a cap would silently throttle a working relay. Counters are
persisted (`BudgetLedgerCodec`), so a process kill cannot reset a monthly cap
into a per-launch one, and they saturate rather than wrap: wrapping is the one
arithmetic outcome that switches a cap off silently.

There is no settings screen yet. The budget is whatever is in `SharedPreferences`
under `zippie`, which means unlimited on a fresh install.

## Operator release and fleet deployment

The sections below document operator-managed release signing, CI artifacts, and
fleet deployment to operator handsets. External self-builders only need the
source build steps at the top of this file.

### Operator runner build notes

Current builds target Android SDK 36 (`compileSdk = 36`, `targetSdk = 36`) with
AGP 8.11.1 and Gradle 8.13 via the checked-in wrapper (originally brought up on
the operator's self-hosted macOS runner on 2026-08-05):

```
JAVA_HOME=/Library/Java/JavaVirtualMachines/temurin-17.jdk/Contents/Home \
  ./gradlew clean assembleDebug testDebugUnitTest
```

`check.android.yml` now runs `testDebugUnitTest` and `assembleDebug` on
GitHub-hosted runners for every PR touching `companion-android/`.

### Release builds and signing

### What CI produces today

| workflow | trigger | key | artifact |
|---|---|---|---|
| `check.android.yml` | every PR | debug (SDK's shared key) | test reports |
| `check.android-signing.yml` | every PR | **throwaway**, made and destroyed in the job | `zippie-companion-release-apk-THROWAWAY-KEY` (the `.aab` is built and verified too, never uploaded) |
| `app.companion-android.release.yml` | daily at 09:17 UTC for changes since the last delivery, or by hand from `main` | the real one, from repo secrets | a GitHub release, plus `zippie-companion-release-apk-signed` and `zippie-companion-release-aab` |

Both signed builds go through `ci/build-signed-apk.sh`, which is the single
place the version numbering and the post-build checks live. It refuses to
finish unless the APK it produced carries a v2 signature, is 4-byte aligned, and
reports the exact `versionCode`, `versionName` and package it was asked for -
reading them back out of the file with `aapt2` rather than trusting that the
environment reached gradle.

A daily check compares `main` with the last published build. An unchanged
check skips signing and publishing. A failed publication leaves changes for
the next check. Missing history requests a build. A manual run can build
even when the inputs match.

The release is tagged `companion-android-<versionCode>` and holds the APK, its
SHA-256 (`.apk.sha256`), its facts (`.apk.json`: package, version, signer, commit
`needs_device_settings` and `settings_read`) and the build provenance attestation on the APK and
its facts (`.apk.sigstore.json`).

`needs_device_settings` is true when the managed settings changed since the last
release: the settings the app declares, the code that reads them, or how it reaches
and trusts the console (`SETTINGS_FILES` in `ci/publish-release.py`). A person can
also set it on a run by hand. The device policy may then have to change before a
phone takes the build. It compares with the last release, not with the build a phone
runs, so for a phone that skipped a release, read the field of every release since.

The field looks at whole files, so it can say true where no managed setting changed.
Whoever has read such a release adds it to `ci/settings-read.json` by pull request:
its version, every commit with the settings file it touched, the reason, and who read
it beside the author. An entry that leaves out a commit or a file does not count. The
release itself keeps its true, and a person installs that APK. The records of later
releases name it in `settings_read`: a phone may pass over it without a new setting.

A change can also be read before its release. Once it is on `main`, and before the daily
build, add it to the same file under `next`, with the same facts. The second reader is
never who made the change. A release whose every such change is named there says false. A
change nobody read, or a later one to the same file, still makes it say true.

To check the attestation:

```
gh attestation verify <apk> --repo quadseven/zippie \
  --signer-workflow quadseven/zippie/.github/workflows/app.companion-android.release.yml \
  --source-ref refs/heads/main
```

The attestation says that this repository's release workflow, on `main` at that
commit, vouches for these bytes. The APK is built and signed on the self-hosted
Mac and attested by a second job on a hosted runner, which has the write token and
no key. `ci/publish-release.py` runs there: it reads the package, version and
signer out of the file, compares the digest with the build's, and refuses a version
that is not higher than every release so far. A throwaway-key build is never
released.

A running upload finishes before the next release starts. The newest
request replaces an older pending request.

Nothing is published to Google Play. The Play internal-testing route is a separate
decision (a developer account, a review loop) and is not wired here.

### THE REAL SIGNING KEY DOES NOT EXIST YET

DONE 2026-08-11. The ceremony below was performed and
`/infra/android/release_keystore/{keystore_base64,store_password,key_password,key_alias}`
now exist on `alias/pulumi-secrets`, with the four repo secrets seeded from them.
`keystore: release` produces a signed build.

The certificate this app is now identified by, for as long as it is installed
anywhere:

    SHA-256 EC:AA:F6:95:E2:AC:5B:EE:84:5E:DF:07:50:38:43:7A:B8:AE:66:88:90:C0:70:12:52:56:40:C6:52:E4:77:F7

A build whose certificate does not match that line was signed with the wrong key.
Verified on run 31557751650 by parsing the APK Signing Block v2 certificate
directly out of the artifact and comparing, rather than trusting the workflow's
own report of what it signed with.

(The line this replaces said "nothing under `/infra/android/`", which was already
stale before the ceremony: five `/infra/android/mdm/*` parameters survive from
the retired AMAPI attempt - see `mdm/README.md`, which says so deliberately.)

This is deliberate and it is not a task an agent should do. An Android app is
identified by its signing certificate for as long as it is installed. Lose the
key and every phone that has the app can never receive an update again - only
uninstall and reinstall, discarding its data. Leak it and anyone can build
something the phone will install straight over this app. It gets generated once,
by a human, and backed up before it signs anything.

### The ceremony (Operator, once)

1. Generate it. `keytool` prompts for the password twice; do NOT pass
   `-storepass` on the command line, where `ps` can read it. PKCS12 uses one
   password for the store and the key.

   ```
   keytool -genkeypair -v \
     -keystore zippie-companion-release.jks \
     -storetype PKCS12 \
     -alias zippie-companion \
     -keyalg RSA -keysize 2048 \
     -validity 10000 \
     -dname "CN=Zippie Companion, O=zippie, C=US"
   ```

   That is the command the 2026-08-11 ceremony ran, kept as the record. The
   key it made is RSA-2048, read back from the v2 signing certificate of a
   release build (the `EC:AA:F6:95...` certificate above), and **it stays**:
   an app is identified by its signing key, so replacing it would leave every
   installed copy unable to update. Do not regenerate it to match the line
   below.

   `-keysize 2048`, not 4096, was chosen because it is Google's own upload key
   guidance and a base64 4096-bit PKCS12 is about 5900 characters, over the
   4096-character ceiling on a standard-tier SSM parameter. Measured then:
   2048 gives 2748 bytes raw, 3664 base64. `-validity 10000` is ~27 years; a
   certificate that expires while the app is installed is a dead upgrade path.

   **If a new key is ever minted from scratch** (a new app id, or a deliberate
   start-over that accepts reinstalling every phone), use EC P-256 instead:
   `-keyalg EC -groupname secp256r1` in place of `-keyalg RSA -keysize 2048`.
   RSA below 3072 bits is under the org's key-size bar, a base64 RSA-3072
   PKCS12 is 4480 characters (over the ceiling), and a P-256 one is 1504,
   measured with keytool 27. apksigner signs v2/v3 with an ECDSA key at this
   app's minSdk (29). The CI throwaway key (`ci/with-throwaway-keystore.sh`)
   already uses it, so every pull request exercises EC signing.

2. **Back it up before it signs anything.** The password goes in 1Password, the
   `.jks` goes somewhere that survives this laptop. This is the step that cannot
   be redone later.

3. Put it in SSM on the SHARED CMK, `alias/pulumi-secrets`.

   `--key-id alias/pulumi-secrets`, deliberately, and this reverses what this
   file said before. The old advice was "never pass `--key-id`, it creates a
   billed CMK" - true of a NEW key, and the reason the estate avoided them. It
   does not apply here: that key already exists and is already paid for, and
   AWS bills KMS **per key**, not per parameter. The only new charge is
   requests at $0.03 per 10,000, which for a keystore read a handful of times a
   month is indistinguishable from zero.

   What it buys, and why a SIGNING key in particular is worth it: one
   revocation lever and per-key CloudTrail attribution. Disabling that key locks
   every consumer out of the keystore in one action. The free `alias/aws/ssm`
   cannot be disabled, cannot be audited per-key, and cannot be revoked at all.

   **Nothing in CI reads these.** `app.companion-android.release.yml` has no
   AWS step at all - it consumes the four GitHub repo secrets that step 4 seeds
   from SSM by hand. So the identity that needs `kms:Decrypt` on this key is
   the HUMAN running the ceremony, not a workflow role. Checked rather than
   assumed: grepping that workflow for `aws-actions`, `role-to-assume` and
   `ssm` returns nothing.

   For completeness, `zippie-oke-deploy` does hold `kms:Decrypt` on
   `Resource: *`, so a future job that did read these would work - but do not
   read that as the reason this is safe today.

   ```
   KSB64=$(mktemp); chmod 600 "$KSB64"
   # `| tr -d '\n'` is NOT optional. base64 ends its output with a newline, and
   # file:// stores the bytes verbatim, so without it the parameter carries a
   # trailing newline - the exact hazard the warning below this block describes.
   # It bit the 2026-08-11 ceremony and had to be corrected with a second put.
   base64 -i zippie-companion-release.jks | tr -d '\n' > "$KSB64"
   aws ssm put-parameter --type SecureString --key-id alias/pulumi-secrets \
     --name /infra/android/release_keystore/keystore_base64 --value "file://$KSB64"
   rm -f "$KSB64"

   aws ssm put-parameter --type String \
     --name /infra/android/release_keystore/key_alias --value zippie-companion

   # Passwords go through a 0600 temp file, NOT --value "$KSPW". On
   # put-parameter the value is an ARGUMENT, and argv is readable by any local
   # process via ps for as long as the call runs - the same reason step 1
   # refuses -storepass on the command line.
   #
   # PROMPT WITH printf, THEN A BARE `read -rs`. This ran as
   # `read -rs -p 'keystore password: '` until 2026-08-11, which works in bash
   # and silently does not in zsh - there `-p` means READ FROM THE COPROCESS,
   # not "prompt". The operator's shell is zsh, so nothing was captured, the
   # temp file was empty, and both put-parameter calls failed with a
   # ValidationException about a zero-length value. `read -rs` alone behaves
   # identically in both shells.
   PWF=$(mktemp); chmod 600 "$PWF"
   printf 'keystore password: '
   read -rs KSPW; echo
   printf '%s' "$KSPW" > "$PWF"; unset KSPW

   # Prove the password opens the keystore BEFORE storing it. A typo here is
   # otherwise invisible until a release build fails, long after the terminal
   # that knew the real password is gone. `-storepass:file` keeps it out of argv.
   if [ ! -s "$PWF" ]; then
     echo "password was empty - nothing written"; rm -f "$PWF"
   elif ! keytool -list -keystore zippie-companion-release.jks \
           -storepass:file "$PWF" >/dev/null 2>&1; then
     echo "that password does not open the keystore - nothing written"; rm -f "$PWF"
   else
     aws ssm put-parameter --type SecureString --key-id alias/pulumi-secrets \
       --name /infra/android/release_keystore/store_password --value "file://$PWF"
     aws ssm put-parameter --type SecureString --key-id alias/pulumi-secrets \
       --name /infra/android/release_keystore/key_password --value "file://$PWF"
     rm -f "$PWF"
   fi
   ```

   **Read values back with `--output json`, never `--output text`.** Text output
   APPENDS A TRAILING NEWLINE. Round-tripping a parameter through it grows the
   stored value by one byte per pass; that corrupted
   `/infra/android/mdm/service_account` during the migration onto this key and
   was caught only by a digest comparison. For a base64 keystore a stray
   newline is silently tolerated by most decoders and then is not, which is the
   worst kind of bug to find on a release build.

4. Seed the four repo secrets from SSM, piped so no value touches disk or an
   argument list:

   ```
   for pair in \
     "keystore_base64:ANDROID_KEYSTORE_BASE64" \
     "store_password:ANDROID_KEYSTORE_PASSWORD" \
     "key_alias:ANDROID_KEY_ALIAS" \
     "key_password:ANDROID_KEY_PASSWORD"; do
     aws ssm get-parameter --with-decryption --output text \
       --name "/infra/android/release_keystore/${pair%%:*}" \
       --query Parameter.Value \
       | tr -d '\n' | gh secret set "${pair##*:}" -R quadseven/zippie
   done
   ```

5. Build one now, without waiting for the daily check:

   ```
   gh workflow run app.companion-android.release.yml -R quadseven/zippie -f keystore=release
   ```

6. Record the certificate SHA-256 the run prints in its job summary, here in
   this file. From then on a build whose digest does not match that line was
   signed with a different key, which is the failure worth catching early.

### The upgrade path

Android decides an upgrade on two facts, and both are handled here:

- **Same signing certificate.** Then the install is an update and the app keeps
  its data - `SharedPreferences` under `zippie`, which is where the `DataBudget`
  counters live. A different certificate is refused
  (`INSTALL_FAILED_UPDATE_INCOMPATIBLE`); the only way through is to uninstall,
  which discards those counters. **A THROWAWAY-signed build and a real-key build
  are different certificates**, and so are two throwaway builds from two
  different CI runs.
- **A strictly higher `versionCode`.** `versionCode` is the commit count of the
  ref being built (`git rev-list --count HEAD`) plus `RETIRED_HISTORY_COMMITS`
  (166), the length of the history this repository replaced, so it only moves
  forward along main and can be traced back to a commit. A build from an older
  branch has a LOWER count and the phone refuses it
  (`INSTALL_FAILED_VERSION_DOWNGRADE`) - which is the correct answer, said out
  loud, rather than an older app silently replacing a newer one. The offset is
  why a build from this repository can install over one minted before the clean
  slate; `build-signed-apk.sh` refuses any code that does not clear it. A CI
  build of a pull request numbers ONE HIGHER than the same branch built by
  hand, because Actions checks out the merge ref and that carries an extra
  merge commit - expected, and still monotonic.

`versionName` carries the same numbers plus the short sha, so
Settings > Apps names the exact commit: `0.1.0-341-0ce0f7f`, and
`0.1.0-341-0ce0f7f-TESTKEY` when a throwaway key signed it.

**Two Pixel 6a handsets run build `0.1.0-157-735a31b`**, installed by the
device-management agent on 2026-08-23 and updated once the same day, signed
`CN=Zippie Companion, O=zippie`. Whether that update preserved the budget
counters was not observed.

`24657d1`, the clean-slate initial commit, restarted the commit count at 1 while
those handsets carried 157, so for four days every build from this repository
was a refused downgrade and nothing merged here could reach a phone - the #44
fix for phantom legs sat on main while both handsets went on drawing them.
`RETIRED_HISTORY_COMMITS` closes that (2026-09-02): the offset is the retired
history's LENGTH rather than any code read off a handset, which bounds every
code that history could have minted without anyone needing to be right about
which build a given phone carries.

**The signing certificate was compared on 2026-09-03 and it matches.** Both
handsets and the release job produce
`ecaaf695e2ac5bee845edf075038437ab8ae668890c07012525640c652e477f7`, read off
the APK pulled from each device rather than off a log. That digest is PINNED in
`build-signed-apk.sh` and in `ci/install-to-handsets.sh`. The certificate SUBJECT
is `zippie` on every key this project has used, throwaway keys included, so only
the digest tells them apart - a build whose file name, version name and artifact
name all said TESTKEY reached the fleet once anyway. Naming is not a control.

### Getting a build onto the handsets (operator fleet)

    ci/install-to-handsets.sh <apk> --router <ssh-target> [--dry-run]

One command, and it refuses rather than trying when it cannot work. It checks
the candidate APK signing certificate against the pinned release digest
`ecaaf695e2ac5bee845edf075038437ab8ae668890c07012525640c652e477f7` immediately
and refuses with a loud message before touching any handset. It then finds the
handsets by asking the LAN over mDNS (Android picks a new wireless-debugging
port whenever debugging is enabled and does not keep it across a reboot, so no
port can be written down), tunnels to each one through the router, and then
checks BOTH facts that decide an install, reading each off both sides:

- **version code**, from the APK's own manifest and from the device - not from
  the file name, which is a claim rather than a fact;
- **signing certificate**, from the APK and from the copy pulled off the device.
  On a mismatch or non-release signer it stops and changes nothing: the only way
  through is an uninstall, which discards that phone's `DataBudget` counters, and
  that is a decision for a person.

Afterwards it asks the device what it is running, because `adb install` reports
failure for installs that SUCCEEDED - the result comes back over the connection
the install itself disturbs, so its exit code is not the answer. If
`INSTALL_FAILED_UPDATE_INCOMPATIBLE` occurs, it reports the failure loudly
instead of retrying silently.

`ci/apk-facts.py <apk>` answers the same questions on their own, with no
Android SDK: package, version code, version name and signer digest, straight
out of the binary manifest and the v2 signing block. The machine holding a
handset is rarely the machine with the SDK. It is not trusted on faith -
`build-signed-apk.sh` runs it against every APK it builds and fails if it
disagrees with `aapt2` or `apksigner`, so it is differentially tested against
the SDK on every build, with no fixture APKs to go stale.

**Done this way on 2026-09-03:** release build 195 went onto both handsets over
157, in place, counters kept. Both legs re-announced by themselves within
seconds - the `MY_PACKAGE_REPLACED` restart, which until then had never been
observed working.

### Building a release APK by hand

You need a keystore outside this checkout - gradle refuses one inside it, on the
grounds that a signing key committed once is committed forever.

```
ZIPPIE_KEYSTORE_PATH=/absolute/path/outside/the/repo.jks \
ZIPPIE_KEYSTORE_PASSWORD=... ZIPPIE_KEY_ALIAS=... ZIPPIE_KEY_PASSWORD=... \
  ci/build-signed-apk.sh
```

Without those, `assembleRelease` fails on purpose. AGP's default behaviour is to
write `app-release-unsigned.apk` and exit 0 - a green build producing a file no
phone will install.

### Installing a CI release artifact (operator fleet)

By hand, one phone at a time. The newest release:

```
gh release download -R quadseven/zippie -p 'zippie-companion-*.apk' -D /tmp/zippie-apk
adb install -r /tmp/zippie-apk/zippie-companion-*.apk
```

A throwaway-key build, to try a branch:

```
# the newest signing run, whatever branch it came from
RUN=$(gh run list -R quadseven/zippie -w 'Check - android release signing (throwaway key)' \
        -s success -L 1 --json databaseId -q '.[0].databaseId')
gh run download "$RUN" -R quadseven/zippie -D /tmp/zippie-apk
adb install -r /tmp/zippie-apk/*/zippie-companion-*.apk
```

The file names itself, so the phone and the filename agree about which commit and
which key: `zippie-companion-0.1.0-341-0ce0f7f-TESTKEY.apk`.

Then, on the phone: grant the notification permission when asked (the relay runs
without it, but its notification - the only visible sign it is spending cellular,
and the only way to stop it from the shade - is hidden), and confirm the router
console address matches the configured HTTPS listener.

## Verified on hardware (2026-09-01, build 157, two Pixel 6a)

Measured on the live router and the live handsets; the numbers are in
`docs/state-of-play.md`, "Update (2026-09-01)".

- The router's frames arrive at the listen port and come back: the leg carried
  53-70 KB in and 110-344 KB out per 30 s window, weight 24-32, `in_bond`.
- The uplink is the radio: the handset's `rmnet1` counters moved with the leg
  (rx +90,956 B / tx +59,223 B in 15 s) while it carried.
- The foreground service survives Doze: `mWakefulness=Dozing` for hours with
  the announces landing every 15 s from the service instance created 12 s
  after boot.
- Two Pixels announce at once, with `dynamic` legs and no `zippie.toml` entry,
  and neither is dropped.
- The status screen reads on a real display (operator screenshots, and a
  uiautomator read of the same tab).

## Not verified

Stopping the relay removing the leg within the lease - not timed in this repo's records. The
credential-locked boot path: both handsets have no PIN, so
`LOCKED_BOOT_COMPLETED` arrives with the token readable and the branch that
"relays, does not announce" has never run.
