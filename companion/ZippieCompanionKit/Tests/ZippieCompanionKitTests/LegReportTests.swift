import Network
import XCTest
@testable import ZippieCompanionKit

/// The relay says what state its leg is in and why. The vocabulary is defined
/// once in docs/leg-report/ and these tests read the same fixtures the router,
/// the hub and the Android app read, so a rename fails every layer together.
final class LegReportTests: XCTestCase {

    private let now = Date(timeIntervalSince1970: 1_000_000)

    private func fixtures() throws -> [String: Any] {
        // Tests/ZippieCompanionKitTests/<file> -> repository root is five up.
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<5 { url.deleteLastPathComponent() }
        let data = try Data(contentsOf: url.appendingPathComponent("docs/leg-report/fixtures.json"))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func validReports() throws -> [(String, [String: Any])] {
        try XCTUnwrap(fixtures()["valid"] as? [[String: Any]]).map {
            ($0["name"] as! String, $0["report"] as! [String: Any])
        }
    }

    /// Cellular up, listening, the router heard a second ago, home answered as well.
    private func stats(listener: String = "ready", cellular: Bool = true, up: Int = 1,
                       replyAgo: TimeInterval? = 1, inboundAgo: TimeInterval? = 1, unansweredAgo: TimeInterval? = nil,
                       lastError: String? = nil, budget: String? = nil) -> CellularRelay.Stats {
        var s = CellularRelay.Stats()
        s.listenerState = listener
        s.cellularReady = cellular
        s.upDatagrams = up
        s.lastRouterInboundAt = inboundAgo.map { now.addingTimeInterval(-$0) }
        s.lastHomeReplyAt = replyAgo.map { now.addingTimeInterval(-$0) }
        s.unansweredSince = unansweredAgo.map { now.addingTimeInterval(-$0) }
        s.lastError = lastError
        s.budgetExhausted = budget
        return s
    }

    private func report(_ s: CellularRelay.Stats) -> LegReport { LegReport.from(s, now: now) }

    func testEveryStateTheAppCanSendIsInTheSharedVocabulary() throws {
        let valid = try validReports().map { NSDictionary(dictionary: $0.1) }
        let sent = [
            stats(), stats(up: 0, inboundAgo: nil), stats(cellular: false),
            stats(cellular: false, lastError: "cellular lost; the relay is not carrying"),
            stats(up: 0, replyAgo: nil, unansweredAgo: 26), stats(listener: "failed"), stats(budget: "day cap spent"),
        ].map { NSDictionary(dictionary: report($0).json) }
        for json in sent {
            XCTAssertTrue(valid.contains { $0.isEqual(json) }, "not in docs/leg-report/fixtures.json: \(json)")
        }
    }

    func testTheReportIsTheFixturesOwnShape() throws {
        for (name, fixture) in try validReports() {
            let built = LegReport(state: fixture["state"] as! String, reason: fixture["reason"] as? String)
            XCTAssertEqual(NSDictionary(dictionary: built.json), NSDictionary(dictionary: fixture), name)
        }
    }

    func testCellularNotReadyCarriesItsReason() {
        XCTAssertEqual(report(stats(cellular: false)), .init(state: "cellular_not_ready", reason: "cellular_unusable"))
        XCTAssertEqual(report(stats(cellular: false, lastError: "cellular lost; the relay is not carrying")).reason,
                       "cellular_lost")
    }

    func testARealLossAfterReadyHasADifferentReasonFromAnInitialFailure() async {
        let relay = CellularRelay(config: .init(listenPort: 0, homeHost: "localhost", homePort: 1))
        await relay.testListenerState(.ready, at: now)
        await relay.testCellularState(.failed(.posix(.ENETDOWN)), at: now)
        let initial = await relay.testCurrentStats(at: now)
        XCTAssertEqual(report(initial).reason, "cellular_unusable")
        await relay.testCellularState(.ready, at: now)
        await relay.testCellularState(.waiting(.posix(.ENETDOWN)), at: now)
        var lost = await relay.testCurrentStats(at: now)
        lost.lastError = "another fault"
        XCTAssertEqual(report(lost).reason, "cellular_lost")
        await relay.testCellularState(.ready, at: now)
        let recovered = await relay.testCurrentStats(at: now)
        XCTAssertNil(report(recovered).reason)
        await relay.stop()
    }

    func testTheRouterSendingWithNothingForwardedIsDroppedUpstream() {
        XCTAssertEqual(report(stats(up: 0, replyAgo: nil, inboundAgo: 2, unansweredAgo: 26)),
                       .init(state: "dropped_upstream", reason: "dropped_upstream"))
    }

    func testARelayThatOnceCarriedAndGetsNoAnswerNowIsDroppedUpstream() {
        XCTAssertEqual(report(stats(up: 5000, replyAgo: 25)).state, "carrying")
        XCTAssertEqual(report(stats(up: 5000, replyAgo: 26, unansweredAgo: 26)).state, "dropped_upstream")
        XCTAssertEqual(report(stats(up: 5000, replyAgo: nil, unansweredAgo: 26)).state, "dropped_upstream")
    }

    func testAPacketThatHomeHadNoTimeToAnswerIsNotDroppedUpstream() {
        XCTAssertEqual(report(stats(replyAgo: nil, inboundAgo: 0.05, unansweredAgo: 0.05)).state, "ready_idle")
        XCTAssertEqual(report(stats(replyAgo: 60, inboundAgo: 0.05, unansweredAgo: 25)).state, "ready_idle")
    }

    func testTheTimeWithoutAnAnswerStartsAgainAfterAPauseOfTheRouter() {
        func ago(_ seconds: TimeInterval) -> Date { now.addingTimeInterval(-seconds) }
        XCTAssertEqual(LegReport.unansweredSince(nil, lastInbound: nil, now: now), now)
        XCTAssertEqual(LegReport.unansweredSince(ago(9), lastInbound: ago(1), now: now), ago(9))
        XCTAssertEqual(LegReport.unansweredSince(ago(90), lastInbound: ago(26), now: now), now)
        // The clock went back since the last packet.
        XCTAssertEqual(LegReport.unansweredSince(ago(-9), lastInbound: ago(-10), now: now), now)
    }

    func testAClockThatWentBackDoesNotMakeASilentRelayCarry() {
        XCTAssertEqual(report(stats(replyAgo: -3600, inboundAgo: -3600)).state, "ready_idle")
    }

    func testAReportFromAnOlderExtensionStillDecodesWithoutTheReplyTime() throws {
        var fields = try XCTUnwrap(JSONSerialization.jsonObject(
            with: JSONEncoder().encode(stats())) as? [String: Any])
        XCTAssertNotNil(fields.removeValue(forKey: "lastHomeReplyAt"))
        let old = try JSONDecoder().decode(CellularRelay.Stats.self,
                                           from: JSONSerialization.data(withJSONObject: fields))
        XCTAssertNil(old.lastHomeReplyAt)
        XCTAssertEqual(old.upDatagrams, 1)
    }

    func testPrecedence() {
        XCTAssertEqual(report(stats(listener: "failed", cellular: false)).state, "listener_not_ready")
        XCTAssertEqual(report(stats(listener: "failed", budget: "cap")).state, "paused")
        XCTAssertEqual(report(stats(listener: "starting")).state, "listener_not_ready")
    }

    func testCarryingAndReadyIdleCarryNoReason() {
        XCTAssertEqual(report(stats()), .init(state: "carrying"))
        XCTAssertEqual(report(stats(up: 0, inboundAgo: nil)), .init(state: "ready_idle"))
        XCTAssertEqual(report(stats(inboundAgo: RelayVerdict.routerQuietAfter + 1)).state, "ready_idle")
        XCTAssertNil(report(stats()).json["reason"])
    }

    /// `RelayCore` is private to its file, so its source is read.
    func testTheRelayNotesTheAnswerOfHomeBeforeItCanDropIt() throws {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<3 { url.deleteLastPathComponent() }
        let source = try String(contentsOf: url.appendingPathComponent(
            "Sources/ZippieCompanionKit/CellularRelay.swift"), encoding: .utf8)
        let body = try XCTUnwrap(source.components(separatedBy: "func forwardToRouter(").last)
        let noted = try XCTUnwrap(body.range(of: "stats.lastHomeReplyAt = Date()"))
        let dropped = try XCTUnwrap(body.range(of: "guard let routerPeer"))
        XCTAssertLessThan(noted.lowerBound, dropped.lowerBound)
    }

    func testNothingPrivateIsInTheReport() {
        let json = report(stats(cellular: false, lastError: "cellular bind failed: 192.0.2.9 Home-Wifi")).json
        XCTAssertEqual(Set(json.keys), ["v", "state", "reason"])
        XCTAssertFalse("\(json)".contains("Home-Wifi"))
    }

    func testTheAnnounceCarriesTheReportOnlyWhenThereAreStats() async throws {
        var sent: [[String: Any]] = []
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        StubProtocol.handler = { request in
            let data = request.httpBodyData ?? Data()
            sent.append((try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:])
            return (200, Data(#"{"lease_s":45}"#.utf8))
        }
        defer { StubProtocol.handler = nil }
        let announcer = LegAnnouncer(session: URLSession(configuration: cfg))
        let config = LegAnnouncer.Config(consoleHost: "192.0.2.7:8787", token: "tok",
                                         name: "operator-iphone", label: "iPhone", listenPort: 51999)
        _ = await announcer.announce(config, address: "192.0.2.151", stats: stats(cellular: false))
        _ = await announcer.announce(config, address: "192.0.2.151")
        XCTAssertEqual(sent.count, 2)
        XCTAssertEqual((sent[0]["leg_report"] as? [String: Any])?["state"] as? String, "cellular_not_ready")
        XCTAssertNil(sent[1]["leg_report"])
    }
}
