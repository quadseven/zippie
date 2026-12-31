import XCTest
@testable import ZippieCompanionKit

/// Does anything actually CALL the tested logic.
///
/// WHY A TEST READS SOURCE FILES, WHICH IS NOT NORMAL AND IS NOT PRETENDING TO
/// BE. `ZippieCompanionKit` is the only target `swift test` can compile: the app
/// and the extension need Xcode, the iOS SDK and a gomobile framework, and
/// `app.companion-ios.ci.yml` runs `xcodebuild build` on them - never
/// `xcodebuild test`, because the generated project has no test target. So no
/// executable test in this repository can call `TunnelController.startTunnel`
/// or `PacketTunnelProvider.startTunnel`.
///
/// That gap is not theoretical, it is the entire subject of quadseven/zippie#48.
/// `ClientConfig` shipped with 34 passing tests and had never run once, because
/// the extension READ `providerConfiguration["client"]` and nothing in the tree
/// WROTE it. Every one of those tests would have kept passing forever. The
/// compiler catches a call site that no longer type-checks; nothing catches a
/// call site that quietly stops calling.
///
/// WHAT THIS CAN AND CANNOT PROVE. It proves the call sites still route through
/// the Kit functions that `TunnelProfileTests` exercises, and it fails the
/// moment somebody deletes the call or reintroduces a hand-assembled dictionary
/// beside it. It does NOT prove the app behaves correctly at runtime - only a
/// device does that, and #48 says so. It is a tripwire on one specific
/// regression, priced accordingly.
///
/// Written 2026-08-10 for #48.
final class CallSiteWiringTests: XCTestCase {

    func testTwoSimultaneousNetworkChangesGiveOneAnswer() throws {
        let once = FirstPathUpdate()
        let answer = expectation(description: "resume once")
        answer.assertForOverFulfill = true
        DispatchQueue.concurrentPerform(iterations: 2) { _ in
            if once.take() { answer.fulfill() }
        }
        wait(for: [answer], timeout: 1)
        XCTAssertFalse(once.take())
        let facts = codeOnly(try source("ZippieCompanionApp/NetworkFacts.swift"), commentPrefix: "//")
        let guardIndex = try XCTUnwrap(facts.range(of: "guard first.take() else { return }"))
        let resume = try XCTUnwrap(facts.range(of: "cont.resume(returning:"))
        XCTAssertLessThan(guardIndex.lowerBound, resume.lowerBound)
    }

    func testNearbyRowCallsTheKitSelection() throws {
        let screen = try source("ZippieCompanionApp/Design/BondScreen.swift")
        let model = try source("ZippieCompanionApp/Design/BondModel.swift")
        XCTAssertTrue(screen.contains("ForEach(model.nearbyPeers"))
        XCTAssertTrue(screen.contains("Task { await model.chooseNearby(peer) }"))
        XCTAssertTrue(model.contains("await NearbyLeg.choose(peer,"))
    }

    func testRelayTunnelNeverCapturesPhoneTraffic() throws {
        let provider = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        let inert = provider.components(separatedBy: "static func inertNetworkSettings()").last?
            .components(separatedBy: "return settings").first ?? ""
        XCTAssertEqual(inert.components(separatedBy: "includedRoutes").count - 1, 1)
        XCTAssertTrue(inert.contains("ipv4.includedRoutes = []"))
    }

    func testClientRecoveryIsConnectedToSettingsAndVisibleInApp() throws {
        let client = try source("ZippieCompanionTunnel/ClientTunnel.swift")
        let provider = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        let model = try source("ZippieCompanionApp/Design/BondModel.swift")
        XCTAssertTrue(client.contains("sendKeepalives()"))
        XCTAssertTrue(client.contains("try recovery.observe(statsJSON:"))
        XCTAssertTrue(client.contains("ipv4.includedRoutes = state == .capturing ?"))
        XCTAssertTrue(client.contains("ipv4.excludedRoutes = [NEIPv4Route.default()]"))
        XCTAssertTrue(provider.contains("ClientTunnel.networkSettings(config, state: state)"))
        XCTAssertTrue(model.contains("ClientProtectionStore.isReleased"))
    }

    func testClientRearmsItsLoopbackReadAfterAReceiveError() throws {
        let client = codeOnly(try source("ZippieCompanionTunnel/ClientTunnel.swift"), commentPrefix: "//")
        let read = try XCTUnwrap(client.range(of: "private func readFromDatapath()"))
        let end = try XCTUnwrap(client.range(of: "func statsJSON()", range: read.upperBound..<client.endIndex))
        let body = String(client[read.upperBound..<end.lowerBound])
        assertCalls(body, "ClientDatagramReader.received(", "a receive error ends the read loop")
        let failure = try XCTUnwrap(body.range(of: "retry: { error in"))
        let retry = try XCTUnwrap(body.range(of: "asyncAfter(", range: failure.upperBound..<body.endIndex))
        let nextRead = try XCTUnwrap(body.range(of: "self.readFromDatapath()",
                                               range: retry.upperBound..<body.endIndex))
        XCTAssertTrue(body[retry.upperBound..<nextRead.lowerBound].contains("CellularRelay.canStillReceive("))
        XCTAssertTrue(body[retry.upperBound..<nextRead.lowerBound].contains("self.socket ==="))
        let policy = try source("ZippieCompanionKit/Sources/ZippieCompanionKit/ClientRouteRecovery.swift")
        XCTAssertTrue(policy.contains("ProcessInfo.processInfo.systemUptime"))
    }

    func testFailedClientRouteSettingsReachRecoveryWithoutClaimingProtection() throws {
        let provider = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        let client = try source("ZippieCompanionTunnel/ClientTunnel.swift")
        XCTAssertTrue(provider.contains("if let error {\n                    Self.log.error(\"client route settings refused:"))
        XCTAssertTrue(provider.contains("done(error)"))
        XCTAssertTrue(client.contains("if let error {\n                    Self.log.error(\"client route change failed:"))
        XCTAssertTrue(client.contains("self.appliedRouteState = desired"))
        // The applied state moves only on success, so a refused change is
        // retried by the next probe instead of being recorded as done.
        let probe = client.components(separatedBy: "private func probeHome()").last ?? ""
        let failure = try XCTUnwrap(probe.range(of: "client route change failed:"))
        let success = try XCTUnwrap(probe.range(of: "} else {\n                    self.appliedRouteState = desired"))
        XCTAssertLessThan(failure.lowerBound, success.lowerBound)
    }

    /// The provider name has to be CALLED, from the right place, or every test
    /// of `IspResolver` keeps passing while no phone ever reports a name
    /// (zippie#359). The tunnel owns the resolver for the same reason it owns
    /// the announcer: the lease, and so the name, must outlive the app.
    func testTheTunnelStartsTheResolverAndTheAnnouncerReadsItsCachedName() throws {
        let provider = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        assertCalls(provider, "IspResolver(route: CellularDnsRoute())",
                    "the tunnel's resolver must run over the cellular route")
        assertCalls(provider, "resolver.start()", "nothing starts discovery")
        assertCalls(provider, "ispName: { resolver.name() }",
                    "the announcer must read the cached name, never wait on DNS")
        assertCalls(provider, "ispResolver.stop()", "a stopped relay must stop querying the radio")
    }

    /// Every query leaves over `CellularDnsRoute`, which pins the connection to
    /// the cellular interface. A system resolver or URLSession here would
    /// follow the default route and name the router's ISP instead of the
    /// carrier, and the unit tests could not tell.
    func testIspDiscoveryNeverUsesTheDefaultRoute() throws {
        let resolver = try source("ZippieCompanionKit/Sources/ZippieCompanionKit/IspResolver.swift")
        assertCalls(resolver, "params.requiredInterfaceType = .cellular", "the cellular pin is gone")
        assertCalls(resolver, "using: Self.parameters()", "a query must use the pinned parameters")
        assertDoesNotContain(resolver, "URLSession", "it follows the default route")
        assertDoesNotContain(resolver, "getaddrinfo", "the system resolver follows the default route")
        assertDoesNotContain(resolver, "requiredInterfaceType = .wifi", "it would name the router's ISP")
        // One NWConnection, built with the pinned parameters, and no other.
        XCTAssertEqual(resolver.components(separatedBy: "NWConnection(").count - 1, 1)
    }

