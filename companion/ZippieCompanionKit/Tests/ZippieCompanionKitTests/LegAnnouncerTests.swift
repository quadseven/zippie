import Network
import XCTest
@testable import ZippieCompanionKit

/// Announcing replaces a static config entry, and the tests are about the ways
/// that can silently not happen.
final class LegAnnouncerTests: XCTestCase {

    private func config(host: String = "192.0.2.7:8787",
                        token: String = "tok",
                        port: UInt16 = 51999) -> LegAnnouncer.Config {
        .init(consoleHost: host, token: token, name: "operator-iphone",
              label: "iPhone (Verizon)", listenPort: port)
    }

    private func announcer(_ handler: @escaping (URLRequest) -> (Int, Data)) -> LegAnnouncer {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        StubProtocol.handler = handler
        return LegAnnouncer(session: URLSession(configuration: cfg))
    }

    func testStatusClientUsesSavedLANEndpoint() async throws {
        let name = UUID().uuidString
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        let settings = ConsoleSettings(store: store)
        settings.lanHost = "10.99.42.17:9443" // leak-guard-allow: synthetic private endpoint for LAN validation
        let saved = ConsoleSettings(store: store)
        let endpoint = try XCTUnwrap(saved.candidates.first.flatMap { URL(string: $0.url) })
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        let session = URLSession(configuration: cfg)
        defer {
            session.invalidateAndCancel()
            StubProtocol.handler = nil
        }
        StubProtocol.handler = { request in
            XCTAssertEqual(request.url?.absoluteString, "https://10.99.42.17:9443/api/status") // leak-guard-allow: synthetic private endpoint for LAN validation
            return (200, Data("{}".utf8))
        }
        let result = await BondStatusClient.fetch(url: endpoint, session: session)
        _ = try result.get()
    }

    /// NO ADDRESS IS NOT AN ERROR, and it must not announce a wrong one. Off a
    /// local network there is nothing the router could dial.
    func testWithoutALocalAddressNothingIsAnnounced() async {
        var called = false
        let a = announcer { _ in called = true; return (200, Data("{}".utf8)) }
        let outcome = await a.announce(config(), address: nil)
        XCTAssertFalse(called, "it announced with no address to announce")
        if case .refused = outcome {} else { XCTFail("expected refused, got \(outcome)") }
    }

