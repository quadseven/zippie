import CryptoKit
import NetworkExtension
import XCTest
@testable import ZippieCompanionKit

final class PrivateAccessTests: XCTestCase {

    // The key pairs of RFC 5903 section 8.1: its initiator is the phone, its
    // responder is home.
    private let phonePrivate = "C88F01F510D9AC3F70A292DAA2316DE544E9AAB8AFE84049C62A9C57862D1433"
    private let phonePublic = "04DAD0B65394221CF9B051E1FECA5787D098DFE637FC90B9EF945D0C3772581180"
        + "5271A0461CDB8252D61F1C456FA3E59AB1F45B33ACCF5F58389E0577B8990BB3"
    private let homePublic = "04D12DFB5289C8D4F81208B70270398C342296970A0BCCB74C736FC7554494BF63"
        + "56FBF3CA366CC23E8157854C13C58D6AAC23F046ADA30F8353E74F33039872AB"

    private func bytes(_ hex: String) -> Data {
        var out = Data()
        var rest = Substring(hex)
        while !rest.isEmpty {
            out.append(UInt8(rest.prefix(2), radix: 16)!)
            rest = rest.dropFirst(2)
        }
        return out
    }

    private func code(_ change: (inout [String: Any]) -> Void = { _ in }) -> String {
        var d: [String: Any] = [
            "zippie_private": 1, "client_id": 7, "home_key": bytes(homePublic).base64EncodedString(),
            "host": "home.example", "port": 51920, "address": "10.0.0.2", // leak-guard-allow: example
            "entries": ["100.64.0.1", "100.64.0.2"], // leak-guard-allow: a standard range
        ]
        change(&d)
        return String(decoding: try! JSONSerialization.data(withJSONObject: d), as: UTF8.self)
    }

    /// The same value as `TestPairKeyEqualsTheValueOpenSSLGives` in
    /// `travel/datapath-go/zippie/pairkey_test.go`, where the OpenSSL command
    /// that made it is written down.
    func testTheAgreedKeyIsTheOneHomeWorksOut() throws {
        let phone = try P256.KeyAgreement.PrivateKey(rawRepresentation: bytes(phonePrivate))
        XCTAssertEqual(phone.publicKey.x963Representation, bytes(phonePublic))
        let home = try P256.KeyAgreement.PublicKey(x963Representation: bytes(homePublic))
        let secret = try phone.sharedSecretFromKeyAgreement(with: home)
        let key = PairKey.derive(secret: secret.withUnsafeBytes { Data($0) }, clientID: 7,
                                 phonePublic: bytes(phonePublic), homePublic: bytes(homePublic))
        XCTAssertEqual(key, bytes("0d0923e076a2b460ffa19422920d1e5899a692e5c901d2feb8569868fc24d8e3"))
    }

    func testACodeIsReadAndSurvivesTheRoundTrip() throws {
        let access = try XCTUnwrap(PrivateAccess(code: code()))
        XCTAssertEqual(access.clientID, 7)
        XCTAssertEqual(access.homeHost, "home.example")
        XCTAssertEqual(access.homePort, 51920)
        XCTAssertEqual(access.homePublicKey, bytes(homePublic))
        XCTAssertEqual(PrivateAccess(code: access.code), access)
    }

    func testACodeThatCouldCarryAnythingElseIsRefused() {
        let bad: [(String, (inout [String: Any]) -> Void)] = [
            ("another version", { $0["zippie_private"] = 2 }),
            ("no client", { $0["client_id"] = 0 }),
            ("a key that is no point", { $0["home_key"] = Data(repeating: 4, count: 65).base64EncodedString() }),
            ("no host", { $0["host"] = "" }),
            ("a host with a port", { $0["host"] = "home.example:1" }),
            ("port 0", { $0["port"] = 0 }),
            ("no entry", { $0["entries"] = [String]() }),
            ("everything", { $0["entries"] = ["0.0.0.0"] }),
            ("a range", { $0["entries"] = ["100.64.0.0/10"] }), // leak-guard-allow: a standard range
            ("an address on the internet", { $0["entries"] = ["198.51.100.1"] }),
            ("a name", { $0["entries"] = ["page.example"] }),
            ("a leading zero", { $0["entries"] = ["010.0.0.1"] }), // leak-guard-allow: example
            ("too many entries", { $0["entries"] = (1...9).map { "100.64.0.\($0)" } }), // leak-guard-allow: as above
            ("its own address", { $0["entries"] = ["10.0.0.2"] }), // leak-guard-allow: example
            ("a public address for the phone", { $0["address"] = "198.51.100.1" }),
        ]
        for (why, change) in bad {
            XCTAssertNil(PrivateAccess(code: code(change)), why)
        }
        XCTAssertNil(PrivateAccess(code: "not json"))
    }

    func testTheTunnelCarriesTheEntriesAndNothingElse() throws {
        let access = try XCTUnwrap(PrivateAccess(code: code()))
        let config = access.clientConfig(frameKey: Data(repeating: 0xAB, count: 32))
        XCTAssertTrue(config.isUsable)
        XCTAssertFalse(config.isFullTunnel)
        XCTAssertEqual(config.routes.map(\.address), access.entries)
        XCTAssertEqual(Set(config.routes.map(\.mask)), ["255.255.255.255"])
        XCTAssertEqual(config.keyHex, String(repeating: "ab", count: 32))
        XCTAssertTrue(config.dnsServers.isEmpty, "the phone's own resolver stays in place")
        // An older home answers no keepalive. Without its routes the tunnel would
        // never see the packet that home does answer.
        XCTAssertFalse(config.releasesRoutesWhenHomeIsSilent)
        XCTAssertTrue(ClientConfig(clientID: 7, keyHex: config.keyHex, homeHost: "home.example",
                                   homePort: 1, tunnelAddress: "198.51.100.2", links: config.links,
                                   routes: [.everything]).releasesRoutesWhenHomeIsSilent)
        // The system refuses a name here.
        XCTAssertEqual(config.tunnelRemoteAddress, "192.0.2.1")
    }

