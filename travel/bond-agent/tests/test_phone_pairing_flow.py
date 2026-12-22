"""The contributor screen and the tunnel use the same protected credential."""

from pathlib import Path


APP = Path(__file__).resolve().parents[3] / "companion" / "ZippieCompanionApp"


def test_first_run_shows_the_router_form_before_start_and_uses_one_confirmation():
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    first_run = screen.split("if showPairing {", 1)[1].split("} else {", 1)[0]
    assert (
        first_run.index("routerConsole")
        < first_run.index("endpoint")
        < first_run.index("routerNetworks")
        < first_run.index("control")
    )
    assert "Scan router QR code" in screen
    assert 'SecureField("Router write token"' in screen
    assert '"Pair and start"' in screen
    start = screen.split("private func startBackground()", 1)[1].split("private func persist(", 1)[
        0
    ]
    assert start.index("configFromForm()") < start.index("pairing.confirm(")
    assert "ConsoleWriteToken.shared.save(" in start
    assert "await tunnel.startTunnel(" in start
    assert "ConsoleWriteToken.shared.read()" in (APP / "TunnelController.swift").read_text()
    scan = screen.split("private func loadSetup(", 1)[1].split("\n    }", 1)[0]
    assert 'tokenEntry = ""' in scan
    assert "save(" not in scan and "startBackground()" not in scan


def test_wifi_rejoin_scope_is_reviewed_and_checked_on_the_installed_profile():
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    start = screen.split("private func startBackground()", 1)[1].split("private func persist(", 1)[
        0
    ]
    # A start needs no wifi name: the system finds the router by asking its
    # console, over a probe it can complete (#691).
    assert "routerSSIDs.isEmpty" not in start and "allowProbeOnlyStart" not in screen
    scan = screen.split("private func loadSetup(", 1)[1].split("\n    }", 1)[0]
    assert "setup.rejoinNetworks(existing: formRouterSSIDs, sameRouter: sameRouter)" in scan
    assert "tunnel.armedRouterSSIDs" in screen
    controller = (APP / "TunnelController.swift").read_text()
    install = controller.split("func startTunnel(with", 1)[1].split("func stopTunnel()", 1)[0]
    assert (
        install.index("try await m.loadFromPreferences()")
        < install.index("TunnelProfile.armedRouterSSIDs(on: m)")
        < install.index("Set(armedRouterSSIDs) != Set(relay.routerSSIDs)")
        < install.index("try m.connection.startVPNTunnel()")
    )


def test_rejected_wifi_scope_disarms_the_saved_profile_before_returning():
    controller = (APP / "TunnelController.swift").read_text()
    refusal = controller.split("Set(armedRouterSSIDs) != Set(relay.routerSSIDs)", 1)[1].split(
        "\n            }", 1
    )[0]
    # Not stopTunnel(): that stores the stop as the owner's own choice.
    assert refusal.index("await disarmAndStop()") < refusal.index("return")
    stop = controller.split("func stopTunnel()", 1)[1].split("// MARK: - supervision", 1)[0]
    assert (
        stop.index("TunnelProfile.disarmOnDemand(on: m)")
        < stop.index("try await m.saveToPreferences()")
        < stop.index("try await m.loadFromPreferences()")
        < stop.index("onDemandArmed = m.isOnDemandEnabled")
        < stop.index("m.connection.stopVPNTunnel()")
    )
    assert "if onDemandArmed" in stop


def test_running_profile_explains_a_skipped_announcement_even_after_saving_a_token():
    controller = (APP / "TunnelController.swift").read_text()
    profile = controller.split("var activeRelay:", 1)[1].split("\n    }", 1)[0]
    assert "status == .connected" in profile and "status == .connecting" in profile
    assert "status == .reasserting" in profile
    assert "TunnelPlan.installed(" in profile and "case let .contribute(" in profile
    assert "ConsoleWriteToken" not in profile
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    header = screen.split("private var header:", 1)[1].split("\n    }", 1)[0]
    assert "tunnel.activeRelay?.announcementIssue" in header
    assert "issue?.headline" in header and "issue?.detail" in header
    extension = (APP.parent / "ZippieCompanionTunnel" / "PacketTunnelProvider.swift").read_text()
    skipped = extension.split("else if let issue = config.announcementIssue", 1)[1].split("}", 1)[0]
    assert "issue.headline" in skipped and "config.announceToken" not in skipped


def test_profile_token_and_router_reachability_both_inform_the_relay_verdict():
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    model = (APP / "Design" / "BondModel.swift").read_text()
    verdict = model.split("func relayVerdict(", 1)[1].split("\n    }", 1)[0]
    assert "ConsoleWriteToken" not in verdict
    assert "hasToken: tunnel.activeRelay?.hasAnnouncementToken ?? false" in verdict
    assert "routerReachable: !checkFailed" in verdict
    assert "return bond.relayVerdict(run: run, report: tunnel.report)" in screen
    assert "return RelayVerdict.evaluate(" not in screen


def test_status_and_relay_consult_the_same_profile_even_before_opening_relay():
    model = (APP / "Design" / "BondModel.swift").read_text()
    screen = (APP / "Design" / "RelayScreen.swift").read_text()
    entry = (APP / "ZippieCompanionApp.swift").read_text()
    assert "let tunnel = TunnelController()" in model
    resume = model.split("case .resume:", 1)[1].split("case .pause:", 1)[0]
    assert "await tunnel.rearmIfNeeded()" in resume
    controller = (APP / "TunnelController.swift").read_text()
    repair = controller.split("func rearmIfNeeded()", 1)[1].split("\n    }", 1)[0]
    assert repair.index("await refresh()") < repair.index("RelayRearm.decide(")
    assert "RelayScreen(bond: bond, tunnel: bond.tunnel)" in entry
    assert "@ObservedObject var tunnel: TunnelController" in screen
    assert "TunnelController()" not in screen
    local = model.split("private var localVerdict:", 1)[1].split("\n    }", 1)[0]
    assert "relayVerdict(" in local
