import XCTest
@testable import ZippieCompanionKit

/// The three diagnostics rows zippie#713 left blank.
///
/// Last announce and the session total come from the relay report at draw
/// time. They are not parsed out of a log line. A missing or stale report
/// contributes neither. Last check-in has no source this app can read, so
/// the row is absent.
final class DiagnosticsRelayRowsTests: XCTestCase {
    private let reason = "bad or missing bearer token"

    private func stats(up: Int, down: Int) -> CellularRelay.Stats {
        var s = CellularRelay.Stats()
        s.upBytes = up
        s.downBytes = down
        return s
    }

    private func report(announce: RelayAnnounce?, up: Int, down: Int, at: Date, now: Date) -> Diagnostics {
        let status = RelayStatus(stats: stats(up: up, down: down), updatedAt: at, announce: announce)
        let old = Diagnostics(lastAnnounce: .ok(detail: "old"), bytesCarried: 999)
        return old.withRelayReport(status, now: now)
    }

    func testAnAcceptedAnnounceShowsAccepted() {
        // Box: the row shows accepted. The word is the row's own default.
        // The report carries the outcome, not a sentence to parse.
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let d = report(announce: RelayAnnounce(.announced(leaseRemaining: 45)), up: 300, down: 100, at: now, now: now)
        let row = d.rows(now: now).first { $0.label == "Last announce" }!
        XCTAssertEqual(row.value, "accepted")
        XCTAssertEqual(row.tone, .good)
    }

    func testARefusedAnnounceShowsTheRoutersOwnWords() {
        // Box: refused, with the router's words. The value is the existing
        // refused summary: the prefix "refused: " plus that text.
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let d = report(announce: RelayAnnounce(.refused(reason)), up: 300, down: 100, at: now, now: now)
        let row = d.rows(now: now).first { $0.label == "Last announce" }!
        XCTAssertEqual(row.value, "refused: \(reason)")
        XCTAssertEqual(row.tone, .bad)
        XCTAssertEqual(d.headline, "The router refused this phone - refused: \(reason)")
    }

    func testCarriedThisSessionIsBothDirections() {
        // Box: bytes of the running relay, both directions. 300 + 100 = 400.
        // Counts under 1024 are printed as "N B".
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let d = report(announce: RelayAnnounce(.announced(leaseRemaining: 45)), up: 300, down: 100, at: now, now: now)
        let row = d.rows(now: now).first { $0.label == "Carried this session" }!
        XCTAssertEqual(row.value, "400 B")
    }

    func testALiveRelayThatHasCarriedNothingDropsAnOldTotal() {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let d = report(announce: RelayAnnounce(.announced(leaseRemaining: 45)), up: 0, down: 0, at: now, now: now)
        XCTAssertNil(d.rows(now: now).first { $0.label == "Carried this session" })
    }

    func testAStaleReportShowsNoneOfItsOldValues() {
        // Box: a relay that has stopped reporting is not current.
        // One second past the staleness window.
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let at = now.addingTimeInterval(-(RelayStatus.stalenessThreshold + 1))
        let d = report(announce: RelayAnnounce(.announced(leaseRemaining: 45)), up: 300, down: 100, at: at, now: now)
        XCTAssertEqual(d.rows(now: now).first { $0.label == "Last announce" }?.value, "not checked")
        XCTAssertNil(d.rows(now: now).first { $0.label == "Carried this session" })
    }

    func testAMissingReportShowsNoneOfItsOldValues() {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let old = Diagnostics(lastAnnounce: .ok(detail: "old"), bytesCarried: 999)
        let d = old.withRelayReport(nil, now: now)
        XCTAssertEqual(d.rows(now: now).first { $0.label == "Last announce" }?.value, "not checked")
        XCTAssertNil(d.rows(now: now).first { $0.label == "Carried this session" })
    }

    func testAnUnreachableAnnounceIsNotShownAsAccepted() {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let d = report(announce: RelayAnnounce(.unreachable("timed out")), up: 1, down: 1, at: now, now: now)
        XCTAssertEqual(d.rows(now: now).first { $0.label == "Last announce" }?.value, "not checked")
    }

    func testTheCheckInRowIsGone() {
        // Box: no source this app can read. A row that can only say "never" is gone.
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        XCTAssertNil(Diagnostics().rows(now: now).first { $0.label == "Last check-in" })
    }

    func testAnOlderReportWithoutAnAnnounceStillDecodes() throws {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let status = RelayStatus(stats: stats(up: 300, down: 100), updatedAt: now)
        let data = try JSONEncoder().encode(status)
        let object = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        XCTAssertNil(object?["announce"], "a nil outcome is omitted so an older reader ignores it")
        let decoded = try JSONDecoder().decode(RelayStatus.self, from: data)
        XCTAssertNil(decoded.announce)
        XCTAssertEqual(decoded.stats.upBytes, 300)
        XCTAssertEqual(decoded.stats.downBytes, 100)
    }

    func testARefusedOutcomeRoundTripsOnTheReport() throws {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let status = RelayStatus(
            stats: stats(up: 300, down: 100),
            updatedAt: now,
            announce: RelayAnnounce(.refused(reason))
        )
        let decoded = try JSONDecoder().decode(RelayStatus.self, from: JSONEncoder().encode(status))
        XCTAssertEqual(decoded.announce, RelayAnnounce(.refused(reason)))
        XCTAssertEqual(decoded.stats.upBytes + decoded.stats.downBytes, 400)
    }
}
