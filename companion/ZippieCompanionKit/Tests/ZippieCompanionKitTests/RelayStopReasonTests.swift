import NetworkExtension
import XCTest
@testable import ZippieCompanionKit

/// A stopped relay says why, once, in words the router and the hub share (#691).
final class RelayStopReasonTests: XCTestCase {

    private let now = Date(timeIntervalSince1970: 1_000_000)

    private func stoppedFixtures() throws -> [NSDictionary] {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<5 { url.deleteLastPathComponent() }
        let data = try Data(contentsOf: url.appendingPathComponent("docs/leg-report/fixtures.json"))
        let all = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        return try XCTUnwrap(all["stopped"] as? [[String: Any]]).map {
            NSDictionary(dictionary: try XCTUnwrap($0["report"] as? [String: Any]))
        }
    }

    /// Both ways round, so neither side can gain a word the other lacks.
    func testEveryReasonIsInTheSharedVocabularyAndNoneIsMissing() throws {
        let sent = RelayStopReason.allCases.map { NSDictionary(dictionary: LegReport.stopped($0).json) }
        XCTAssertEqual(Set(sent), Set(try stoppedFixtures()))
    }

    func testTheSystemsReasonsBecomeOurWords() {
        let expected: [(NEProviderStopReason, RelayStopReason)] = [
            (.userInitiated, .stoppedByOwner),
            (.superceded, .otherVPNActive),
            (.configurationDisabled, .otherVPNActive),
            (.noNetworkAvailable, .wifiChanged),
            (.unrecoverableNetworkChange, .wifiChanged),
            (.configurationFailed, .configurationChanged),
            (.configurationRemoved, .configurationChanged),
            (.providerFailed, .relayFailed),
            (.connectionFailed, .relayFailed),
            (.authenticationCanceled, .relayFailed),
            (.idleTimeout, .stoppedBySystem),
            (.sleep, .stoppedBySystem),
            (.appUpdate, .stoppedBySystem),
        ]
        for (system, ours) in expected {
            XCTAssertEqual(RelayStopReason(system), ours, "reason \(system.rawValue)")
        }
    }

    // MARK: - the goodbye

    private let config = LegAnnouncer.Config(consoleHost: "192.0.2.7:8788", token: "tok",
                                             name: "phone", label: "Phone", listenPort: 51999)

    private func session() -> URLSession {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        return URLSession(configuration: cfg)
    }

    func testTheGoodbyeCarriesTheReasonAndABareOneStaysBare() async throws {
        var sent: [[String: Any]] = []
        StubProtocol.handler = { request in
            XCTAssertEqual(request.url?.path, "/api/legs/withdraw")
            let body = request.httpBodyData ?? Data()
            sent.append((try? JSONSerialization.jsonObject(with: body) as? [String: Any]) ?? [:])
            return (200, Data("{}".utf8))
        }
        defer { StubProtocol.handler = nil }
        let announcer = LegAnnouncer(session: session())
        await announcer.stop(config, report: .stopped(.otherVPNActive))
        await announcer.withdraw(config)

        XCTAssertEqual(sent.count, 2)
        let report = try XCTUnwrap(sent[0]["leg_report"] as? [String: Any])
        XCTAssertEqual(NSDictionary(dictionary: report),
                       NSDictionary(dictionary: LegReport.stopped(.otherVPNActive).json))
        XCTAssertNil(sent[1]["leg_report"])
    }

    /// The system waits for the extension to finish stopping. A router that
    /// has gone must not hold that up.
    func testAGoodbyeNobodyAnswersIsGivenUpAtItsLimit() async {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [SilentProtocol.self]
        let announcer = LegAnnouncer(session: URLSession(configuration: cfg))
        let started = Date()
        await announcer.stop(config, report: .stopped(.wifiChanged), within: 0.3)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        XCTAssertLessThan(LegAnnouncer.goodbyeLimit, 4, "longer than the request's own timeout")
    }

    // MARK: - starting from the app

    private func decide(installed: Bool = true, running: Bool = false, atRouter: Bool = true,
                        ownerStopped: Bool = false, otherVPN: Bool = false,
                        lastTriedAt: Date? = nil) -> RelayStart {
        RelayStart.decide(installed: installed, running: running, atRouter: atRouter,
                          ownerStopped: ownerStopped, otherVPNActive: otherVPN,
                          lastTriedAt: lastTriedAt, now: now)
    }

    func testARelayThatIsDownAtTheRouterIsStarted() {
        XCTAssertEqual(decide(), .start)
    }

    func testNothingHappensAwayFromTheRouterOrWhileItRunsOrBeforeSetup() {
        XCTAssertEqual(decide(atRouter: false), .nothing)
        XCTAssertEqual(decide(running: true), .nothing)
        XCTAssertEqual(decide(installed: false), .nothing)
    }

    func testAnOwnersStopAndAnotherVPNAreReportedAndNotOverruled() {
        XCTAssertEqual(decide(ownerStopped: true), .report(.stoppedByOwner))
        XCTAssertEqual(decide(otherVPN: true), .report(.otherVPNActive))
        XCTAssertEqual(decide(ownerStopped: true, otherVPN: true), .report(.stoppedByOwner))
    }

    func testItIsNotTriedAgainOnEveryPoll() {
        XCTAssertEqual(decide(lastTriedAt: now.addingTimeInterval(-5)), .nothing)
        XCTAssertEqual(decide(ownerStopped: true, lastTriedAt: now.addingTimeInterval(-5)), .nothing)
        XCTAssertEqual(decide(lastTriedAt: now.addingTimeInterval(-RelayStart.retryInterval)), .start)
        XCTAssertEqual(decide(lastTriedAt: now.addingTimeInterval(600)), .start)
    }

    // MARK: - waiting for the start

    @MainActor
    private final class Asked {
        var times = 0
        func up(from first: Int) -> Bool {
            times += 1
            return times >= first
        }
    }

    @MainActor
    func testAStartIsWaitedForUntilItIsUpOrTheLimit() async {
        let asked = Asked()
        let up = await RelayStart.comesUp(within: 5, askingEvery: 0.01) { asked.up(from: 3) }
        XCTAssertEqual(up, true)
        XCTAssertEqual(asked.times, 3)
        let never = await RelayStart.comesUp(within: 0.05, askingEvery: 0.01) { false }
        XCTAssertEqual(never, false)
    }

    /// The system cancels a background refresh that runs out of time.
    @MainActor
    func testACancelledWaitEndsAtOnceAndBlamesNobody() async {
        let asked = Asked()
        let waiting = Task { @MainActor in
            await RelayStart.comesUp(within: 5, askingEvery: 0.01) { asked.up(from: .max) }
        }
        waiting.cancel()
        let result = await waiting.value
        XCTAssertNil(result)
        XCTAssertLessThanOrEqual(asked.times, 1)
    }
}

/// Accepts a request and never answers it.
private final class SilentProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {}
    override func stopLoading() {}
}
