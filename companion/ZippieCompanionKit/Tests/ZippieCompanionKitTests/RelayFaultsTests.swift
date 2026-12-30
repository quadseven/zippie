import Foundation
import Network
import XCTest
@testable import ZippieCompanionKit

/// When a relay fault is still happening, and when it is over (#710).
///
/// Mirrors the companion's `RelayFaultsTest`: one failed send or receive stays
/// current until the same operation has worked again and settled, a fault with
/// no success since stays current forever, alternating failures and successes
/// stay one steady fault without flickering, and an event that ends a fault
/// clears only its own source.
final class RelayFaultsTests: XCTestCase {

    private let unreachable = "down: sendto failed: ENETUNREACH (Network is unreachable)"

    private func date(_ seconds: TimeInterval) -> Date {
        Date(timeIntervalSince1970: seconds)
    }

    private func fault(in f: RelayFaults, source: FaultSource, at seconds: TimeInterval) throws -> RelayFault {
        let matches = f.snapshot(at: date(seconds)).filter { $0.source == source }
        XCTAssertEqual(matches.count, 1, "expected exactly one fault for \(source)")
        return try XCTUnwrap(matches.first)
    }

    private func lastError(in f: RelayFaults, at seconds: TimeInterval) -> String? {
        RelayFaults.current(f.snapshot(at: date(seconds)))
    }

    func testARelayThatNeverFailedHasNothingToSay() {
        var f = RelayFaults()
        f.worked(.lanSend)
        XCTAssertEqual(f.snapshot(at: date(1)), [])
        XCTAssertNil(lastError(in: f, at: 1))
    }

    func testOneFailedSendStopsBeingCurrentOnceSendsHaveWorkedAndIsStillTold() throws {
        var f = RelayFaults()
        f.failed(.lanSend, message: unreachable, at: date(100))
        XCTAssertEqual(lastError(in: f, at: 100), unreachable)

        f.worked(.lanSend)

        XCTAssertNil(lastError(in: f, at: 130),
                     "the fault is over and must not be the relay's error")
        XCTAssertEqual(
            try fault(in: f, source: .lanSend, at: 130),
            RelayFault(source: .lanSend, message: unreachable, count: 1, lastAt: date(100), current: false)
        )
    }

    func testTheSettlingTimeEndsExactlyWhenItSays() throws {
        var f = RelayFaults()
        f.failed(.lanSend, message: unreachable, at: date(100))
        f.worked(.lanSend)
        XCTAssertTrue(try fault(in: f, source: .lanSend, at: 129.999).current)
        XCTAssertFalse(try fault(in: f, source: .lanSend, at: 130.0).current)
    }

    /// Silence is not a repair.
    func testAFaultWithNoSuccessSinceStaysCurrentHoweverOldItIs() {
        var f = RelayFaults()
        f.failed(.lanSend, message: unreachable, at: date(100))
        let twoDaysLater = 100.0 + 2 * 86_400.0
        XCTAssertEqual(lastError(in: f, at: twoDaysLater), unreachable)
    }

    func testSendsThatFailAndWorkInTurnReadAsOneSteadyFaultWhoseCountClimbs() throws {
        var f = RelayFaults()
        var now = 100.0
        for i in 1...50 {
            f.failed(.lanSend, message: unreachable, at: date(now))
            XCTAssertTrue(try fault(in: f, source: .lanSend, at: now).current, "after failure \(i)")
            f.worked(.lanSend)
            now += 2.0
            let seen = try fault(in: f, source: .lanSend, at: now)
            XCTAssertTrue(seen.current, "after the success that followed failure \(i)")
            XCTAssertEqual(seen.count, i)
        }
    }

    func testAFaultThatReturnsAfterItWasOverIsCurrentAgainAndKeepsItsCount() throws {
        var f = RelayFaults()
        f.failed(.lanSend, message: unreachable, at: date(100))
        f.worked(.lanSend)
        XCTAssertFalse(try fault(in: f, source: .lanSend, at: 500).current)

        f.failed(.lanSend, message: unreachable, at: date(500))
        let again = try fault(in: f, source: .lanSend, at: 500)
        XCTAssertTrue(again.current)
        XCTAssertEqual(again.count, 2)
        XCTAssertEqual(again.lastAt, date(500))
    }

    /// Every pair, so a source added later cannot share a record with another.
    func testAnOperationThatWorkedOrWasClearedLeavesEveryOtherFaultAlone() {
        for broken in FaultSource.allCases {
            for fine in FaultSource.allCases where fine != broken {
                var f = RelayFaults()
                f.failed(broken, message: "broken", at: date(100))
                f.worked(fine)
                f.cleared(fine)
                XCTAssertEqual(lastError(in: f, at: 900), "broken",
                               "\(fine) must not clear \(broken)")
            }
        }
    }