    // MARK: - from the app to the extension

    func testTheRelaysProfileCarriesTheCodeAndNoKey() throws {
        let access = try XCTUnwrap(PrivateAccess(code: code()))
        var relay = RelayConfiguration(homeHost: "relay.example")
        relay.privateAccess = access
        let plan = TunnelPlan.contribute(relay, why: .onTheRouterNetwork)
        let raw = try XCTUnwrap(plan.providerConfiguration)
        XCTAssertFalse(String(describing: raw).contains("key_hex"))
        guard case let .contribute(back, _) = TunnelPlan.installed(
            providerConfiguration: raw, appGroupRelay: nil) else { return XCTFail("not a relay") }
        XCTAssertEqual(back.privateAccess, access)
    }

    func testABrokenCodeDoesNotStopTheRelay() {
        var raw = RelayConfiguration(homeHost: "relay.example").providerConfiguration
        raw[PrivateAccess.profileKey] = "broken"
        guard case let .contribute(back, _) = TunnelPlan.installed(
            providerConfiguration: raw, appGroupRelay: nil) else { return XCTFail("the relay is gone") }
        XCTAssertNil(back.privateAccess)
    }

    func testAwayFromTheRouterItRunsAlone() throws {
        let access = try XCTUnwrap(PrivateAccess(code: code()))
        var relay = RelayConfiguration(homeHost: "relay.example", routerSSIDs: ["router"])
        relay.privateAccess = access
        let away = ModeDecision(proximity: .unreachable)
        let plan = TunnelPlan.decide(away, relay: relay, client: nil)
        XCTAssertEqual(plan, .privateOnly(access))
        let profile = try XCTUnwrap(TunnelProfile(plan: plan))
        XCTAssertNil(profile.onDemandRules, "a rule would keep switching another VPN off")
        XCTAssertEqual(TunnelPlan.installed(providerConfiguration: plan.providerConfiguration,
                                            appGroupRelay: relay), .privateOnly(access))
        relay.privateAccess = nil
        XCTAssertEqual(TunnelPlan.decide(away, relay: relay, client: nil),
                       .contribute(relay, why: .clientModeNotConfigured))
    }

    func testABrokenCodeAloneIsRefused() {
        XCTAssertEqual(TunnelPlan.installed(providerConfiguration: [PrivateAccess.profileKey: "broken"],
                                            appGroupRelay: RelayConfiguration(homeHost: "relay.example")),
                       .refuse(why: .clientConfigurationUnusable))
    }

    // MARK: - what the screen says

    private func leg(_ age: Double, _ rtt: Double?) -> String {
        #"{"paths":{"1":{"rx_age_s":\#(age),"rtt_ms":\#(rtt.map { String($0) } ?? "null")}}}"#
    }

    func testOnlyAnAnswerFromHomeCountsAsConnected() throws {
        var recovery = ClientRouteRecovery()
        let start = Date(timeIntervalSince1970: 1_000)
        func report(_ stats: String, _ seconds: TimeInterval) throws -> ClientRouteRecovery.State? {
            try recovery.observe(statsJSON: stats, at: start.addingTimeInterval(seconds))
            return recovery.reportChange()
        }
        XCTAssertNil(try report(leg(0.1, nil), 0), "a new leg has a fresh clock and no round trip")
        XCTAssertEqual(try report(leg(0.1, 31.5), 2), .capturing)
        XCTAssertNil(try report(leg(0.2, 30), 4), "nothing new")
        XCTAssertNil(try report(leg(6, 30), 10), "silent, but not for the whole interval")
        XCTAssertEqual(try report(leg(16, nil), 20), .released)
        XCTAssertNil(try report(leg(0.1, nil), 22), "a leg that came with a new network proves nothing")
        XCTAssertEqual(try report(leg(0.1, 40), 24), .capturing)
    }

    func testOnlyALockedKeychainIsWorthWaitingFor() {
        XCTAssertTrue(PhoneKey.Failure.keychain(errSecInteractionNotAllowed).endsWithTheFirstUnlock)
        for other in [PhoneKey.Failure.missing, .noSecureHardware, .keychain(errSecMissingEntitlement)] {
            XCTAssertFalse(other.endsWithTheFirstUnlock)
        }
    }

    func testTheStatusSurvivesTheStore() throws {
        let name = "PrivateAccessTests.\(UUID().uuidString)"
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        XCTAssertNil(PrivateAccessStatus.read(from: store))
        for status in [PrivateAccessStatus.keyWorks, .connected, .homeSilent, .failed("why: x")] {
            PrivateAccessStatus.write(status, to: store)
            XCTAssertEqual(PrivateAccessStatus.read(from: store), status)
        }
        PrivateAccessStatus.clear(from: store)
        XCTAssertNil(PrivateAccessStatus.read(from: store))
    }
}
