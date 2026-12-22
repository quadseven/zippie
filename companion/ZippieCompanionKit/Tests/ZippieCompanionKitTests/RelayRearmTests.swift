import NetworkExtension
import XCTest
@testable import ZippieCompanionKit

/// When the app repairs its own saved profile, and when it must not (#691).
final class RelayRearmTests: XCTestCase {

    private static let pin = "ZgYDZHo+HCK4pCvxqbdMIijYbtJf3AiUyxL/keWQ/Wg="
    private var suite = ""
    private var defaults: UserDefaults!

    override func setUpWithError() throws {
        suite = "zippie.tests.\(UUID().uuidString)"
        defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        relay().write(to: defaults)
        defaults.set("localhost:8788", forKey: "consoleLANHost")
        defaults.set(Self.pin, forKey: "consoleSpkiSha256")
    }

    override func tearDown() {
        defaults.removePersistentDomain(forName: suite)
    }

    private func relay(names: [String] = []) -> RelayConfiguration {
        var c = RelayConfiguration(homeHost: "home.invalid", routerSSIDs: names)
        c.consoleHost = "localhost:8788"
        c.consolePinned = true
        c.announceToken = "tok"
        c.legName = "phone-1a2b"
        return c
    }

    private func manager(_ config: RelayConfiguration) throws -> NETunnelProviderManager {
        let m = NETunnelProviderManager()
        try XCTUnwrap(TunnelProfile(plan: .contribute(config, why: .onTheRouterNetwork))).install(on: m)
        return m
    }

    private func decide(_ m: NETunnelProviderManager?, otherVPN: Bool = false) -> RelayRearm {
        RelayRearm.decide(manager: m, defaults: defaults, otherVPNActive: otherVPN)
    }

    private func assertLeaves(_ decision: RelayRearm, _ why: RelayRearm.LeaveReason,
                              file: StaticString = #filePath, line: UInt = #line) {
        guard case let .leave(got) = decision else {
            return XCTFail("expected it to leave the profile alone", file: file, line: line)
        }
        XCTAssertEqual(got, why, file: file, line: line)
    }

    private func repaired(_ decision: RelayRearm, _ fault: RelayRearm.Fault,
                          file: StaticString = #filePath, line: UInt = #line) throws -> TunnelProfile {
        guard case let .rearm(profile, got) = decision else {
            XCTFail("expected a repair, got \(decision)", file: file, line: line)
            throw XCTSkip("no profile to check")
        }
        XCTAssertEqual(got, fault, file: file, line: line)
        return profile
    }

    func testAProfileThatIsAlreadyRightIsNotSavedAgain() throws {
        assertLeaves(decide(try manager(relay())), .current)
        assertLeaves(decide(try manager(relay(names: ["TravelRouter"]))), .current)
    }

    func testADisabledProfileIsRepaired() throws {
        let m = try manager(relay())
        m.isEnabled = false
        try repaired(decide(m), .disabled).install(on: m)
        XCTAssertTrue(m.isEnabled)
        assertLeaves(decide(m), .current)
    }

    func testADisarmedProfileWithNoOwnersStopIsRepaired() throws {
        let m = try manager(relay())
        TunnelProfile.disarmOnDemand(on: m)
        try repaired(decide(m), .notArmed).install(on: m)
        XCTAssertTrue(m.isOnDemandEnabled)
    }

    /// THE FIELD CASE. The build before this one saved an HTTPS probe that the
    /// system cannot complete, no name, and a Disconnect rule for wifi.
    func testRulesFromTheBuildThatCouldOnlyStopTheRelayAreReplaced() throws {
        let m = try manager(relay())
        let probe = NEOnDemandRuleConnect()
        probe.interfaceTypeMatch = .any
        probe.probeURL = URL(string: "https://localhost:8788/api/status")
        let stop = NEOnDemandRuleDisconnect()
        stop.interfaceTypeMatch = .wiFi
        let rest = NEOnDemandRuleIgnore()
        rest.interfaceTypeMatch = .any
        m.onDemandRules = [probe, stop, rest]

        try repaired(decide(m), .outdatedRules).install(on: m)
        XCTAssertFalse(m.onDemandRules?.contains { $0 is NEOnDemandRuleDisconnect } ?? true)
        assertLeaves(decide(m), .current)
    }