    func testAnEventThatEndsAFaultEndsItAtOnce() throws {
        var f = RelayFaults()
        f.failed(.cellular, message: "cellular lost; the relay is not carrying", at: date(100))
        f.cleared(.cellular)
        XCTAssertNil(lastError(in: f, at: 100.001))
        XCTAssertEqual(try fault(in: f, source: .cellular, at: 100.001).count, 1)

        f.failed(.cellular, message: "cellular bind failed: timeout", at: date(100.002))
        XCTAssertEqual(lastError(in: f, at: 100.003), "cellular bind failed: timeout")
    }

    /// `RelayVerdict.noCellular` prints this text, so a dropped datagram must
    /// not replace the reason that it was dropped.
    func testLostCellularOutranksTheDropsItCausesWhicheverCameLast() {
        var f = RelayFaults()
        f.failed(.cellular, message: "cellular lost; the relay is not carrying", at: date(100))
        f.failed(.cellSend, message: "dropped upstream: cellular not ready", at: date(100.5))
        XCTAssertEqual(lastError(in: f, at: 100.5), "cellular lost; the relay is not carrying")
    }

    func testAClockThatStepsBackDoesNotHoldAMendedFaultInWarning() throws {
        var f = RelayFaults()
        f.failed(.lanSend, message: unreachable, at: date(10_000))
        f.worked(.lanSend)
        XCTAssertFalse(try fault(in: f, source: .lanSend, at: 5_000).current)
    }
}

/// The words and warning choice of the Relay screen's fault lines (#710).
/// Mirrors the companion's `RelayFaultLinesTest`.
final class RelayFaultLinesTests: XCTestCase {

    private let now = Date(timeIntervalSince1970: 1_000)
    private let unreachable = "down: sendto failed: ENETUNREACH (Network is unreachable)"

    private func fault(_ source: FaultSource, _ message: String, _ count: Int,
                       ago: TimeInterval, current: Bool) -> RelayFault {
        RelayFault(source: source, message: message, count: count,
                   lastAt: now.addingTimeInterval(-ago), current: current)
    }

    func testNothingFailedNothingSaid() {
        XCTAssertEqual(RelayFaultLines.of([], at: now), [])
    }

    func testAFaultThatIsStillHappeningIsAlarmingWithItsCountAndAge() {
        XCTAssertEqual(
            RelayFaultLines.of([fault(.lanSend, unreachable, 57, ago: 3, current: true)], at: now),
            [RelayFaultLines.Line(text: "\(unreachable) (57 times, last 3s ago)", alarming: true)]
        )
    }

    func testAFaultThatIsOverIsToldWithoutAlarm() {
        XCTAssertEqual(
            RelayFaultLines.of([fault(.lanSend, unreachable, 1, ago: 300, current: false)], at: now),
            [RelayFaultLines.Line(text: "Earlier: \(unreachable) (once, 5m ago)", alarming: false)]
        )
    }

    func testWhatIsWrongNowComesAboveWhatIsOver() {
        let lines = RelayFaultLines.of([
            fault(.cellular, "cellular lost; the relay is not carrying", 2, ago: 180, current: false),
            fault(.lanSend, unreachable, 4, ago: 0, current: true),
        ], at: now)
        XCTAssertEqual(lines, [
            RelayFaultLines.Line(text: "\(unreachable) (4 times, last 0s ago)", alarming: true),
            RelayFaultLines.Line(
                text: "Earlier: cellular lost; the relay is not carrying (2 times, last 3m ago)",
                alarming: false
            ),
        ])
    }

    func testAFailureStampedAfterTheReportDoesNotReadAsANegativeAge() {
        let lines = RelayFaultLines.of([fault(.cellSend, "up: EPERM", 1, ago: -0.4, current: true)], at: now)
        XCTAssertEqual(lines.first?.text, "up: EPERM (once, 0s ago)")
    }
}

/// Drives `CellularRelay`'s real `cellularState`, `listenerState`, and router
/// refusal paths, and verifies upgrade-window decoding of reports without
/// fault history (#710).
final class CellularRelayFaultWiringTests: XCTestCase {

    private func makeRelay() -> CellularRelay {
        CellularRelay(config: .init(listenPort: 0, homeHost: "192.0.2.10", homePort: 51_902))
    }