    /// `companion/`, found from this file rather than from the working
    /// directory - `swift test` is run from the package directory in CI and
    /// from anywhere at all locally.
    private static let companion: URL = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()   // ZippieCompanionKitTests
        .deletingLastPathComponent()   // Tests
        .deletingLastPathComponent()   // ZippieCompanionKit
        .deletingLastPathComponent()   // companion

    private func source(_ path: String) throws -> String {
        let url = Self.companion.appendingPathComponent(path)
        guard let text = try? String(contentsOf: url, encoding: .utf8) else {
            // Not a skip. A file that moved has to be followed here, or the
            // tripwire silently stops watching the thing it was written for.
            XCTFail("cannot read \(path) - if it moved, move this check with it")
            throw XCTSkip("unreadable")
        }
        return text
    }

    private func assertCalls(_ text: String, _ needle: String, _ why: String,
                             file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertTrue(text.contains(needle), "nothing calls \(needle): \(why)",
                      file: file, line: line)
    }

    private func assertDoesNotContain(_ text: String, _ needle: String, _ why: String,
                                      file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertFalse(text.contains(needle), "\(needle) is back: \(why)",
                       file: file, line: line)
    }

    /// The status screen must count MEMBERSHIP, not the drawing state.
    ///
    /// `LegState` has one slot and spends it on how the row is drawn, so a leg
    /// that is degraded AND carrying is drawn `.degraded`. Counting membership
    /// from that slot made the screen report "Nothing carrying" and "0 of 3
    /// carrying" directly above a row reading "carrying, degraded" with 402 MB
    /// sent - while `BondStatus.carryingCount`, which the telemetry uses, had
    /// the right answer all along.
    ///
    /// Source-text assertions because the app target has no test target (#48).
    /// Crude, and the only tripwire available for this file.
    func testTheStatusScreenCountsCarryingFromTheRouterNotTheDrawingState() throws {
        for path in ["ZippieCompanionApp/Design/BondLegs.swift",
                     "ZippieCompanionApp/Design/BondModel.swift"] {
            let text = try source(path)
            assertDoesNotContain(
                text, "$0.state == .carrying",
                "\(path) is counting membership from LegState again, which "
              + "cannot see a leg that is degraded AND carrying")
        }
        let legs = try source("ZippieCompanionApp/Design/BondLegs.swift")
        assertCalls(legs, "isCarrying: path.isCarrying",
                    "the row is not taking carrying from the router, so the "
                  + "headline and the row can disagree again")
    }

    /// The Kit's own answer, which the screen must not contradict.
    ///
    /// Taken from a real reading: 12% loss, 34 ms, 402 MB sent, 293 MB back.
    func testADegradedLegThatCarriesIsStillCounted() throws {
        let data = try JSONSerialization.data(withJSONObject: [
            "name": "iphone", "state": "degraded", "effective_weight": 100,
            "in_bond": true, "loss_pct": 12.0, "rtt_ms": 34.0,
            "interface": "br-lan", "tier": 1,
        ])
        let leg = try JSONDecoder().decode(BondStatus.Path.self, from: data)

        XCTAssertTrue(leg.isCarrying,
                      "12% loss is a health verdict, not a membership one")
        XCTAssertEqual(leg.stateWord, "carrying, degraded")

        let bond = try JSONDecoder().decode(
            BondStatus.self,
            from: try JSONSerialization.data(withJSONObject: [
                "paths": [["name": "iphone", "state": "degraded",
                           "effective_weight": 100, "in_bond": true,
                           "interface": "br-lan", "tier": 1]],
            ]))
        XCTAssertEqual(bond.carryingCount, 1,
                       "the count the telemetry uses must include it")
    }

    /// The producer. `TunnelController` is the only thing in the app that
    /// installs a VPN profile, and until #48 it assigned the relay's flat
    /// dictionary directly - which is why the client key had no writer.
    func testTheAppInstallsItsProfileThroughTheKit() throws {
        let text = try source("ZippieCompanionApp/TunnelController.swift")
        assertCalls(text, "TunnelPlan.decide(",
                    "the app is choosing its mode somewhere other than the tested decision")
        assertCalls(text, "TunnelProfile(",
                    "the app is building a profile the Kit tests never see")
        assertDoesNotContain(text, ".providerConfiguration =",
                             "the app is assembling a provider dictionary by hand again, "
                           + "which is exactly how the client key came to have no producer")
    }

    /// A stop from the app must disarm on-demand and SAVE before it stops
    /// (#55). `stopTunnel` used to be a bare `stopVPNTunnel()`, and on the
    /// router's wifi the Connect rule answered it by starting the tunnel again
    /// within the second - "Stop relaying" was a restart button. The order is
    /// the point: a save AFTER the stop leaves the same window open.
    func testTheAppDisarmsOnDemandBeforeItStopsTheTunnel() throws {
        let text = try source("ZippieCompanionApp/TunnelController.swift")
        guard let stop = text.range(of: "func stopTunnel()") else {
            return XCTFail("TunnelController.stopTunnel is gone - if it moved, move this check")
        }
        // The body up to the next MARK, which is where `stopTunnel` ends.
        let bodyEnd = text.range(of: "// MARK: - supervision", range: stop.upperBound..<text.endIndex)?.lowerBound
            ?? text.endIndex
        let body = String(text[stop.lowerBound..<bodyEnd])
        guard let disarm = body.range(of: "TunnelProfile.disarmOnDemand(on:") else {
            return XCTFail("stopTunnel no longer disarms on-demand through the Kit: on the "
                         + "router's wifi the tunnel will be started again the moment it stops")
        }
        guard let save = body.range(of: "saveToPreferences()") else {
            return XCTFail("stopTunnel disarms on-demand but never saves it, and an "
                         + "in-memory flag is nothing the system acts on")
        }
        guard let stopCall = body.range(of: "stopVPNTunnel()") else {
            return XCTFail("stopTunnel no longer stops the tunnel at all")
        }
        XCTAssertTrue(disarm.lowerBound < save.lowerBound,
                      "the disarm has to happen before the save, or the save writes the armed rule")
        XCTAssertTrue(save.lowerBound < stopCall.lowerBound,
                      "the save has to land before the stop, or the rule is still armed when "
                    + "the tunnel goes down and the system restarts it")
    }

