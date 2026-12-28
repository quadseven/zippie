# companion/: the iOS relay app

Read the root `AGENTS.md` first. `README.md` here holds the build steps and when the relay starts and stops by itself.

- Without a Mac you cannot build this. CI does it on every pull request: `kit tests` (`swift test` in `ZippieCompanionKit/`) and `app builds`.
- `ZippieCompanion.xcodeproj` and `Frameworks/` are built and not in git. A new file or target goes into `project.yml`.
- Put logic into `ZippieCompanionKit`, which has tests. The app, the tunnel and the widget have none; `CallSiteWiringTests.swift` reads their source to prove that the kit is called.
- Code that reads shared state, awaits and then writes it gets a model test in `ModelTests/`, with a planted bug. `scripts/test-models.sh` runs them, in CI too.
- Source `scripts/setup-gomobile.sh` for the Go tools. A plain `gomobile init` replaces the pinned `gobind` with the newest (#349).
- The `sparse-checkout` paths in the TestFlight workflow and in `app.companion-ios.ci.yml` change together; `python3 scripts/test_release_workflows.py` from the root checks them.

## The system's VPN calls succeed and do nothing

- After `saveToPreferences()` the manager is stale. Call `loadFromPreferences()` before the start, or the start fails with an error that does not say so.
- `stopVPNTunnel()` returns before the tunnel is down, and a start right after it is accepted and ignored. Wait for the disconnect (`waitForDisconnect` in `TunnelController.swift`).
- The on-demand rule starts the relay again after a stop on the router's Wi-Fi (#55). A stop by the owner also switches the rule off.
- The system asks an on-demand probe without the app's pin. Aimed at a pinned HTTPS console it never matches and nothing says so. Probe the plain console port, as `TunnelProfile.routerProbeURL` does.
