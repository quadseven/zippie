# Cold-boot testing

How to prove, unattended, that the router keeps the house online with the phone
as its only uplink - and how to do it without stranding a router you cannot
reach.

## What it tests

The ethernet is taken away and the phone has to carry the bond alone. Two
shapes run unattended:

- **phone cold** - reboot the Pixel, drop the ethernet while it boots
- **both cold** - reboot the Pixel AND the router, ethernet down across both

A third shape, a router that was really without power and has no cable, needs a
person: see [From a real power-off, with no cable](#from-a-real-power-off-with-no-cable).

Both-cold is the scenario that failed on 2026-08-16: the watchdog tore down a
bond that was carrying perfectly, because it never asked whether anything was
underneath to fall back to (#188).

## The failsafe, and why it lives on the router

Whoever starts the test loses the ability to end it. With the ethernet down,
ssh to the router only works if the thing under test is working - so the
rollback cannot be a command someone sends. `autotest.sh` runs from cron every
minute and, before anything else, restores the ethernet if it is down with no
valid running test to justify it. A crashed script, a reboot mid-test, a corrupt
state file, a deadline nobody was watching: every one of them ends with the
ethernet back.

Verified 2026-08-17: `ifdown wan` with no test state, restored 43s later with no
human involved.

    04:29:20  ifdown wan
    04:30:00  FAILSAFE: wan down with no valid running test - restoring
    04:30:03  wan RESTORED

## Arming it

A DEPLOY DOES NOT ARM ANYTHING. The scripts are installed by
`scripts/deploy-openwrt.sh` and do nothing until cron entries exist, because a
deploy that started taking the ethernet away would turn shipping a change into
an outage.

    # the failsafe + state machine (required before any test)
    * * * * * /etc/zippie/autotest.sh >/dev/null 2>&1 # autotest-tick

    # optional: arm a test every 30 minutes, until the campaign deadline
    0,30 * * * * /etc/zippie/autotest-arm.sh >/dev/null 2>&1 # autotest-arm
    echo $(( $(date +%s) + 8*3600 )) > /etc/zippie/state/autotest-until

Read the crontab back after writing it. A backgrounded command over ssh dies
with the session on this router, so cron is the only reliable way to run
anything that outlives the connection.

## Driving a cycle

    scripts/coldboot-cycle.sh <n>            # phone cold
    scripts/coldboot-cycle-bothcold.sh       # phone AND router cold

Both refuse to start unless the phone leg is already carrying and the failsafe
cron is installed. Rebooting the phone when the bond is already dead is an
outage, not a test.

## From a real power-off, with no cable

The cycles above cut a cable that is plugged in and restart the router with
sysrq. Neither is what happens in a car park, where the power was off and there
is no cable at all. This procedure is for that case. It needs a person for two
moves, power off and power on, and nobody touches a phone.

`autotest.sh` cannot judge this one. It takes a wired uplink away and gives it
back, and here there is none to take. Arm nothing for this test.

**Before.** Each line is a reason to stop, not a preference.

1. Someone stands at the router with an ethernet cable that has internet. That
   cable is the way back: plugged into the WAN port it ends the deadlock of
   #18. Do not run this on a router nobody can reach.
2. The phones that should carry are on their own power, relay on, and carrying
   now: `contributing` is true for them in `/api/status`. A phone that does not
   carry before the test proves nothing after it.
3. No test campaign is armed: `/etc/zippie/state/autotest-until` does not exist
   on the router, and `/etc/zippie/state/autotest` starts with `idle` or does
   not exist.
4. A laptop is ready to join the router's Wi-Fi. The console answers on the
   router's own LAN address, so it can be read while there is no internet.
5. Write down which uplinks exist. If the router can also join a Wi-Fi as a
   repeater, that leg may form the bond without any phone. Then the run says
   nothing about the phones; put the router out of that Wi-Fi's reach first.
6. For each Android phone, write down `mLastUserActivityTime` from
   `adb shell dumpsys power`, and `adb shell cat /proc/uptime`. From here on
   nobody touches that phone.
7. No deploy, install or firmware write runs on the router, and none ended in
   the last ten minutes. Power cut in the middle of a write can leave a router
   that does not start.

**The run.**

1. Pull the ethernet cable out of the router.
2. Pull the router's power. Write down the time. Wait 60 seconds.
3. Put the power back. Write down the time: this is t0. Still nobody touches a
   phone, also not to look at it, until the recorder has ended.
4. Join the laptop to the router's Wi-Fi and start the recorder. It writes one
   line every 15 seconds and ends by itself after 15 minutes, the same limit
   `autotest.sh` gives a cold boot.

```sh
ROUTER=<router-lan-address>
for i in $(seq 60); do
  printf '%s ' "$(date -u +%H:%M:%SZ)"
  curl -sS --max-time 5 "http://$ROUTER:8787/api/status" 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    print("no answer")
    raise SystemExit
print("agent_up=%ss" % d.get("uptime_s"), *(
    "%s:contributing=%s,rx=%s" % (p["name"], p.get("contributing"), p.get("link_rx_bytes"))
    for p in d.get("paths", [])))'
  sleep 15
done | tee coldpower.log
```

5. When it ends, save the router's own account before the log wraps:
   `cat /proc/uptime` and `logread | grep -E 'leg announced|link up'`.

**PASS**, all four:

- `/proc/uptime` is no longer than the time since t0, so the router did boot.
- Within 15 minutes a phone leg shows `contributing=True` with `rx` higher than
  on the line before, on three lines in a row. Weight or `contributing` without
  a rising `rx` does not count, for the reason given in the next section.
- A device on the router's Wi-Fi opens a page on the internet.
- No phone was touched. On Android, read the two values of step 6 under
  "Before" once more, after the recorder ended. `mLastUserActivityTime` must be
  the same number, and `/proc/uptime` must be higher, so the phone did not
  restart in between. Do not work out from them how long ago the last touch was:
  the two clocks differ by the time the phone slept.

Anything else is a FAIL. Plug the cable in, then keep `coldpower.log` and the
router's log. For an Android phone that never came back, take the capture in
[Distinguishing SSID refusal from failure to scan](#distinguishing-ssid-refusal-from-failure-to-scan)
before anyone wakes it.

**Write down every run**, also a failed one, in [state-of-play.md](state-of-play.md):
the date, the agent's build, which legs existed, the seconds from t0 to the
first line that counts, and PASS or FAIL. A restart of the agent, a sysrq
restart or a cable cut with `ifdown` is a different test and is not entered as
this one.

As of 2026-12-31 this procedure has not been run. The nearest measurement is
the sysrq cold boot of 2026-09-01 in that document: a phone carried alone 112
seconds after the restart.

## What counts as a PASS

Bytes delivered, not weight. `effective_weight > 0` can be true while the phone
forwards nothing - measured 2026-08-17, the router read `w=64` seconds after a
reboot while the phone's own log said `dropped upstream: cellular not ready`
twelve times. A PASS requires `link_rx_bytes` to ADVANCE across three
consecutive checks.

## Reading a result

    /etc/zippie/state/autotest.log     verdicts, survives reboot
    /tmp/coldboot-trace.log            per-15s counters for the current boot

The trace answers the one question the router alone can settle: whether the
phone is sending anything back.

    ka_out>0, replies_in=0    the phone is silent; fault is phone-side
    ka_out>0, replies_in>0    the phone answers; fault is router-side
    ka_out=0                  the agent never transmitted

## Never cut the channel you need to recover over

The rule this cost the most to learn. On 2026-08-17 a walk-away test disabled
the phone's wifi with `adb` - and `adb` reaches that phone THROUGH its wifi. The
re-enable command had to travel over the link it had just severed, so it could
not land. Headwind could not help (`devices: 0`, nothing enrolled), Tailscale is
installed but never signed in, and the Pixel needed a physical tap - on the one
project whose entire purpose is never touching the phone.

The script even carried a comment saying "adb is gone with the wifi". Noticing
is not solving.

So: any test that interrupts a link must carry its recovery on the FAR SIDE of
that link, running independently of whatever started it.

    # WRONG - the enable cannot reach a phone whose wifi is off
    adb shell "svc wifi disable"
    sleep 120
    adb shell "svc wifi enable"

    # RIGHT - one detached command, executed on the phone, surviving the
    # adb disconnection it causes
    adb shell "nohup sh -c 'svc wifi disable; sleep 120; svc wifi enable' \
      >/dev/null 2>&1 &"

The router-side failsafe is the same principle applied to the ethernet: cron on
the device restores it, because whoever cut it cannot.

## Traps found the hard way

- `adb reboot` BLOCKS when the device disconnects under it. Background it.
- A reboot must be PROVEN: adb must answer first, and the phone must then stop
  responding to ping FROM THE ROUTER - this machine has no route to the phone's
  LAN address, so a ping here is meaningless.
- `logcat -G` FLUSHES the buffer. Read first, resize second.
- `ifdown wan` does not survive a router reboot; netifd brings it back. The tick
  re-asserts the cut, which is what makes both-cold testable.
- adb reports `failed to install` when the install SUCCEEDED, because it tunnels
  through the app that restarts. Believe `dumpsys package`, not adb's exit line.

## Drift: is the router running what main says?

The scheduled control-plane check runs `scripts/check-device-drift.py` from a
fresh checkout of `main`. It reads each configured device's `/api/status` and
compares `build.fingerprint` with the package in that checkout. It compares
`config_repo_sha256` with the checked-in config after excluding the three
device-specific `[home]` fields. The existing `config_sha256` is a raw hash of
the live file and remains available to verify the deploy stamp; comparing that
raw hash to a config with placeholders would falsely report drift.

Set `ZIPPIE_STATUS_URLS` to whitespace-separated status URLs (see
`scripts/device-drift.env.example`). The scheduled workflow needs a self-hosted
runner with tailnet access and its own `ZIPPIE_STATUS_URLS` repository secret.
Run it locally with `python3 scripts/check-device-drift.py <status-url> ...`.
Exit 2 means drift or an invalid status response. An unreachable device is
reported as `UNREACHABLE` and does not fail the comparison. The scheduled
workflow passes `--skip-unset`: with no URL configured it prints `NOT
CONFIGURED`, raises a warning annotation and exits 0, because no comparison was
possible.

To verify setup, check the next scheduled run. In `Compared X of Y configured
targets`, both numbers should equal the number of entries in the approved
list. Only `MATCH` and `DRIFT` count as comparisons. A successful run can
still skip unreachable targets. Check each numbered result against the list
in order and share only the run link, keeping the URLs private.

`travel/gl-mt3000/drift-check.sh` remains installed for optional off-tailnet
self-reporting. Without `ZIPPIE_GH_TOKEN`, it logs one quiet line and exits 0.
With a token, it fetches `main` and can raise a Datadog event on mismatch.

## "Ethernet is plugged in" is not a second leg

At home the travel router's WAN sits on the house LAN, while its ethernet leg dials home by
the house's own public address - which is reachable from the internet and not
from inside the house. Measured 2026-08-17 after nine hours of uptime:

    name            ethernet
    state           degraded
    link_tx_bytes   403618
    link_rx_bytes   0
    loss_pct        100.0
    last_error      no reply yet - nothing is answering at this leg's address

The leg has never carried a byte in its life. ICMP to the same address still
answers in 0.5 ms at one hop, so a ping-based reachability check passes and tells
you nothing.

The control is the phone. BOTH legs dial 203.0.113.33:51902 - the same host, the
same port. The phone's path reaches it from the cellular side and has carried
392 MB at 2.5% loss, and home has delivered 377 MB back through it. So home is
emphatically alive; what fails is specifically the path from inside this house.

The MECHANISM is not established, and this document should not pretend
otherwise. A hairpin the edge router does not implement, and an edge rule
refusing LAN traffic addressed to its own WAN IP, look identical from here. The
remedy is the same either way.

What this means for every test in this document:

- **The bond at home is single-legged, on the phone.** Not by configuration, by
  topology. Assume one leg unless the console proves otherwise.
- **Plugging the cable back in is a netifd fallback, not a bond repair.** What
  recovers is `default via <house-gw> dev eth0 metric 10`, underneath zippie's
  metric-1 route. Internet returns; the bond does not gain a leg.
- **A cold-boot PASS with the cable in did not test two legs.** It tested one leg
  plus a fallback route. Read results accordingly.

Watch `never_handshaked` rather than `state`: `degraded` covers both a leg having
a bad hour and a leg that has never worked, and only the second is a
configuration mistake. Making the leg actually work at home needs a route to
home that is not the house's own public address - split-horizon DNS or a
LAN-side home endpoint - which is a separate decision, not a test-harness fix.

## Android Wi-Fi association during a no-WAN cold start

On a cold boot with no wired WAN, Android handsets that previously validated the
router's SSID run dual connectivity probes as soon as they associate:

- HTTP: `http://connectivitycheck.gstatic.com/generate_204`
- HTTPS: `https://www.google.com/generate_204`

When both probes fail, Android marks the network `NETWORK_VALIDATION_RESULT_INVALID`,
tears down the unneeded Wi-Fi association, and disables auto-join with
`DISABLED_NO_INTERNET_TEMPORARY` or `DISABLED_NO_INTERNET_PERMANENT`. The
companion app then has no Wi-Fi `Network` object to pin its announce socket to
(D23), creating a cold-start deadlock.

### Distinguishing SSID refusal from failure to scan

Capture on-device Wi-Fi and connectivity state without toggling Wi-Fi or cutting
the adb path:

```sh
adb shell dumpsys wifi > /tmp/wifi-dump.txt
adb shell dumpsys connectivity > /tmp/conn-dump.txt
python3 -m zippie.wifi_assoc_diag --ssid <router-ssid> \
    --wifi-dump /tmp/wifi-dump.txt \
    --connectivity-dump /tmp/conn-dump.txt --json
```

Verdicts:

- `REFUSED_AFTER_VALIDATION`: the target SSID appeared in recent scan results
  and `NetworkSelectionStatus` reports `DISABLED_NO_INTERNET_*` (or
  `ConnectivityService` recorded `NETWORK_VALIDATION_RESULT_INVALID`). Fix:
  router-side local HTTP 204 bootstrap probe (`policy.bootstrap_connectivity_probe = true`).
- `NEVER_SCANNED`: Wi-Fi is enabled and the target SSID is saved with
  `NETWORK_SELECTION_ENABLED`, yet the SSID is absent from recent scan results
  (scan suppression / Doze). Fix: request the router Wi-Fi from the companion
  app using `NetworkRequest` with `TRANSPORT_WIFI` and without
  `NET_CAPABILITY_INTERNET` while the relay is armed.
- `ASSOCIATED_PARTIAL_OR_UNVALIDATED`: the handset is associated to the target
  SSID with `PARTIAL_CONNECTIVITY` or without `VALIDATED`. This is the expected
  bootstrap state before the first cellular leg carries; if no leg appears,
  inspect the Wi-Fi-pinned console/announce path (D23).
- `ASSOCIATED_VALIDATED`: healthy; the cold-start deadlock is not active.

### Local HTTP 204 bootstrap probe behavior

With `policy.bootstrap_connectivity_probe = true` (the default), the bond agent
arms a local responder (`zippie/bootstrap_probe.py`) whenever zero legs are
carrying:

1. A dnsmasq drop-in (`/tmp/dnsmasq.d/99-zippie-bootstrap-probe.conf`) resolves
   only `connectivitycheck.gstatic.com` to `198.18.0.204` (local TTL 0).
2. A dedicated `nat/PREROUTING` chain (`ZIPPIE_PROBE`) redirects `br-lan`
   TCP/80 traffic for `198.18.0.204/32` to the zippie console port, leaving the
   router's own admin UI on port 80 untouched.
3. The console answers `GET` and `HEAD` for `/generate_204` and `/gen_204` with
   `HTTP/1.1 204 No Content`, empty body, and `Cache-Control: no-store`. A
   console that does not listen on the LAN address (`dashboard_host`) cannot, so
   there the probe opens a listener of its own that serves only those paths.

Expected Android `NetworkMonitor` behavior during bootstrap (not yet observed
on a handset; confirm it with the `wifi_assoc_diag` capture above):

- **HTTP probe (`http://connectivitycheck.gstatic.com/generate_204`)**: passes
  with `204 No Content`.
- **HTTPS probe (`https://www.google.com/generate_204`)**: fails, because
  `www.google.com` is intentionally not spoofed and has no WAN route yet.
- **Expected classification**: passing HTTP plus failing HTTPS may yield
  `PARTIAL_CONNECTIVITY` (`NETWORK_VALIDATION_RESULT_PARTIAL`), rather than
  `VALIDATED` or `NO_INTERNET`. The capture must confirm the classification,
  whether Android disables auto-join, which network ordinary apps use, and
  whether Wi-Fi remains associated for the companion app's Wi-Fi-pinned sockets
  (D23). Do not infer those handset outcomes from the local HTTP response alone.
- **Expected disarm and upgrade**: as soon as any leg is carrying (`contributing=true`),
  the agent removes the dnsmasq drop-in, deletes the `ZIPPIE_PROBE` chain,
  reloads dnsmasq, and stops answering `204` (failing closed with `404`). The
  the next Android re-probe should reach real `connectivitycheck.gstatic.com`
  and `www.google.com` over the live bond; confirm the resulting validation
  state in the device capture.
- **LAN health truth**: `captive.apple.com` is never overridden, so
  `travel/gl-mt3000/lan-health.sh` and Android `DiagnosticsMeasurer` continue to
  report real internet reachability.
