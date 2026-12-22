# How a release reaches the iPhone

A merge to `main` that changes the iPhone app uploads a build and releases it to
the internal testers (`.github/workflows/app.companion-ios.testflight.yml`). From
there TestFlight has to install it on the phone.

## When the release to the testers fails

The upload and the release are two jobs. When only "Release to the internal testers"
fails, the build is at Apple and on no phone. Open the run and choose Re-run failed
jobs. That releases the same build. Re-run all jobs would build and upload a new one.

## Automatic updates

TestFlight installs a new build by itself only when automatic updates are on for
the app on that phone. TestFlight asks about it after it is installed. The answer
can be changed later, once, on the phone:

1. Open TestFlight.
2. Open the page of Zippie Companion.
3. Under App Information, turn Automatic Updates on.

The setting under TestFlight, Settings, Automatic Updates for New Apps is a
default for apps that are added later. It does not change an app that already has
its own setting.

Source: Apple's page for testers,
<https://developer.apple.com/testflight/testers/>, read on 2026-12-22.

**Whether they are on cannot be read from outside the phone.** App Store Connect's
API (description 4.6.1, read on 2026-12-22) has no field for it. The evidence is
the result: after a release, the phone runs the new build and nobody touched it.

## Which build the phone runs

```
companion/ci/asc.py installed-builds
```

It needs the App Store Connect key, which only workflows on `main` have, so read it
in the runs of `.github/workflows/watch.iphone-build.yml`: every six hours, or
started by hand from `main`.

It prints the builds that the testers' devices have installed. It fails when a
device is behind a build that was uploaded more than 24 hours ago, or when no
device reports a build. The log of a public repository is public, so it prints
build numbers, counts and tester states, and never a name, an address or a device
model.

Source: the `appDevices` attribute of a beta tester,
<https://developer.apple.com/documentation/appstoreconnectapi/betatester/attributes-data.dictionary>.
How soon it follows an install is not documented.

Nothing else carries the build number. The relay's announce to the router does not
send it, so the hub cannot show it.