    /// #691: an owner's Stop is a stored choice. The button records it, a start
    /// clears it, and a stop the app makes for its own reasons does neither.
    func testAnOwnersStopIsStoredByTheButtonAndClearedByAStart() throws {
        let app = codeOnly(try source("ZippieCompanionApp/TunnelController.swift"), commentPrefix: "//")
        XCTAssertEqual(app.components(separatedBy: "RelayOwnerStop.record(").count - 1, 1,
                       "only the owner's own Stop may be recorded as one")
        let stop = try XCTUnwrap(app.range(of: "func stopTunnel()"))
        let helper = try XCTUnwrap(app.range(of: "func disarmAndStop()"))
        let record = try XCTUnwrap(app.range(of: "RelayOwnerStop.record("))
        XCTAssertTrue(stop.lowerBound < record.lowerBound && record.lowerBound < helper.lowerBound)
        let start = try XCTUnwrap(app.range(of: "func startTunnel("))
        let cleared = try XCTUnwrap(app.range(of: "RelayOwnerStop.clear("))
        XCTAssertTrue(start.lowerBound < cleared.lowerBound && cleared.lowerBound < stop.lowerBound)
        // The provider must recognise an automatic stop before it can erase
        // the cooldown. Clearing the owner's choice after waiting loses a real
        // Stop that arrives while the app is suspended.
        let intent = try XCTUnwrap(app.range(of: "RelaySupervisionStore.beginAppRestart("))
        let automatic = try XCTUnwrap(app.range(of: "manager.connection.stopVPNTunnel()",
                                               range: intent.upperBound..<app.endIndex))
        XCTAssertLessThan(intent.lowerBound, automatic.lowerBound)
        let restart = try XCTUnwrap(app.range(of: "await waitForDisconnect("))
        XCTAssertLessThan(automatic.lowerBound, restart.lowerBound)
        XCTAssertNil(app.range(of: "RelayOwnerStop.clear(", range: restart.upperBound..<app.endIndex))

        let ext = codeOnly(try source("ZippieCompanionTunnel/PacketTunnelProvider.swift"), commentPrefix: "//")
        let consume = try XCTUnwrap(ext.range(of: "RelaySupervisionStore.consumeAppRestart("))
        let clear = try XCTUnwrap(ext.range(of: "RelaySupervisionStore.clear("))
        XCTAssertLessThan(consume.lowerBound, clear.lowerBound)
        assertCalls(ext, "RelayOwnerStop.record(", "a Stop from the system settings is overruled at the next launch")
        assertCalls(ext, "RelayOwnerStop.clear(", "a relay that is running still counts as stopped by its owner")
    }

    /// #691: the repair is worth nothing if nobody runs it.
    func testTheProfileIsRepairedWhenTheAppOpensAndInTheBackground() throws {
        let model = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        assertCalls(model, "await tunnel.rearmIfNeeded()", "opening the app leaves a broken profile broken")

        let app = codeOnly(try source("ZippieCompanionApp/ZippieCompanionApp.swift"), commentPrefix: "//")
        assertCalls(app, ".backgroundTask(.appRefresh(RelayRefresh.identifier()))",
                    "nothing handles the background refresh")
        assertCalls(app, "await bond.tunnel.rearmIfNeeded()", "the background refresh repairs nothing")
        assertCalls(app, "BGTaskScheduler.shared.submit(", "no refresh is ever requested")

        let controller = try source("ZippieCompanionApp/TunnelController.swift")
        assertCalls(controller, "RelayRearm.decide(", "the app decides on a repair where no test reaches it")
        assertCalls(controller, "OtherVPN.isActive(", "a repair can cut off another VPN")

        // The system refuses a task whose identifier is not in Info.plist.
        let project = try source("project.yml")
        assertCalls(project, "BGTaskSchedulerPermittedIdentifiers:", "the refresh is not permitted")
        assertCalls(project, "\"$(ZIPPIE_APP_BUNDLE_ID).\(RelayRefresh.suffix)\"",
                    "the permitted identifier is not the one the app registers")
        assertCalls(project, "UIBackgroundModes:", "the refresh needs the fetch mode")
    }

    /// #691: the completion handler lets the system end the process, so a
    /// goodbye that is not awaited before it is a goodbye that may never leave.
    func testTheGoodbyeSaysWhyAndIsWaitedForBeforeTheStopCompletes() throws {
        let ext = codeOnly(try source("ZippieCompanionTunnel/PacketTunnelProvider.swift"), commentPrefix: "//")
        let stop = String(ext[try XCTUnwrap(ext.range(of: "override func stopTunnel(")).lowerBound...])
        let goodbye = try XCTUnwrap(stop.range(of: "await announcer.stop(goodbye, report: .stopped(why))"))
        let done = try XCTUnwrap(stop.range(of: "completionHandler()"))
        XCTAssertLessThan(goodbye.lowerBound, done.lowerBound)
        assertCalls(stop, "ownEnding ?? (supervisedRestart ? .relayFailed : RelayStopReason(reason))",
                    "a relay that ended itself reports the system's reason and not its own")
        // Two call sites since #911, and no more: the goodbye on the way down,
        // and the one withdraw when a phone with no mobile data rests. Counted
        // so a third cannot appear without this failing.
        XCTAssertEqual(ext.components(separatedBy: "announcer.stop(").count - 1, 2)
        assertCalls(stop,
                    "if let goodbye, !alreadyWithdrawn { await announcer.stop(goodbye, report: .stopped(why)) }",
                    "a phone that already withdrew its leg to rest would send a second goodbye")
    }

    /// #691: at the router with the relay down, the app starts it or says why.
    func testTheAppStartsADownRelayAtTheRouterOrReportsWhy() throws {
        let model = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        let local = try XCTUnwrap(model.range(of: "if let local = await localHit {"))
        let remote = try XCTUnwrap(model.range(of: "if let remote = await remoteHit {"))
        assertCalls(String(model[local.lowerBound..<remote.lowerBound]),
                    "await tunnel.startIfDown(atRouter: true)",
                    "only an answer on the LAN address shows that the phone is at the router")
        XCTAssertEqual(model.components(separatedBy: "startIfDown(").count - 1, 1)

        let app = codeOnly(try source("ZippieCompanionApp/ZippieCompanionApp.swift"), commentPrefix: "//")
        assertCalls(app, "RouterPresence.consoleAnswers(Settings.consoleLANHost)",
                    "the background refresh never checks whether the phone is at the router")
        assertCalls(app, "startIfDown(atRouter: atRouter)", "the background refresh never starts the relay")

        let controller = codeOnly(try source("ZippieCompanionApp/TunnelController.swift"), commentPrefix: "//")
        assertCalls(controller, "RelayStart.decide(", "the app decides on a start where no test reaches it")
        assertCalls(controller, "withdraw(announce, report: .stopped(why))", "the reason never leaves the phone")
        assertCalls(controller, "RelayStart.comesUp {", "the wait for a start is out of reach of its tests")
        let start = try XCTUnwrap(controller.components(separatedBy: "func startIfDown(").last?
            .components(separatedBy: "private func reportNotRunning(").first)
        let decided = try XCTUnwrap(start.components(separatedBy: "RelayStart.decide(").first)
        assertCalls(decided, "guard !restarting", "the app's own restart is reported as an owner's Stop")
        assertCalls(decided, "RelayConfiguration.stored(in: shared) != nil",
                    "before the first unlock an owner's Stop reads as absent, and the relay is started")
        assertCalls(decided, "guard installedRelay != nil", "a client profile is started at the router")
        assertDoesNotContain(start, "Task.sleep", "a cancelled sleep turns a wait of its own into a spin")
    }

    /// #691: with no Disconnect rule, this is the only thing that ends the
    /// relay on somebody else's network.
    func testTheExtensionEndsItselfAwayFromTheRouterAndLeavesTheRulesAlone() throws {
        let ext = codeOnly(try source("ZippieCompanionTunnel/PacketTunnelProvider.swift"), commentPrefix: "//")
        assertCalls(ext, "RouterPresence.applies(to:", "the relay never checks whether it is away")
        assertCalls(ext, "RouterPresence.consoleAnswers(", "the check does not use the trusted connection")
        assertCalls(ext, "await presence.record(answered:", "the answers are not counted")
        assertCalls(ext, "endTunnel(.awayFromRouter, because: .wifiChanged)", "the check never ends the tunnel")
        assertCalls(ext, "presence.wouldReconnect(", "a stuck relay is cancelled with nothing to bring it back")
        assertDoesNotContain(ext, "NETunnelProviderManager", "the extension can now change the on-demand rules")
    }

