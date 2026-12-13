import Foundation
import XCTest
@testable import ZippieCompanionKit

/// Regression tests for the iOS relay hot-path optimizations:
///  - 10,000 BudgetLedger record/verdict iterations stay fast and exact on cached bounds
///  - Repeated upstream drops while cellular is not ready rate-limit `onChange`
///    while still counting every dropped datagram in `stats.errors`
final class CellularRelayHotPathTests: XCTestCase {

    private final class CallbackCounter: @unchecked Sendable {
        private let lock = NSLock()
        private var count = 0
        private var lastStats: CellularRelay.Stats?

        func record(_ stats: CellularRelay.Stats) {
            lock.lock()
            count += 1
            lastStats = stats
            lock.unlock()
        }

        func snapshot() -> (count: Int, last: CellularRelay.Stats?) {
            lock.lock()
            defer { lock.unlock() }
            return (count, lastStats)
        }
    }

    func testTenThousandBudgetLedgerRecordAndVerdictIterations() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: 0)!
        let start = cal.date(from: DateComponents(year: 2026, month: 8, day: 15, hour: 10))!

        var ledger = BudgetLedger(
            budget: DataBudget(dailyBytes: 15_000_000, monthlyBytes: 100_000_000),
            now: start,
            calendar: cal
        )
        let expectedDayBoundary = ledger.cachedNextDayBoundary
        let expectedMonthBoundary = ledger.cachedNextMonthBoundary

        for i in 0..<10_000 {
            let t = start.addingTimeInterval(Double(i) * 0.001)
            ledger.record(bytes: 1_200, now: t, calendar: cal)
            XCTAssertEqual(ledger.verdict(now: t, calendar: cal), .allowed)
        }

        XCTAssertEqual(ledger.dayUsed, 12_000_000)
        XCTAssertEqual(ledger.monthUsed, 12_000_000)
        XCTAssertEqual(ledger.cachedNextDayBoundary, expectedDayBoundary)
        XCTAssertEqual(ledger.cachedNextMonthBoundary, expectedMonthBoundary)

        // Spending 3,000,000 more bytes reaches the 15,000,000 daily cap.
        ledger.record(bytes: 3_000_000, now: start.addingTimeInterval(20), calendar: cal)
        XCTAssertEqual(
            ledger.verdict(now: start.addingTimeInterval(20), calendar: cal),
            .dailyExhausted(used: 15_000_000, limit: 15_000_000)
        )
    }

    func testRepeatedUpstreamDropsRateLimitOnChangeWhileCountingEveryError() async {
        let relay = CellularRelay(config: .init(
            listenPort: 51_999,
            homeHost: "192.0.2.10",
            homePort: 51_902
        ))
        let counter = CallbackCounter()
        await relay.testSetOnChange { stats in
            counter.record(stats)
        }

        let payload = Data(repeating: 0x42, count: 64)
        let t0 = Date(timeIntervalSince1970: 1_786_000_000)

        // 100 consecutive drops within 10 seconds should count 100 errors
        // but invoke onChange only once.
        for i in 0..<100 {
            await relay.testForwardUpstream(payload, at: t0.addingTimeInterval(Double(i) * 0.1))
        }

        let midStats = await relay.currentStats()
        let midCallbacks = counter.snapshot()
        XCTAssertEqual(midStats.errors, 100)
        XCTAssertEqual(midStats.lastError, "dropped upstream: cellular not ready")
        XCTAssertEqual(midCallbacks.count, 1)

        // Past the 30-second renote window, the next drop publishes once more.
        await relay.testForwardUpstream(payload, at: t0.addingTimeInterval(31))

        let endStats = await relay.currentStats()
        let endCallbacks = counter.snapshot()
        XCTAssertEqual(endStats.errors, 101)
        XCTAssertEqual(endCallbacks.count, 2)
        XCTAssertEqual(endCallbacks.last?.errors, 101)
    }
}
