import XCTest
@testable import ZippieCompanionKit

final class RelayStatusFlushPolicyTests: XCTestCase {

    private func makeDefaults() -> UserDefaults {
        let suite = "app.zippie.test.flush.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }
        return defaults
    }

    func testFirstFlushAlwaysWritesAndIdleWritesAreSkippedUntilKeepalive() throws {
        let defaults = makeDefaults()
        var policy = RelayStatusFlushPolicy()
        var stats = CellularRelay.Stats()
        stats.cellularReady = true
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t0))
        XCTAssertEqual(try XCTUnwrap(RelayStatusStore.read(from: defaults)).updatedAt, t0)

        // 2s, 4s, 6s: identical idle stats skip UserDefaults writes.
        XCTAssertFalse(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                      at: t0.addingTimeInterval(2)))
        XCTAssertFalse(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                      at: t0.addingTimeInterval(4)))
        XCTAssertFalse(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                      at: t0.addingTimeInterval(6)))
        XCTAssertEqual(try XCTUnwrap(RelayStatusStore.read(from: defaults)).updatedAt, t0)

        // 8s: idle keepalive elapsed, write lands and timestamp advances.
        let t8 = t0.addingTimeInterval(8)
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t8))
        XCTAssertEqual(try XCTUnwrap(RelayStatusStore.read(from: defaults)).updatedAt, t8)
    }

    func testStateAndCounterChangesFlushImmediately() throws {
        let defaults = makeDefaults()
        var policy = RelayStatusFlushPolicy(idleKeepaliveInterval: 60)
        var stats = CellularRelay.Stats()
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t0))

        // State transition: cellular becomes ready 1s later -> immediate flush.
        stats.cellularReady = true
        let t1 = t0.addingTimeInterval(1)
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t1))
        XCTAssertTrue(try XCTUnwrap(RelayStatusStore.read(from: defaults)).stats.cellularReady)

        // Counter change: traffic arrives 1s later -> immediate flush.
        stats.upDatagrams = 4
        stats.upBytes = 2_048
        let t2 = t0.addingTimeInterval(2)
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t2))
        XCTAssertEqual(try XCTUnwrap(RelayStatusStore.read(from: defaults)).stats.upBytes, 2_048)

        // Budget exhaustion transition -> immediate flush.
        stats.budgetExhausted = "Daily data cap reached"
        let t3 = t0.addingTimeInterval(3)
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t3))
        XCTAssertEqual(try XCTUnwrap(RelayStatusStore.read(from: defaults)).stats.budgetExhausted,
                       "Daily data cap reached")
    }

    func testCleanStopClearsImmediatelyAndResetsPolicy() throws {
        let defaults = makeDefaults()
        var policy = RelayStatusFlushPolicy(idleKeepaliveInterval: 60)
        var stats = CellularRelay.Stats()
        stats.cellularReady = true
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: t0))
        XCTAssertNotNil(RelayStatusStore.read(from: defaults))

        policy.reset()
        RelayStatusStore.clear(from: defaults)
        XCTAssertNil(RelayStatusStore.read(from: defaults))

        // After reset, the next flush writes immediately even for identical stats.
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                     at: t0.addingTimeInterval(1)))
    }

    func testIdleKeepaliveKeepsLiveTunnelNonStaleAndHealthyInSupervision() throws {
        let defaults = makeDefaults()
        var policy = RelayStatusFlushPolicy()
        let start = Date(timeIntervalSince1970: 1_700_000_000)
        var stats = CellularRelay.Stats()
        stats.cellularReady = true
        stats.lastRouterInboundAt = start

        XCTAssertEqual(RelayStatus.idleKeepaliveInterval, 8)
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: start))

        // Simulate 2s heartbeats for 20s; verify persisted status is never stale
        // and supervision never flags heartbeatStopped.
        for seconds in stride(from: 2.0, through: 20.0, by: 2.0) {
            let tick = start.addingTimeInterval(seconds)
            RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy, at: tick)
            let persisted = try XCTUnwrap(RelayStatusStore.read(from: defaults))
            let probeTime = tick.addingTimeInterval(1.5)
            XCTAssertFalse(persisted.isStale(asOf: probeTime),
                           "idle tunnel status must stay fresher than stalenessThreshold at +\(seconds)s")
            let verdict = RelaySupervision.evaluate(run: .running,
                                                    report: persisted,
                                                    runningSince: start,
                                                    now: probeTime)
            XCTAssertEqual(verdict, .healthy,
                           "live idle tunnel must remain healthy in supervision at +\(seconds)s")
        }
    }
    /// #911: resting changes what the report MEANS while every counter stays
    /// the same, so it has to be written at once, and the first heartbeat
    /// after the phone offers again has to undo it at once. Otherwise the
    /// screen keeps saying a phone is resting for up to the idle keepalive
    /// after it has started relaying again.
    func testRestingIsWrittenAtOnceAndTheFirstHeartbeatAfterwardsUndoesIt() throws {
        let defaults = makeDefaults()
        var policy = RelayStatusFlushPolicy(idleKeepaliveInterval: 60)
        let stats = CellularRelay.Stats()
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)

        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                     at: t0, resting: false))
        XCTAssertFalse(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                      at: t0.addingTimeInterval(2), resting: false))

        // The leg is withdrawn: same counters, one write.
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                     at: t0.addingTimeInterval(4), resting: true))
        XCTAssertTrue(try XCTUnwrap(RelayStatusStore.read(from: defaults)).resting)
        XCTAssertFalse(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                      at: t0.addingTimeInterval(600), resting: true),
                       "a resting phone wrote a second report")

        // Mobile data is back and nothing has been forwarded yet.
        XCTAssertTrue(RelayStatusStore.writeIfNeeded(stats, to: defaults, policy: &policy,
                                                     at: t0.addingTimeInterval(602), resting: false))
        XCTAssertFalse(try XCTUnwrap(RelayStatusStore.read(from: defaults)).resting)
    }


    /// The router's answer (#713) and the rest (#911) travel in one report, and
    /// neither may drop the other on its way through the app group.
    func testOneReportCarriesTheAnswerAndTheRest() throws {
        let defaults = makeDefaults()
        let refused = RelayAnnounce(kind: .refused, reason: "no such leg")
        RelayStatusStore.write(CellularRelay.Stats(), announce: refused, to: defaults, resting: true)
        let read = try XCTUnwrap(RelayStatusStore.read(from: defaults))
        XCTAssertEqual(read.announce, refused)
        XCTAssertTrue(read.resting)
    }
}