    /// The consumer. The extension used to read the raw key itself and, when it
    /// would not parse, log "falling through to contributor mode" - a phone in a
    /// hotel spending metered data on a bond that cannot hear it.
    func testTheExtensionChoosesItsModeThroughTheKit() throws {
        let text = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        assertCalls(text, "TunnelPlan.installed(",
                    "the extension is deciding its mode ad hoc again")
        assertDoesNotContain(text, "providerConfiguration?[",
                             "the extension is subscripting the provider dictionary directly, "
                           + "so the key it reads is no longer the key the app writes")
        assertDoesNotContain(text, "RelayConfiguration(providerConfiguration:",
                             "the fallback order between the profile and the app group is "
                           + "back in the extension, where no test can reach it")
    }

    /// A leg pinned to a stale device name is refused by the Go datapath with
    /// no error the app can show, and a bond with no legs at all comes up
    /// green carrying nothing.
    func testClientLegsArePinnedToLiveInterfacesBeforeTheyAreAttached() throws {
        let text = try source("ZippieCompanionTunnel/ClientTunnel.swift")
        assertCalls(text, "repinned(using:",
                    "client legs are attached on the device names typed at pairing time")
        assertCalls(text, "LegAdmission.admit(",
                    "a client with no live leg can still start and report itself as a bond")
    }

    /// Private pages: the switch reaches the profile, the tunnel starts them
    /// after the relay and by themselves, and the key never enters the profile.
    func testPrivatePagesAreReachableFromTheScreenToTheTunnel() throws {
        let screen = try source("ZippieCompanionApp/Design/RelayScreen.swift")
        assertCalls(screen, "PrivatePagesSection(locked: editingLocked)", "nobody can turn private pages on")
        let section = try source("ZippieCompanionApp/Design/PrivatePagesSection.swift")
        assertCalls(section, "PhoneKey.loadOrCreate().publicCode", "the phone never makes or shows its key")
        assertCalls(section, ".onAppear { if access != nil { showKey() } }",
                    "merely opening the page shows the key or the message; it never remakes a key")
        assertCalls(section, "PhoneKey.loadOrHeal().publicCode",
                    "only the person's own scan or typed code may heal a damaged key")
        assertCalls(section, "showKey(healing: true)", "the healing form is reached from use(code) alone")
        let keyFile = try source("ZippieCompanionKit/Sources/ZippieCompanionKit/PhoneKey.swift")
        let plain = try XCTUnwrap(keyFile.range(of: "public static func loadOrCreate()"))
        let healing = try XCTUnwrap(keyFile.range(of: "public static func loadOrHeal()"))
        let corrupt = try XCTUnwrap(keyFile.range(of: "catch Failure.corrupt {"))
        let fresh = try XCTUnwrap(keyFile.range(of: "private static func makeNewKey()"))
        XCTAssertLessThan(plain.lowerBound, healing.lowerBound, "the two ways both exist")
        XCTAssertGreaterThan(corrupt.lowerBound, healing.lowerBound,
                             "the corrupt catch is loadOrHeal's alone, loadOrCreate never remakes a damaged key")
        XCTAssertLessThan(corrupt.lowerBound, fresh.lowerBound,
                          "the corrupt catch sits inside loadOrHeal, not in the shared maker")
        let dropped = try XCTUnwrap(keyFile.range(of: "SecItemDelete(item as CFDictionary)"))
        let remade = try XCTUnwrap(keyFile.range(of: "return try makeNewKey()",
                                                 range: dropped.upperBound..<keyFile.endIndex))
        XCTAssertLessThan(dropped.lowerBound, remade.lowerBound,
                          "the dead handle goes before the new key is made")
        let app = codeOnly(try source("ZippieCompanionApp/TunnelController.swift"), commentPrefix: "//")
        assertCalls(app, "config.privateAccess = Settings.privateAccessOn ? Settings.privateAccess : nil",
                    "the switch does not reach the profile")
        assertDoesNotContain(app, "PhoneKey", "the app hands the key to the VPN profile")

        let ext = codeOnly(try source("ZippieCompanionTunnel/PacketTunnelProvider.swift"), commentPrefix: "//")
        assertCalls(ext, "PhoneKey.load().frameKey(for: access)", "the tunnel does not agree the key itself")
        assertDoesNotContain(ext, "loadOrCreate",
                             "the tunnel never makes a key; only the person's own scan heals a damaged one")
        assertDoesNotContain(ext, "loadOrHeal",
                             "the tunnel never heals either; nothing remakes a key on its own")
        assertCalls(ext, "startPrivateAccess(access, done: completionHandler)", "private pages never run alone")
        let client = codeOnly(try source("ZippieCompanionTunnel/ClientTunnel.swift"), commentPrefix: "//")
        let kept = try XCTUnwrap(client.range(of: "guard config.releasesRoutesWhenHomeIsSilent else { return }"))
        let released = try XCTUnwrap(client.range(of: "applyRouteState(desired)"))
        XCTAssertLessThan(kept.lowerBound, released.lowerBound, "a silent home takes the private routes down")
        assertCalls(client, "recovery.reportChange()", "the screen is told by something no test reaches")
        let used = try XCTUnwrap(ext.range(of: "PhoneKey.load().frameKey(for: access)"))
        let said = try XCTUnwrap(ext.range(of: "report(.keyWorks)"))
        XCTAssertLessThan(used.lowerBound, said.lowerBound, "it says the key works before it has used it")
        assertCalls(ext, "endsWithTheFirstUnlock == true", "a relay started before the first unlock never opens them")
        // The relay is up and has said so before anything can go wrong here.
        let relayUp = try XCTUnwrap(ext.range(of: "Self.log.log(\"relay started\")"))
        let added = try XCTUnwrap(ext.range(
            of: "if let access = config.privateAccess { self.addPrivateAccess(access) }"))
        XCTAssertLessThan(relayUp.lowerBound, added.lowerBound)
        assertCalls(ext, "if clientTunnel == nil, ownEnding == nil { RelayOwnerStop.record(to: shared) }",
                    "a relay with private pages beside it no longer stores its owner's Stop (relay modes are the clientTunnel == nil ones; a supervised app restart is main's newer exception and must not record)")
    }

    /// The DNS controller and profile model predated their UI. With no screen
    /// constructing the controller, every unit test stayed green while nobody
    /// could enter a profile or enable it (#25).
    func testNextDNSSettingsAreReachableAndDriveTheSystemController() throws {
        let status = try source("ZippieCompanionApp/Design/BondScreen.swift")
        assertCalls(status, "NextDNSSettingsScreen()",
                    "the NextDNS settings exist but have no user-reachable entry point")

        let settings = try source("ZippieCompanionApp/Design/NextDNSSettingsScreen.swift")
        assertCalls(settings, "DNSSettingsController(",
                    "the settings screen never reaches the iOS DNS settings API")
        assertCalls(settings, "if await controller.apply(profile)",
                    "the editor can persist a profile the system refused")
        assertCalls(settings, "Settings.nextDNSProfileID =",
                    "the profile ID is not persisted for the next launch")
        assertCalls(settings, "Settings.nextDNSDeviceName =",
                    "the per-person device name is not persisted")
        assertCalls(settings, "controller.apply(profile)",
                    "saving the fields never enables the configured resolver")
        assertCalls(settings, ".onChange(of: scenePhase)",
                    "status stays stale after the user enables DNS in iOS Settings")
        assertCalls(settings, "controller.status.detail",
                    "the screen words status itself, so the tested preemption text never shows")

        let entitlements = try source("ZippieCompanionApp/ZippieCompanion.entitlements")
        assertCalls(entitlements, "<string>dns-settings</string>",
                    "NEDNSSettingsManager compiles but the signed app cannot use it")
    }

