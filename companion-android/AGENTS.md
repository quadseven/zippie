# companion-android/: the Android relay app

Read the root `AGENTS.md` first. `README.md` here holds the build steps, the signing ceremony and "The three things that are easy to get wrong", which is worth reading before any change to the relay.

- The unit tests need the Go library first: `bash scripts/bind-datapath-aar.sh` (Go 1.25, NDK 26.3.11579264, JDK 17), then `./gradlew --no-daemon testDebugUnitTest`. A run with no result files is not a pass.
- `versionCode` is the commit count plus `RETIRED_HISTORY_COMMITS` in `ci/build-signed-apk.sh`. Never lower that number and never build from a shallow clone: phones refuse a lower code, so nothing merged reaches them (#79, #48).
- The paths in the release workflow's `sparse-checkout` before `/.gitignore` decide whether the daily run delivers. Keep extras after that line; `python3 scripts/test_release_workflows.py` from the root checks them.

## Pitfalls

- **Clocks.** An age by the wall clock, compared with work paced by `Thread.sleep`, `postDelayed` or a timed wait, reads the phone's sleep as a stall, because those stop while the processor is suspended. It stopped healthy relays (#777). Measure with `SystemClock.uptimeMillis()`, and hold a wake lock with a time limit for work that must finish.
- A test that waits for a worker thread's POST counter and then reads what the same thread writes in its callback after the POST fails at random (`SupervisionRecoveryTest`). Wait, with a limit, for the callback's outcome.
- Unit tests compile against the SDK's `JSONObject`: `toMap()` fails at `compileDebugUnitTestKotlin` although the JVM library has it. Use `length()` and `get(key)`, as in `NearbyListTest.kt`.
- `catch (e: RuntimeException)` or `runCatching` that returns null without a log is a frequent review finding here. Catch the exact exception and log it.
- Any commit that touches a file in `SETTINGS_FILES` of `ci/publish-release.py`, `RelayConfiguration.kt` among them, marks the build as one a person must install by hand, and the phones do not take it by themselves. Keep a switch that belongs to the app alone out of those files, as `RoamingChoice` does.
- `onAvailable` does not say whether the network roams. Android says it in `onCapabilitiesChanged`, right after. Whatever carries the bond's data waits for that word (`RoamingWatch`), and "not known yet" counts as no.
- A held phone does not announce (no bound cellular, its data limit is used up, or it roams), so a fact sent only on the announce is missing when it is needed most. Send it on the withdraw too: the `withdraw` cases in `docs/leg-report/fixtures.json`.