    /// A profile saved before the pin travelled with it. The app's settings
    /// know about the pin, and that is what decides the probe.
    func testAnOlderProfileTakesThePinFromTheSettings() throws {
        var old = relay()
        old.consolePinned = false
        let m = try manager(old)
        try repaired(decide(m), .outdatedRules).install(on: m)
        let connect = try XCTUnwrap(m.onDemandRules?.first as? NEOnDemandRuleConnect)
        XCTAssertEqual(connect.probeURL?.absoluteString, "http://localhost:8787/api/status")
    }

    /// The token and the leg name live only in the profile and the Keychain.
    /// A background repair that dropped them would leave a relay that runs and
    /// cannot announce.
    func testARepairKeepsTheRestOfTheSavedProfile() throws {
        let m = try manager(relay(names: ["TravelRouter"]))
        m.isEnabled = false
        try repaired(decide(m), .disabled).install(on: m)
        let proto = try XCTUnwrap(m.protocolConfiguration as? NETunnelProviderProtocol)
        XCTAssertEqual(RelayConfiguration(providerConfiguration: proto.providerConfiguration),
                       relay(names: ["TravelRouter"]))
    }

    /// Stopped by the owner and lost its rules leave the same profile behind.
    /// Only the stored choice tells them apart.
    func testAnOwnersStopIsLeftAloneWhateverTheProfileLooksLike() throws {
        RelayOwnerStop.record(to: defaults)
        let m = try manager(relay())
        TunnelProfile.disarmOnDemand(on: m)
        assertLeaves(decide(m), .stoppedByOwner)
        m.isEnabled = false
        assertLeaves(decide(m), .stoppedByOwner)
        m.onDemandRules = nil
        assertLeaves(decide(m), .stoppedByOwner)

        RelayOwnerStop.clear(from: defaults)
        _ = try repaired(decide(m), .disabled)
    }

    /// Enabling this profile switches another one off. That is right when a
    /// person taps Start, and wrong when nobody asked.
    func testARunningVPNFromAnotherAppIsNotCutOff() throws {
        let m = try manager(relay())
        m.isEnabled = false
        assertLeaves(decide(m, otherVPN: true), .otherVPNActive)

        // An enabled profile already holds the slot, so arming it takes
        // nothing from anybody.
        m.isEnabled = true
        TunnelProfile.disarmOnDemand(on: m)
        _ = try repaired(decide(m, otherVPN: true), .notArmed)
    }

    /// Before the first unlock after a restart the shared store reads as
    /// empty, and so does an owner's Stop.
    func testSettingsThatCannotBeReadChangeNothing() throws {
        let m = try manager(relay())
        m.isEnabled = false
        defaults.removePersistentDomain(forName: suite)
        assertLeaves(decide(m), .settingsUnreadable)
        assertLeaves(RelayRearm.decide(manager: m, defaults: nil, otherVPNActive: false),
                     .settingsUnreadable)
    }

    func testThereIsNothingToRepairWithoutARelayProfile() throws {
        assertLeaves(decide(nil), .notInstalled)
        let m = NETunnelProviderManager()
        assertLeaves(decide(m), .notARelay)
    }

    func testOtherVPNsAreRecognisedByAnAddressedTunnelInterface() {
        func interface(_ name: String, up: Bool = true, v4: Bool = true) -> InterfaceSnapshot {
            InterfaceSnapshot(name: name, isUp: up, hasIPv4: v4)
        }
        XCTAssertTrue(OtherVPN.isActive([interface("en0"), interface("utun4")]))
        XCTAssertTrue(OtherVPN.isActive([interface("ipsec0")]))
        // iOS keeps its own tunnel interfaces up with no IPv4 address.
        XCTAssertFalse(OtherVPN.isActive([interface("en0"), interface("utun0", v4: false)]))
        XCTAssertFalse(OtherVPN.isActive([interface("utun4", up: false)]))
        XCTAssertFalse(OtherVPN.isActive([interface("en0"), interface("pdp_ip0")]))
    }

    func testTheRefreshIdentifierFollowsTheBundle() {
        XCTAssertEqual(RelayRefresh.identifier(bundleIdentifier: "com.example.companion"),
                       "com.example.companion.relay-refresh")
        XCTAssertEqual(RelayRefresh.identifier(bundleIdentifier: nil),
                       "app.zippie.companion.relay-refresh")
    }
}