    /// SUPERVISION IS THE MECHANISM MOST LIKELY TO GO INERT AND LEAST LIKELY TO
    /// BE NOTICED. Its whole subject is a relay that looks fine, so a
    /// supervisor that stopped being called would present exactly as a relay
    /// that was never wedged - and the fault it exists for was live for an
    /// unknown number of days before anybody read the router's `rtt_ms: null`
    /// and understood what it meant.
    ///
    /// `RelaySupervisionTests` proves the decision. These prove somebody asks
    /// it, and that the two answers are carried out rather than computed and
    /// dropped.
    func testBothSupervisorsActuallyAskTheKitAndActOnTheAnswer() throws {
        let ext = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        assertCalls(ext, "RelaySupervision.evaluate(",
                    "the extension no longer watches its own datapath, so a relay that "
                  + "holds its socket and never services it is invisible again")
        assertCalls(ext, "superviseSelf(since:",
                    "supervision is defined in the extension and never reaches the heartbeat, "
                  + "which is the only thing that runs with nobody holding the phone")
        assertCalls(ext, "cancelTunnelWithError(",
                    "the extension computes a remedy it never carries out - the exact shape "
                  + "of a mechanism that is unit-tested and has never run")
        assertCalls(ext, "RelaySupervisionStore.recordRemedy(",
                    "nothing records the attempt, so the cooldown is empty and a wedge that "
                  + "reproduces on restart cancels the tunnel every 75 seconds forever")

        let app = try source("ZippieCompanionApp/TunnelController.swift")
        assertCalls(app, "RelaySupervision.evaluate(",
                    "the app decides for itself whether the relay is wedged, which is how "
                  + "#44 shipped a sentence no test could reach")
        assertCalls(app, "connection.connectedDate",
                    "the app is judging silence without an anchor, or inventing one - a "
                  + "tunnel started by an on-demand rule has no other start time")
        assertCalls(app, "await waitForDisconnect(",
                    "the restart starts the tunnel before the stop has landed, so the call "
                  + "succeeds and nothing restarts (trap 7)")

        // The reason has to reach a human. A supervisor that holds in silence
        // is the failure this whole type was written to stop repeating.
        let screen = try source("ZippieCompanionApp/Design/RelayScreen.swift")
        assertCalls(screen, "await tunnel.supervise()",
                    "nothing on the screen ever runs a supervision pass")
        assertCalls(screen, "pass.remedy.why",
                    "supervision decides in silence - the operator sees a relay reading "
                  + "Ready and no explanation of why nothing is being done")
    }

    /// The cellular Disconnect rule cannot be asserted by running code here:
    /// NEOnDemandRuleInterfaceType.cellular is iOS-ONLY and this package's own
    /// tests compile for macOS, where the case does not exist. (.ethernet is
    /// the mirror image - macOS-only - and writing it here passed every local
    /// check before failing the iOS app build.) So its presence is read from
    /// the source instead, or dropping it would silently leave the tunnel
    /// running on cellular all day after the phone leaves the router.
    func testTheCellularDisconnectRuleStillExistsForIOS() throws {
        let text = try source("ZippieCompanionKit/Sources/ZippieCompanionKit/TunnelProfile.swift")
        XCTAssertTrue(text.contains("#if os(iOS)"),
                      "the iOS-only rule must stay behind a platform guard")
        // Matched on the ASSIGNMENT, not on a variable name - renaming the
        // local should not read as deleting the rule.
        XCTAssertTrue(text.contains("interfaceTypeMatch = .cellular"),
                      "a phone that walks away from the router onto cellular must "
                    + "still be disconnected")
        // CODE ONLY. The first version of this check failed on the comment
        // that warns against the very thing it forbids - a text tripwire that
        // cannot tell an instruction from a prohibition is worse than none.
        let code = text.split(separator: "\n")
            .filter { !$0.trimmingCharacters(in: .whitespaces).hasPrefix("//") }
            .joined(separator: "\n")
        XCTAssertFalse(code.contains("interfaceTypeMatch = .ethernet"),
                       "'ethernet' is unavailable in iOS and fails the app build")
    }

    func testProjectDoesNotLinkTheExternalReportingSDK() throws {
        let project = try source("project.yml")
        assertDoesNotContain(project, "dd-sdk-ios", "no target should resolve the retired SDK")
    }

    func testAppUsesUnifiedLoggingForConnectRequestsAndStatusChanges() throws {
        let logs = try source("ZippieCompanionApp/Observability.swift")
        let controller = try source("ZippieCompanionApp/TunnelController.swift")
        assertCalls(logs, "import OSLog", "connect diagnostics belong in the unified log")
        assertCalls(controller, "Observability.tunnelConnectRequested()", "log the request before it can fail")
        assertCalls(controller, "Observability.tunnelStatus(", "log the status observed by the controller")
    }

    func testTunnelKeepsStartupAnnounceAndHeartbeatDiagnostics() throws {
        let tunnel = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        assertCalls(tunnel, "Self.log.log(\"relay started\")", "startup should remain visible locally")
        assertCalls(tunnel, "Self.log.log(\"announced as a leg", "a successful announce should be visible")
        assertCalls(tunnel, "Self.log.error(\"router refused the announcement", "a refusal should be visible")
        assertCalls(tunnel, "await reporter.noteAnnounce(", "the outcome has to travel in the relay report")
        assertCalls(tunnel, "await before?.value", "a later outcome must not be overtaken by an earlier one")
        assertCalls(tunnel, "await reporter.begin()", "without it no outcome is ever kept")
        assertCalls(tunnel, "guard running else { return }", "an outcome that arrives after the stop writes no report")
        assertCalls(tunnel, "guard !resting else { return }", "a late outcome writes a resting phone back as awake")
        assertCalls(tunnel, "await reporter.flush()", "the app still needs the App Group heartbeat")
    }

    private func codeOnly(_ text: String, commentPrefix: String) -> String {
        text.split(separator: "\n", omittingEmptySubsequences: false)
            .filter { !$0.trimmingCharacters(in: .whitespaces).hasPrefix(commentPrefix) }
            .joined(separator: "\n")
    }

    /// #65: an observed path change must actually reach the datapath, not
    /// only a log line (#64 shipped the observation; this is the fix on top
    /// of it). And the two other guarantees the issue asked for by name:
    /// contributor mode carries none of this, and the startup refusal for an
    /// unpinnable config was not lost in the refactor that introduced it.
    func testAnObservedPathChangeActuallyRebuildsLegs() throws {
        let text = try source("ZippieCompanionTunnel/ClientTunnel.swift")
        assertCalls(text, "rebuildLegs()",
                    "observed(_:) no longer rebuilds legs - an Ethernet insertion would "
                  + "log a transition and change nothing")
        assertCalls(text, "ClientConfig.rebuildPlan(from: pinnedLinks, to: resolved.links)",
                    "rebuildLegs() no longer asks the Kit's tested diff for what to add "
                  + "or remove")
        assertCalls(text, "datapath?.removeLink(pathID)",
                    "a leg whose interface disappeared is never told to the datapath - "
                  + "its socket would sit there stale")
        assertCalls(text, "guard admission.isStartable else { throw ClientTunnelError.noLegs }",
                    "client mode no longer refuses a config with no pinnable leg at "
                  + "startup")
    }

    func testContributorModeCarriesNoClientPathRebuildMachinery() throws {
        let text = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        // `NWPathMonitor` used to be on this list. Since #911 the contributor
        // path watches the system's own cellular path, because that message is
        // what tells a phone with no mobile data to rest. What must stay out
        // is client mode's machinery for rebuilding legs from a path change -
        // and the one monitor that IS here has to be the cellular one, not a
        // second watch of the default route.
        for needle in ["rebuildLegs", "ClientConfig.rebuildPlan"] {
            assertDoesNotContain(text, needle,
                                "the contributor path picked up client mode's path-rebuild "
                              + "machinery - these two modes must stay independent")
        }
        XCTAssertEqual(text.components(separatedBy: "NWPathMonitor(").count - 1, 1,
                       "the contributor path should carry exactly one path monitor")
        assertCalls(text, "NWPathMonitor(requiredInterfaceType: .cellular)",
                    "the path monitor is not the cellular one, so it would watch the default "
                  + "route and never see mobile data at all")
    }