    func testCellularBecomingReadyClearsOnlyCellularNotListenerOrRouterFaults() async throws {
        let relay = makeRelay()
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        await relay.testListenerState(.failed(.posix(.ECONNABORTED)), at: t0)
        await relay.testCellularState(.waiting(.posix(.ENETDOWN)), at: t0.addingTimeInterval(1))

        let bothFailing = await relay.testCurrentStats(at: t0.addingTimeInterval(2))
        XCTAssertEqual(bothFailing.faults.count, 2)
        XCTAssertTrue(try XCTUnwrap(bothFailing.faults.first { $0.source == .cellular }).current)
        XCTAssertTrue(try XCTUnwrap(bothFailing.faults.first { $0.source == .listener }).current)
        XCTAssertTrue(bothFailing.lastError?.hasPrefix("cellular not usable yet:") == true)

        // Cellular becoming ready clears only the cellular fault; the listener
        // fault stays current and becomes `lastError`.
        await relay.testCellularState(.ready, at: t0.addingTimeInterval(3))
        let afterCellularReady = await relay.testCurrentStats(at: t0.addingTimeInterval(4))
        XCTAssertFalse(try XCTUnwrap(afterCellularReady.faults.first { $0.source == .cellular }).current)
        XCTAssertTrue(try XCTUnwrap(afterCellularReady.faults.first { $0.source == .listener }).current,
                      "cellular becoming ready must not clear a listener fault")
        XCTAssertTrue(afterCellularReady.lastError?.hasPrefix("wifi listener:") == true)

        // The listener becoming ready clears its own fault while keeping both
        // entries in history.
        await relay.testListenerState(.ready, at: t0.addingTimeInterval(5))
        let afterListenerReady = await relay.testCurrentStats(at: t0.addingTimeInterval(6))
        XCTAssertNil(afterListenerReady.lastError)
        XCTAssertEqual(afterListenerReady.faults.count, 2)
        XCTAssertTrue(afterListenerReady.faults.allSatisfy { !$0.current })
    }

    func testCellularBecomingReadyDoesNotClearRouterSideRefusalOrUpstreamDrop() async throws {
        let relay = makeRelay()
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)
        let publicSender: NWEndpoint = .hostPort(
            host: .ipv4(IPv4Address("203.0.113.9")!),
            port: NWEndpoint.Port(rawValue: 51_999)!
        )

        await relay.testRefuseRouter(publicSender, at: t0)
        await relay.testForwardUpstream(Data([0x01]), at: t0.addingTimeInterval(1))
        await relay.testCellularState(.ready, at: t0.addingTimeInterval(2))

        let stats = await relay.testCurrentStats(at: t0.addingTimeInterval(60))
        let routerFault = try XCTUnwrap(stats.faults.first { $0.source == .routerSource })
        let sendFault = try XCTUnwrap(stats.faults.first { $0.source == .cellSend })
        XCTAssertTrue(routerFault.current, "cellular ready must not clear a router-side refusal")
        XCTAssertEqual(routerFault.message, "refused a non-local source")
        XCTAssertTrue(sendFault.current, "cellular ready must not clear an unanswered upstream drop")
        XCTAssertEqual(stats.lastError, "dropped upstream: cellular not ready")
    }

    func testListenerBecomingReadyClearsItsOwnFaultWithoutTouchingCellular() async throws {
        let relay = makeRelay()
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        await relay.testCellularState(.failed(.posix(.ENETUNREACH)), at: t0)
        await relay.testListenerState(.waiting(.posix(.ENETDOWN)), at: t0.addingTimeInterval(1))
        await relay.testListenerState(.ready, at: t0.addingTimeInterval(2))

        let stats = await relay.testCurrentStats(at: t0.addingTimeInterval(3))
        XCTAssertFalse(try XCTUnwrap(stats.faults.first { $0.source == .listener }).current)
        XCTAssertTrue(try XCTUnwrap(stats.faults.first { $0.source == .cellular }).current,
                      "listener ready must not clear a cellular fault")
        XCTAssertTrue(stats.lastError?.hasPrefix("cellular:") == true)
    }

    /// Upgrade-window safety: an older relay extension writes a `RelayStatus`
    /// with no `faults` key at all. The newer app must still decode it cleanly.
    func testAnOlderRelayReportWithoutFaultHistoryStillDecodes() throws {
        let legacyReport = """
        {"stats":{"upDatagrams":12,"upBytes":4096,"downDatagrams":8,"downBytes":2048,
        "errors":1,"cellularReady":true,"rejectedSources":0,"budgetBlocked":0,
        "lastError":"up: no route to host","cellularRetries":0,"listenerRetries":0},
        "updatedAt":760000000}
        """
        let decoded = try JSONDecoder().decode(RelayStatus.self, from: Data(legacyReport.utf8))
        XCTAssertEqual(decoded.stats.upDatagrams, 12)
        XCTAssertEqual(decoded.stats.lastError, "up: no route to host")
        XCTAssertEqual(decoded.stats.faults, [])
    }

    func testRelayStatusRoundTripsFaultHistory() throws {
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)
        var stats = CellularRelay.Stats()
        stats.cellularReady = true
        stats.faults = [
            RelayFault(source: .lanSend, message: "down: ENETUNREACH", count: 3, lastAt: t0, current: false),
            RelayFault(source: .cellSend, message: "up: ETIMEDOUT", count: 1,
                       lastAt: t0.addingTimeInterval(10), current: true),
        ]
        stats.lastError = RelayFaults.current(stats.faults)

        let original = RelayStatus(stats: stats, updatedAt: t0.addingTimeInterval(12))
        let encoded = try JSONEncoder().encode(original)
        let decoded = try JSONDecoder().decode(RelayStatus.self, from: encoded)
        XCTAssertEqual(decoded, original)
        XCTAssertEqual(decoded.stats.lastError, "up: ETIMEDOUT")
    }
}
