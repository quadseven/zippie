import XCTest
@testable import ZippieCompanionKit

final class ForegroundPollingGateTests: XCTestCase {

    func testForegroundPollingGateTransitionsBetweenActiveAndInactive() {
        var gate = ForegroundPollingGate()
        XCTAssertFalse(gate.isActive)

        // Staying inactive does not trigger pause or resume.
        XCTAssertEqual(gate.transition(isActive: false), .unchanged)
        XCTAssertFalse(gate.isActive)

        // Entering .active resumes timer and peer discovery.
        XCTAssertEqual(gate.transition(isActive: true), .resume)
        XCTAssertTrue(gate.isActive)

        // Repeated .active is a no-op.
        XCTAssertEqual(gate.transition(isActive: true), .unchanged)

        // Leaving .active (.inactive or .background) pauses both.
        XCTAssertEqual(gate.transition(isActive: false), .pause)
        XCTAssertFalse(gate.isActive)

        // Returning to .active resumes again.
        XCTAssertEqual(gate.transition(isActive: true), .resume)
        XCTAssertTrue(gate.isActive)
    }

    func testLocalAddressCacheRefreshesOnlyOnFiveSecondCadenceOrInvalidation() {
        var cache = LocalAddressCache(refreshInterval: 5)
        var resolveCalls = 0
        var addresses = ["192.0.2.10"]
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        let first = cache.current(at: t0) {
            resolveCalls += 1
            return addresses
        }
        XCTAssertEqual(first, ["192.0.2.10"])
        XCTAssertEqual(resolveCalls, 1)

        // 1 Hz calls at +1s, +2s, +3s, +4s reuse the cached IP without calling getifaddrs.
        addresses = ["198.51.100.20"]
        for seconds in [1.0, 2.0, 3.0, 4.0] {
            let value = cache.current(at: t0.addingTimeInterval(seconds)) {
                resolveCalls += 1
                return addresses
            }
            XCTAssertEqual(value, ["192.0.2.10"])
        }
        XCTAssertEqual(resolveCalls, 1)

        // At +5s (console poll cadence), cache refreshes.
        let atFive = cache.current(at: t0.addingTimeInterval(5)) {
            resolveCalls += 1
            return addresses
        }
        XCTAssertEqual(atFive, ["198.51.100.20"])
        XCTAssertEqual(resolveCalls, 2)

        // Network path change invalidates cache immediately even 1s later.
        addresses = ["203.0.113.30"]
        cache.invalidate()
        let afterPathChange = cache.current(at: t0.addingTimeInterval(6)) {
            resolveCalls += 1
            return addresses
        }
        XCTAssertEqual(afterPathChange, ["203.0.113.30"])
        XCTAssertEqual(resolveCalls, 3)
    }
}