    /// #244 rule 3, and the one acceptance criterion that is a build
    /// configuration rather than a behaviour: the widget's colours must come
    /// from the GENERATED tokens, so a change to `design/tokens.json` moves the
    /// widget along with the hub and Android.
    ///
    /// This is a trap with a live history. `Tokens.generated.swift` sat in the
    /// app target since 2026-08-06 with zero call sites anywhere in the repo -
    /// the app drew from Theme.swift's hand-authored `Ink`, which had already
    /// drifted from the token source. So "the widget shares Theme.swift with
    /// the app" is not evidence of anything: both halves can drift together and
    /// pass every check.
    ///
    /// Both halves are asserted. The file has to be IN the widget target, or the
    /// `Ink.gen_*` names do not resolve and the app build is red; and the view
    /// has to actually use them, or the file is shipped and ignored.
    func testTheWidgetDrawsWithTheGeneratedTokensAndHasThemInItsTarget() throws {
        let spec = try source("project.yml")
        guard let start = spec.range(of: "\n  ZippieCompanionWidgetExtension:") else {
            return XCTFail("ZippieCompanionWidgetExtension target is gone from project.yml - "
                         + "if it moved, move this check")
        }
        // To the end of the file: the widget target is the last top-level key.
        let block = codeOnly(String(spec[start.lowerBound..<spec.endIndex]), commentPrefix: "#")
        assertCalls(block, "ZippieCompanionApp/Design/Tokens.generated.swift",
                    "the widget target cannot see the generated tokens, so a token change moves "
                  + "the hub and Android but leaves the home screen behind")

        let view = try source("ZippieCompanionWidget/RelayWidgetView.swift")
        assertCalls(view, "Ink.gen_live",
                    "the widget's accent is the whole product signal; if it is not the generated "
                  + "one, the surface people believe without opening anything is the one "
                  + "surface a token change will miss")
        assertCalls(view, "Ink.gen_primary", "widget text is not taking the generated token")
        assertCalls(view, "Ink.gen_ground", "the widget background is not taking the generated token")
        // Hand-authored siblings would compile - they are in the same extension
        // - so this is the half the compiler cannot catch.
        assertDoesNotContain(codeOnly(view, commentPrefix: "//"), "Ink.live",
                             "the widget is back on Theme.swift's hand-authored accent, which has "
                           + "drifted from design/tokens.json")
        assertDoesNotContain(codeOnly(view, commentPrefix: "//"), "Ink.primary",
                             "the widget is back on Theme.swift's hand-authored text colour")
    }

    /// A widget that cannot see the bond shows the this-phone row forever, and
    /// the failure is invisible: the row is still correct, just less of it. So
    /// both ends of the handoff are pinned - the app must WRITE the record, and
    /// the provider must READ it.
    ///
    /// Without the writer this would look exactly like a working widget, which
    /// is the same shape as #48's `ClientConfig`: 34 passing tests and a value
    /// with no producer.
    func testTheAppPublishesTheBondSnapshotTheWidgetReads() throws {
        let model = try source("ZippieCompanionApp/Design/BondModel.swift")
        assertCalls(model, "WidgetBondStore.write(",
                    "nothing writes the bond snapshot, so the medium size can only ever show the "
                  + "this-phone row and the widget looks fine while being half-blind")
        assertCalls(model, "WidgetBondStore.clear(",
                    "a console that stops answering leaves the last good bond on disk, and the "
                  + "widget's own staleness gate then ages it out slowly instead of saying at "
                  + "once that the bond is unobservable")

        let provider = try source("ZippieCompanionWidget/RelayWidgetProvider.swift")
        assertCalls(provider, "WidgetBondStore.read(from: defaults)",
                    "the provider never reads what the app writes, so the two halves of the "
                  + "handoff can drift apart with nothing failing")
        assertCalls(provider, "WidgetTimeline.entries(",
                    "the provider is assembling content somewhere other than the tested function")
    }

    func testRelayReporterUsesChangeGatedFlushPolicy() throws {
        let tunnel = try source("ZippieCompanionTunnel/PacketTunnelProvider.swift")
        assertCalls(tunnel, "RelayStatusFlushPolicy()",
                    "the tunnel reporter is no longer using the tested change-gated flush policy")
        assertCalls(tunnel, "RelayStatusStore.writeIfNeeded(",
                    "the tunnel reporter is writing UserDefaults unconditionally on every heartbeat")
    }

    func testAppGatesForegroundPollingAndCachesLocalAddress() throws {
        let app = try source("ZippieCompanionApp/ZippieCompanionApp.swift")
        assertCalls(app, "@Environment(\\.scenePhase)",
                    "the app is not observing scenePhase to pause background polling")
        assertCalls(app, "bond.setSceneActive(",
                    "scenePhase changes do not reach BondModel")

        let model = try source("ZippieCompanionApp/Design/BondModel.swift")
        assertCalls(model, "ForegroundPollingGate()",
                    "BondModel is not using the tested foreground polling gate")
        assertCalls(model, "LocalAddressCache(",
                    "BondModel is not caching the local addresses off the 1 Hz tick")
        assertCalls(model, "{ LocalAddress.localIPv4s() }",
                    "BondModel does not ask for every local address")
        assertCalls(model, "localIPs: localIPs",
                    "the rows are not judged with every local address")
    }

    func testBondModelReusesWinningStatusURLAndGuardsInFlightPolls() throws {
        let model = try source("ZippieCompanionApp/Design/BondModel.swift")
        let code = codeOnly(model, commentPrefix: "//")
        assertCalls(code, "BondSeriesFetcher()",
                    "BondModel is not using the tested BondSeriesFetcher helper")
        assertCalls(code, "seriesFetcher.fetch(",
                    "BondModel.refreshSeries is not delegating to BondSeriesFetcher.fetch")
        assertCalls(code, "guard !isBondFetchInFlight else { return }",
                    "BondModel.refreshBondIfDue lacks an in-flight guard against overlapping polls")
        assertCalls(code, "defer { isBondFetchInFlight = false }",
                    "BondModel.refreshBondIfDue must clear isBondFetchInFlight on every exit path")
        assertCalls(code, "private nonisolated static func first(",
                    "BondModel.first(of:timeout:) should stay nonisolated static")
        assertDoesNotContain(code, "for candidate in Settings.consoleCandidates",
                             "BondModel.refreshSeries is back to looping sequentially over LAN-first candidates")
    }

    func testResumeInvalidatesConsoleWriteTokenCacheAndRelayHeaderBindsVerdictOnce() throws {
        let model = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        let resumeStart = try XCTUnwrap(model.range(of: "case .resume:"))
        let pauseStart = try XCTUnwrap(model.range(of: "case .pause:", range: resumeStart.upperBound..<model.endIndex))
        let resumeBlock = String(model[resumeStart.lowerBound..<pauseStart.lowerBound])
        assertCalls(resumeBlock, "ConsoleWriteToken.shared.invalidateCache()",
                    "BondModel.setSceneActive(_:) must invalidate the cached token on foreground resume")

        let relay = codeOnly(try source("ZippieCompanionApp/Design/RelayScreen.swift"), commentPrefix: "//")
        let headerStart = try XCTUnwrap(relay.range(of: "private var header: some View"))
        let verdictStart = try XCTUnwrap(relay.range(of: "private var verdict: RelayVerdict",
                                                     range: headerStart.upperBound..<relay.endIndex))
        let headerBlock = String(relay[headerStart.lowerBound..<verdictStart.lowerBound])
        assertCalls(headerBlock, "let currentVerdict = verdict",
                    "RelayScreen.header should evaluate verdict once per render")
        assertCalls(headerBlock, "currentVerdict.headline",
                    "RelayScreen.header headline should read the bound currentVerdict")
        assertCalls(headerBlock, "currentVerdict.detail(",
                    "RelayScreen.header detail should read the bound currentVerdict")
        assertDoesNotContain(headerBlock, "Text(verdict.",
                             "RelayScreen.header is evaluating verdict twice per render again")
    }