    func testAnAnnouncementCarriesEverythingTheRouterNeeds() async throws {
        var seen: [String: Any] = [:]
        let a = announcer { req in
            XCTAssertEqual(req.url?.absoluteString, "https://192.0.2.7:8787/api/legs/announce")
            if let b = req.httpBodyData,
               let o = try? JSONSerialization.jsonObject(with: b) as? [String: Any] { seen = o }
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        _ = await a.announce(config(), address: "10.99.0.151")

        XCTAssertEqual(seen["name"] as? String, "operator-iphone")
        XCTAssertEqual(seen["host"] as? String, "10.99.0.151")
        XCTAssertEqual(seen["port"] as? Int, 51999)
        XCTAssertEqual(seen["label"] as? String, "iPhone (Verizon)")
        XCTAssertNotNil(seen["lease_s"], "no lease requested, so the router would use its default")
    }

    func testAnnouncementReportsActualDatagramsWithoutPrivateDetails() async throws {
        var stats = CellularRelay.Stats()
        stats.listenerState = "ready"
        stats.lastRouterInboundAt = Date(timeIntervalSince1970: 0)
        XCTAssertNil(stats.relayFields["first_ms"])
        XCTAssertEqual(stats.relayFields["from_router"] as? Int, 0)
        stats.receivedRouterDatagram(at: Date(timeIntervalSince1970: 1))
        stats.receivedRouterDatagram(at: Date(timeIntervalSince1970: 2))
        stats.refusedRouter(.hostPort(host: .ipv6(IPv6Address("::ffff:192.0.2.8")!), port: 1234))
        stats.errors = 1
        stats.lastError = "up: private message"
        let a = announcer { req in
            let data = req.httpBodyData ?? Data()
            XCTAssertFalse(String(decoding: data, as: UTF8.self).contains("private message"))
            XCTAssertFalse(String(decoding: data, as: UTF8.self).contains("192.0.2.8"))
            let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            let row = body?["relay_stats"] as? [String: Any]
            XCTAssertEqual(row?["from_router"] as? Int, 2)
            XCTAssertEqual(row?["listener"] as? String, "ready")
            XCTAssertEqual(row?["first_ms"] as? Int, 1000)
            XCTAssertEqual(row?["last_ms"] as? Int, 2000)
            XCTAssertEqual(row?["refused"] as? Int, 1)
            XCTAssertEqual(row?["refused_source"] as? String, "ipv6-mapped")
            XCTAssertEqual(row?["errors"] as? Int, 1)
            XCTAssertEqual(row?["last_error"] as? String, "up")
            return (200, Data("{}".utf8))
        }
        _ = await a.announce(config(), address: "192.0.2.9", stats: stats)
    }

    func testTheBearerTokenIsSent() async {
        var auth: String?
        let a = announcer { req in
            auth = req.value(forHTTPHeaderField: "Authorization")
            return (200, Data("{}".utf8))
        }
        _ = await a.announce(config(token: "s3cret"), address: "10.99.0.151")
        XCTAssertEqual(auth, "Bearer s3cret")
    }

    /// The router says exactly which field it refused. Replacing that with a
    /// friendlier sentence loses the only actionable part.
    func testTheRoutersOwnRefusalSurvives() async {
        let a = announcer { _ in
            (400, Data(#"{"error":"host must be a private IPv4 address on this LAN"}"#.utf8))
        }
        let outcome = await a.announce(config(), address: "8.8.8.8")
        guard case let .refused(msg) = outcome else { return XCTFail("expected refused") }
        XCTAssertTrue(msg.contains("private IPv4"), "lost the router's reason: \(msg)")
    }

    func testABadTokenIsReportedAsRefusedNotUnreachable() async {
        let a = announcer { _ in (401, Data(#"{"error":"bad or missing bearer token"}"#.utf8)) }
        let outcome = await a.announce(config(), address: "10.99.0.151")
        guard case let .refused(msg) = outcome else { return XCTFail("expected refused") }
        XCTAssertTrue(msg.contains("token"))
    }

    /// A router that is not there is a different state from one that said no,
    /// and conflating them sends someone to check the wrong thing.
    func testAnUnreachableRouterIsDistinctFromARefusal() async {
        let a = announcer { _ in (0, Data()) }
        let outcome = await a.announce(config(), address: "10.99.0.151")
        if case .unreachable = outcome {} else { XCTFail("expected unreachable, got \(outcome)") }
    }

    func testWithdrawNamesTheLeg() async {
        var seen: [String: Any] = [:]
        var path = ""
        let a = announcer { req in
            path = req.url?.path ?? ""
            if let b = req.httpBodyData,
               let o = try? JSONSerialization.jsonObject(with: b) as? [String: Any] { seen = o }
            return (200, Data(#"{"withdrawn":true}"#.utf8))
        }
        await a.withdraw(config())
        XCTAssertEqual(path, "/api/legs/withdraw")
        XCTAssertEqual(seen["name"] as? String, "operator-iphone")
    }

    /// The renewal interval must be comfortably inside the lease, or two
    /// missed announcements drop the leg.
    func testRenewalIsWellInsideTheLease() {
        XCTAssertLessThan(LegAnnouncer.renewInterval * 2, LegAnnouncer.leaseSeconds,
                          "two missed renewals would expire the lease")
    }

    func testAnUnconfiguredAnnouncerRefusesRatherThanCrashing() async {
        let a = announcer { _ in (200, Data("{}".utf8)) }
        for c in [config(host: ""), config(token: ""), config(port: 0)] {
            let outcome = await a.announce(c, address: "10.99.0.151")
            if case .refused = outcome {} else { XCTFail("expected refused for \(c)") }
        }
    }

    // MARK: - the provider name (zippie#359)

    private func announcedBody(ispName: String?) async -> [String: Any] {
        var seen: [String: Any] = [:]
        let a = announcer { req in
            if let b = req.httpBodyData,
               let o = try? JSONSerialization.jsonObject(with: b) as? [String: Any] { seen = o }
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        _ = await a.announce(config(), address: "192.0.2.151", ispName: ispName)
        return seen
    }

    func testAnAnnouncementCarriesTheProviderNameWhenOneIsKnown() async {
        let seen = await announcedBody(ispName: "Example-Broadband")
        XCTAssertEqual(seen["isp_name"] as? String, "Example-Broadband")
        XCTAssertEqual(seen["name"] as? String, "operator-iphone", "the rest of the body is unchanged")
        XCTAssertEqual(seen["host"] as? String, "192.0.2.151")
    }

    func testAnAnnouncementWithoutANameOmitsTheKeyEntirely() async {
        let seen = await announcedBody(ispName: nil)
        XCTAssertNil(seen["isp_name"], "an absent name must be absent, not null or empty")
        XCTAssertNotNil(seen["lease_s"])
    }

    func testAProviderNameIsTrimmedBeforeItIsSent() async {
        let seen = await announcedBody(ispName: "  Example Provider\n")
        XCTAssertEqual(seen["isp_name"] as? String, "Example Provider")
    }

    /// The router refuses the WHOLE announce for a bad `isp_name`. Losing a
    /// display label must never cost the lease, so a name it would refuse is
    /// not sent at all, and the announcement still goes out.
    func testANameTheRouterWouldRefuseIsDroppedAndTheLeaseStillRenews() async {
        for bad in [String(repeating: "a", count: 65), "Réseau", "bad\u{7}name", "   ", ""] {
            let seen = await announcedBody(ispName: bad)
            XCTAssertNil(seen["isp_name"], "sent \(bad.debugDescription)")
            XCTAssertEqual(seen["name"] as? String, "operator-iphone", "the announcement itself was lost")
        }
    }

    /// ACCEPTANCE: a slow or dead resolver must not delay the announce
    /// cadence. The resolver below never answers; the first announcement still
    /// goes out at once, without a name, and the loop is not waiting on it.
    func testAHungResolverDoesNotDelayTheAnnouncement() async {
        let resolver = IspResolver(route: ScriptedRoute(hang: true), queryDeadline: 30, refreshInterval: 3600)
        resolver.start()
        defer { resolver.stop() }

        let announced = expectation(description: "announced")
        announced.assertForOverFulfill = false
        let seen = Locked<[String: Any]>([:])
        let a = announcer { req in
            if let b = req.httpBodyData,
               let o = try? JSONSerialization.jsonObject(with: b) as? [String: Any],
               o["host"] != nil { _ = seen.exchange(o) }
            announced.fulfill()
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        let began = Date()
        await a.start(config(), address: { "192.0.2.151" }, ispName: { resolver.name() })
        await fulfillment(of: [announced], timeout: 3)
        XCTAssertLessThan(Date().timeIntervalSince(began), 3, "the announcement waited on DNS")
        await a.stop(config())

        let body = seen.exchange([:])
        XCTAssertEqual(body["host"] as? String, "192.0.2.151")
        XCTAssertNil(body["isp_name"])
    }

    /// The renewal reads the cache at each announcement, so a name that arrives
    /// after the first one rides the next renewal and no extra request.
    func testARenewalCarriesTheNameTheResolverHasByThen() async {
        let route = ScriptedRoute()
        route.answer(IspDns.typeA, "myip.opendns.com", ["203.0.113.9"])
        route.answer(IspDns.typePTR, IspDns.reversed("203.0.113.9", suffix: "in-addr.arpa"),
                     ["cust-1.example-broadband.net"])
        let resolver = IspResolver(route: route, queryDeadline: 2, refreshInterval: 3600)
        await resolver.refresh()

        let announced = expectation(description: "announced")
        announced.assertForOverFulfill = false
        let seen = Locked<[String: Any]>([:])
        let a = announcer { req in
            if let b = req.httpBodyData,
               let o = try? JSONSerialization.jsonObject(with: b) as? [String: Any],
               o["host"] != nil { _ = seen.exchange(o) }
            announced.fulfill()
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        await a.start(config(), address: { "192.0.2.151" }, ispName: { resolver.name() })
        await fulfillment(of: [announced], timeout: 3)
        await a.stop(config())

        XCTAssertEqual(seen.exchange([:])["isp_name"] as? String, "Example-Broadband")
    }

    /// #911: a phone with no mobile data withdraws its leg and then sends
    /// nothing at all - not a renewal, not a second goodbye - for as long as it
    /// rests. Ten minutes at the real cadence is forty renewals; at the test
    /// cadence it is forty short ones, which is the same statement about the
    /// loop made in two seconds instead of ten minutes.
    func testARestingPhoneWithdrawsOnceAndThenSendsNothingForTenMinutes() async {
        let interval = 0.05
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        let seen = Locked<[String]>([])
        StubProtocol.handler = { req in
            let path = req.url?.path ?? ""
            _ = seen.exchange(seen.exchange([]) + [path])
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        defer { StubProtocol.handler = nil }
        let a = LegAnnouncer(session: URLSession(configuration: cfg), renewInterval: interval)

        await a.start(config(), address: { "192.0.2.151" })
        try? await Task.sleep(nanoseconds: 200_000_000)
        XCTAssertFalse(seen.exchange([]).isEmpty, "the renewal loop never ran, so the stop proves nothing")

        await a.stop(config(), report: LegReport(state: "cellular_not_ready",
                                                  reason: "cellular_unusable"))
        // Four renewal intervals of quiet before the count is read, so a
        // renewal that was already on the wire when the stop was called has
        // finished and is counted here rather than mistaken for one sent
        // during the ten minutes below.
        try? await Task.sleep(nanoseconds: 200_000_000)
        let atStop = seen.exchange([])
        XCTAssertEqual(atStop.filter { $0 == "/api/legs/withdraw" }.count, 1)
        // A renewal already on the wire when the stop was called is not one
        // sent after it, and the loop is sequential, so there is at most one.
        XCTAssertLessThanOrEqual(atStop.filter { $0 == "/api/legs/announce" }.count, 1,
                                 "a renewal was sent after the withdraw")

        let renewals = 600.0 / LegAnnouncer.renewInterval
        try? await Task.sleep(nanoseconds: UInt64(renewals * interval * 1_000_000_000))
        XCTAssertEqual(seen.exchange([]), [], "a resting phone sent something")
    }
}

/// Captures the body, which URLProtocol otherwise strips into a stream.
final class StubProtocol: URLProtocol {
    nonisolated(unsafe) static var handler: ((URLRequest) -> (Int, Data))?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let (code, data) = Self.handler?(request) ?? (200, Data())
        if code == 0 {
            client?.urlProtocol(self, didFailWithError: URLError(.cannotConnectToHost))
            return
        }
        let resp = HTTPURLResponse(url: request.url!, statusCode: code,
                                   httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

extension URLRequest {
    /// httpBody is nil once URLSession converts it to a stream.
    var httpBodyData: Data? {
        if let b = httpBody { return b }
        guard let s = httpBodyStream else { return nil }
        s.open(); defer { s.close() }
        var out = Data(); var buf = [UInt8](repeating: 0, count: 4096)
        while s.hasBytesAvailable {
            let n = s.read(&buf, maxLength: buf.count)
            if n <= 0 { break }
            out.append(buf, count: n)
        }
        return out
    }
}