    // Replay 710-pass1: a second tap during start or stop must see a busy
    // model until the first operation completes, including on a failed start.
    // ForegroundRelayToggleTests and companion/ModelTests run the switch
    // itself; this proves that the screen has no second one of its own.
    func testForegroundToggleReservesTheRelayBeforeSuspending() throws {
        let screen = codeOnly(try source("ZippieCompanionApp/Design/RelayScreen.swift"), commentPrefix: "//")
        let toggle = try XCTUnwrap(screen.components(separatedBy: "func toggleForeground()").last)
        assertCalls(toggle, "try await bond.toggleForeground { foregroundRelayFromForm() }",
                    "the button must go through the kit's guarded switch")
        assertCalls(screen, "!bond.foregroundChanging", "the button must be off while the relay changes")
        assertDoesNotContain(screen, "bond.foregroundRelay =", "the screen writes the slot past the guard")
        assertDoesNotContain(screen, "bond.foregroundChanging =", "the screen writes the guard itself")
        let model = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        assertCalls(model, "ObservableObject, ForegroundRelaySlot", "the shared model must hold the slot")
    }

    /// #710: the Relay screen renders fault history through `RelayFaultLines`,
    /// and Diagnostics takes carrying and leg name from the same relay verdict
    /// as the Relay screen.
    func testRelayScreenUsesRelayFaultLinesAndDiagnosticsSharesTheRelayVerdict() throws {
        let relay = codeOnly(try source("ZippieCompanionApp/Design/RelayScreen.swift"), commentPrefix: "//")
        assertCalls(relay, "RelayFaultLines.of(shownStats.faults,",
                    "RelayScreen is not rendering fault history through RelayFaultLines")
        assertCalls(relay, "line.alarming ? .warning : .plain",
                    "RelayScreen is not separating current faults from settled history")
        assertCalls(relay, "let run = bond.screenRelayRun", "Relay must use the shared run state")
        assertCalls(relay, "return bond.relayVerdict(run: run, report: tunnel.report)",
                    "RelayScreen is not sharing the relay verdict with Diagnostics")

        let bond = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        assertCalls(bond, "snapshot?.routerSeesNothing(legName: legName, now: now)",
                    "the app never checks the phone's leg")
        assertCalls(bond, "routerSeesNothing: noReply",
                    "the router's observation never reaches the phone")
        assertCalls(bond, "hasToken: tunnel.activeRelay?.hasAnnouncementToken ?? true",
                    "a missing profile is not proof of an absent token")
        assertCalls(bond, "let verdict = relayVerdict(run: screenRelayRun, report: tunnel.report)",
                    "Diagnostics must use the same run state and report as Relay")
        assertCalls(bond, "measured.withRelay(verdict: verdict, legName: legName)",
                    "BondModel.diagnostics is not applying the shared relay verdict and leg name")
        assertCalls(bond, ".withRelayReport(latestReport(including: tunnel.report))",
                    "Diagnostics is not reading announce and bytes from the relay report")
        assertCalls(bond, "LegName.stored(in: defaults)",
                    "BondModel.legName is not reading the persisted leg name without minting")

        let diag = codeOnly(try source("ZippieCompanionApp/Design/DiagnosticsScreen.swift"), commentPrefix: "//")
        assertCalls(diag, "bond.diagnostics(from: model.diagnostics)",
                    "DiagnosticsScreen is not overlaying the live relay verdict")

        let status = codeOnly(try source("ZippieCompanionApp/Design/BondScreen.swift"), commentPrefix: "//")
        assertCalls(status, "DiagnosticsScreen(\n",
                    "BondScreen must construct DiagnosticsScreen")
        assertCalls(status, "bond: model,",
                    "BondScreen is not passing BondModel into DiagnosticsScreen")
        assertCalls(status, "tunnel: model.tunnel,",
                    "BondScreen is not passing TunnelController into DiagnosticsScreen")
    }

    // MARK: - a phone with no mobile data rests (#911)

    /// The rule is `MobileDataOffer` and its tests are beside it. What cannot
    /// be executed here is the extension that has to FEED it and CARRY OUT its
    /// two effects, so that half is read from the source: a rest that leaves
    /// one thing ticking keeps every test in the Kit green while the phone
    /// goes on spending its radio on a leg nobody can use.
    func testTheTunnelRestsOnTheSystemsOwnWordAndOffersAgainWithoutATap() throws {
        let ext = codeOnly(try source("ZippieCompanionTunnel/PacketTunnelProvider.swift"), commentPrefix: "//")
        let gate = codeOnly(try source("ZippieCompanionTunnel/MobileDataGate.swift"), commentPrefix: "//")

        // THE INPUT IS THE SYSTEM'S OWN NETWORK MESSAGE, and it reaches the
        // rule with the count of datagrams home has sent back.
        assertCalls(ext, "NWPathMonitor(requiredInterfaceType: .cellular)",
                    "nothing watches the cellular path")
        assertCalls(ext, "let available = path.status == .satisfied",
                    "only a satisfied cellular path means mobile data")
        assertCalls(ext, "await gate.mobileData(available)",
                    "the path message never reaches the rule")
        // In the order the system said them: two messages a moment apart each
        // start a task, and "lost" applied after "available" would leave the
        // phone resting with mobile data in reach and no message to correct it.
        assertCalls(ext, "_ = await previous?.value",
                    "two path messages can reach the rule out of order")
        assertCalls(gate, "rule.mobileData(available, at: seconds(), homeReplies: replies)",
                    "the gate does not feed the rule")
        assertCalls(gate, "rule.mobileData(true, at: seconds(), homeReplies: replies)",
                    "a message that finds the hold over and says mobile data is back does "
                  + "not make the phone offer itself again")
        assertCalls(gate, "let replies = await relay.currentStats().downDatagrams",
                    "the rule is not given the relay's own count of answers from home")
        assertCalls(ext, "await gate.homeReplies(stats.downDatagrams)",
                    "the heartbeat does not tell the rule what home has answered")
        assertCalls(gate, "rule.homeReplies(count)", "the gate drops the heartbeat's count")

        // THE HOLD IS ONE SLEEP, re-armed from the rule, and cancelled the
        // moment the phone is not holding any more.
        assertCalls(gate, "rule.holdEnds(at: seconds())", "the hold is not armed from the rule")
        assertCalls(gate, "Task.sleep(until: deadline, clock: ContinuousClock())",
                    "the hold is not one sleep on a clock that keeps running while the phone sleeps")
        assertCalls(gate, "rule.holdExpired(at: seconds())", "waking does not ask the rule")
        assertCalls(gate, "cancelHold()", "a hold timer outlives the hold")

        // REST: everything that sends or ticks stops, then ONE report says so.
        let restStart = try XCTUnwrap(ext.range(of: "private func restForNoMobileData("))
        let restEnd = try XCTUnwrap(ext.range(of: "private func offerAgain(",
                                               range: restStart.upperBound..<ext.endIndex))
        let rest = String(ext[restStart.lowerBound..<restEnd.lowerBound])
        for needle in ["heartbeat?.cancel()", "presenceWatch?.cancel()", "ispResolver.stop()",
                       "await relay.stop()",
                       "await announcer.stop(announce, report: LegReport.from(stats))",
                       "await reporter.setResting(true)", "await reporter.flush()"] {
            assertCalls(rest, needle, "a resting phone leaves it running or unsaid")
        }
        let withdraw = try XCTUnwrap(rest.range(of: "await announcer.stop(announce, report: LegReport.from(stats))"))
        let said = try XCTUnwrap(rest.range(of: "await reporter.setResting(true)"))
        XCTAssertLessThan(withdraw.lowerBound, said.lowerBound,
                          "the report must not claim the phone is resting before the leg is withdrawn")
        assertDoesNotContain(rest, "Task.sleep", "a resting phone waits on something")
        assertDoesNotContain(rest, "Timer", "a resting phone keeps a timer")
        XCTAssertEqual(rest.components(separatedBy: "announcer.stop(").count - 1, 1,
                       "a rest must withdraw the leg exactly once")

        // OFFER: every one of them starts again, and nothing waits for a tap.
        let offerStart = restEnd
        let offerEnd = try XCTUnwrap(ext.range(of: "private func startHeartbeat(",
                                                range: offerStart.upperBound..<ext.endIndex))
        let offer = String(ext[offerStart.lowerBound..<offerEnd.lowerBound])
        for needle in ["resting.withLock { $0 = false }", "await reporter.setResting(false)",
                       "try await relay.start { _ in }",
                       "await startLeg(relay: relay, config: config, presence: presence)",
                       "startHeartbeat(relay: relay, config: config, presence: presence,"] {
            assertCalls(offer, needle, "a phone whose mobile data came back does not start it again")
        }

        let legStart = try XCTUnwrap(ext.range(of: "private func startLeg(",
                                               range: offerEnd.upperBound..<ext.endIndex))
        let legEnd = try XCTUnwrap(ext.range(of: "private func startWatchingMobileData(",
                                             range: legStart.upperBound..<ext.endIndex))
        let leg = String(ext[legStart.lowerBound..<legEnd.lowerBound])
        for needle in ["resolver.start()", "await self.announcer.start(announce,",
                       "if RouterPresence.applies(to: config) {",
                       "self.presenceWatch = self.watchForRouter(config, presence)"] {
            assertCalls(leg, needle, "an offered phone leaves it stopped")
        }

        let beatStart = offerEnd
        let beatEnd = try XCTUnwrap(ext.range(of: "private func startLeg(",
                                               range: beatStart.upperBound..<ext.endIndex))
        let beat = String(ext[beatStart.lowerBound..<beatEnd.lowerBound])
        assertCalls(beat, "heartbeat = Task { [weak self] in", "the heartbeat is not started again")
        assertCalls(beat, "await gate.homeReplies(stats.downDatagrams)",
                    "the heartbeat that just started does not feed the rule")

        // THE PACE (#911): judged first, named in the report that is written
        // next, and then waited for. A fixed sleep would undo it.
        var from = beat.startIndex
        for needle in ["pace.beat(at: (clock.now - origin) / .seconds(1), totalBytes: stats.upBytes + stats.downBytes)",
                       "self?.ispResolver.setIdle(pace.isIdle)",
                       "await reporter.setEvery(pace.every)",
                       "await reporter.flush()",
                       "await relay.pause(for: pace.every, orUntilBytes: pace.busyAtBytes)"] {
            from = try XCTUnwrap(beat.range(of: needle, range: from..<beat.endIndex),
                                 "missing or out of order: \(needle)").upperBound
        }
        assertDoesNotContain(beat, "Task.sleep", "the heartbeat waits a fixed time")
        assertCalls(ext, "if available { resolver.networkChanged() }",
                    "an idle leg keeps the old network's name for a quarter of an hour")
        // The announcement and its lease do not know the pace.
        assertDoesNotContain(leg, "pace", "an idle leg announces slower")
        XCTAssertEqual(LegAnnouncer.renewInterval, 15)
        XCTAssertEqual(LegAnnouncer.leaseSeconds, 45)

        // A heartbeat pass that was already under way when the hold ran out
        // must not judge a relay that is being stopped on purpose.
        assertCalls(ext, "guard !resting.withLock({ $0 }) else { return }",
                    "a heartbeat pass in flight during a rest can still cancel the tunnel")

        // The way down waits for anything already under way, and stops the
        // system's word.
        assertCalls(ext, "pathMonitor?.cancel()", "a stopped tunnel keeps watching the cellular path")
        assertCalls(ext, "await gate?.shutdown()",
                    "a rest or an offer under way can finish after the stop and leave things running")
        assertCalls(gate, "guard draining else { return }",
                    "shutdown returns while somebody else is still carrying out a rest or an offer")
    }

    /// A screen that asks in a loop does so only while the app is in front
    /// (#911). `.task` alone ends with the view, not with the app.
    func testEveryScreenThatAsksInALoopStopsInTheBackground() throws {
        for (file, loops) in [("RelayScreen", 2), ("PrivatePagesSection", 1), ("LegHistory", 1)] {
            let screen = codeOnly(try source("ZippieCompanionApp/Design/\(file).swift"), commentPrefix: "//")
            let gated = "        .task(id: scenePhase) {\n            guard scenePhase == .active else { return }\n"
            XCTAssertEqual(screen.components(separatedBy: gated).count - 1, loops, file)
            assertDoesNotContain(screen, ".task {", "\(file) asks on in the background")
        }
        let model = codeOnly(try source("ZippieCompanionApp/Design/BondModel.swift"), commentPrefix: "//")
        assertCalls(model, "case .pause:\n            stopPolling()", "the first screen asks on in the background")
    }

    /// The sentence and its colour. `RelayVerdict` says it; the screen has to
    /// render it as a state rather than a fault, because a phone with no
    /// mobile data resting is exactly what it should be doing.
    func testTheRelayScreenSaysRestingWithoutTheFaultColour() throws {
        XCTAssertEqual(RelayVerdict.resting.headline, "No cell signal, resting")
        XCTAssertFalse(RelayVerdict.resting.isDownLeg)
        XCTAssertFalse(RelayVerdict.resting.isCarryingLeg)

        let verdict = codeOnly(try source("ZippieCompanionKit/Sources/ZippieCompanionKit/RelayVerdict.swift"),
                               commentPrefix: "//")
        assertCalls(verdict, "case .resting:             return \"No cell signal, resting\"",
                    "the row text is not the exact sentence")

        let screen = codeOnly(try source("ZippieCompanionApp/Design/RelayScreen.swift"), commentPrefix: "//")
        let headerStart = try XCTUnwrap(screen.range(of: "private var header: some View"))
        let headerEnd = try XCTUnwrap(screen.range(of: "private var verdict: RelayVerdict",
                                                   range: headerStart.upperBound..<screen.endIndex))
        let header = String(screen[headerStart.lowerBound..<headerEnd.lowerBound])
        assertCalls(header, "currentVerdict.headline", "the headline is not the verdict's")
        assertDoesNotContain(header, "Ink.down", "the headline is painted as a fault")

        // The Cellular row says the same thing the headline does, in the
        // ordinary colour; the fault colour is left to a phone that is trying
        // and failing.
        assertCalls(screen, "private var resting: Bool { shownReport?.resting ?? false }",
                    "the screen cannot tell a resting report from any other")
        let rowStart = try XCTUnwrap(screen.range(of: "private var cellularRow: some View"))
        let rowEnd = try XCTUnwrap(screen.range(of: "private var endpointNote:",
                                               range: rowStart.upperBound..<screen.endIndex))
        let row = String(screen[rowStart.lowerBound..<rowEnd.lowerBound])
        let restingBranch = row.components(separatedBy: "} else {").first ?? ""
        assertCalls(restingBranch, "Readout(label: \"Cellular\", value: \"resting\", tone: Ink.primary)",
                    "the resting row is not said, or not in the ordinary colour")
        assertDoesNotContain(restingBranch, "Ink.down", "the resting row is painted as a fault")
        assertCalls(row, "Ink.down", "a phone that is trying and failing lost its fault colour")
        let numbers = screen.components(separatedBy: "private var numbers: some View").last?
            .components(separatedBy: "private var cellularRow: some View").first ?? ""
        assertCalls(numbers, "cellularRow", "the row is not the one the screen shows")
    }

}
