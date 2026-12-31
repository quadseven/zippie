import XCTest
@testable import ZippieCompanionKit

/// An idle leg beats slower, and nothing takes the slower beat for a dead relay
/// (#911). The same cases as `LegPaceTest` in the Android app.
final class LegPaceTests: XCTestCase {

    /// What the router's own questions put through a leg at rest: about 16 KB a
    /// minute, and about 40 KB at its working pace.
    private let restBytesPerSecond = 16 * 1024 / 60
    private let workingCheckBytesPerSecond = 40 * 1024 / 60
    /// A 24 kbit/s voice call with its packet headers, both directions.
    private let callBytesPerSecond = 10_000

    /// A relay with steady traffic, beating at its own pace.
    private struct Run {
        var pace = LegPace()
        var now: TimeInterval = 5_000
        var bytes = 0

        /// Returns how many beats `seconds` took.
        @discardableResult
        mutating func go(_ seconds: TimeInterval, _ bytesPerSecond: Int) -> Int {
            let until = now + seconds
            var beats = 0
            while now < until {
                beat()
                beats += 1
                now += pace.every
                bytes += bytesPerSecond * Int(pace.every)
            }
            return beats
        }

        mutating func beat() { pace.beat(at: now, totalBytes: bytes) }
    }

    // MARK: - the pace

    func testALegThatCarriesOnlyTheRoutersQuestionsBeatsEveryTenSeconds() {
        for rate in [0, restBytesPerSecond, workingCheckBytesPerSecond] {
            var run = Run()
            run.go(70, rate)
            XCTAssertTrue(run.pace.isIdle, "\(rate) bytes a second is an idle leg")
            XCTAssertEqual(run.pace.every, 10)
            XCTAssertEqual(run.go(3_600, rate), 360, "one idle hour")
        }
    }

    func testARelayIsNotIdleBeforeItWasWatchedForAWholeMinute() {
        var run = Run()
        XCTAssertEqual(run.go(60, 0), 30)
        XCTAssertFalse(run.pace.isIdle)
        run.beat()
        XCTAssertTrue(run.pace.isIdle)
    }

    func testInUseTheBeatIsTheTwoSecondsItAlwaysWas() {
        var run = Run()
        XCTAssertEqual(run.go(3_600, callBytesPerSecond), 1_800, "one hour of a call")
        XCTAssertFalse(run.pace.isIdle)
        XCTAssertNil(run.pace.busyAtBytes)
        XCTAssertEqual(RelayStatus.heartbeatInterval, 2)
        XCTAssertEqual(run.pace.every, RelayStatus.heartbeatInterval)
    }

    func testACallThatEndsGoesQuietAMinuteLaterAndNotBefore() {
        var run = Run()
        run.go(120, callBytesPerSecond)
        run.go(40, 0)
        XCTAssertFalse(run.pace.isIdle)
        run.go(30, 0)
        XCTAssertTrue(run.pace.isIdle)
    }

    func testTrafficAroundTheLimitDoesNotSwitchThePaceEveryMinute() {
        var run = Run()
        run.go(70, 0)
        run.bytes += LegPace.idleBelowBytes
        run.beat()
        XCTAssertFalse(run.pace.isIdle, "back in use at once")
        run.go(298, 0)
        XCTAssertFalse(run.pace.isIdle, "and it stays so for five minutes")
        run.go(4, 0)
        XCTAssertTrue(run.pace.isIdle)
    }

    func testACountThatStartsAgainOrAClockThatJumpsBackIsWatchedAnew() {
        for jump in [{ $0.bytes = 0 }, { $0.now -= 1_000 }] as [(inout Run) -> Void] {
            var run = Run()
            run.bytes = 50_000
            run.go(70, 0)
            XCTAssertTrue(run.pace.isIdle)
            jump(&run)
            run.beat()
            XCTAssertFalse(run.pace.isIdle)
        }
    }

    // MARK: - back in use

    private func relay() -> CellularRelay {
        CellularRelay(config: .init(listenPort: 0, homeHost: "192.0.2.1", homePort: 51_902))
    }

    /// Seconds a pause of twenty took.
    private func paused(_ relay: CellularRelay, until bytes: Int?,
                        during: @escaping @Sendable () async -> Void) async -> TimeInterval {
        let from = Date()
        let pause = Task { await relay.pause(for: 20, orUntilBytes: bytes) }
        try? await Task.sleep(nanoseconds: 100_000_000)
        await during()
        // Not for ever, whatever the relay does.
        let limit = Task { try await Task.sleep(nanoseconds: 3_000_000_000); pause.cancel() }
        await pause.value
        limit.cancel()
        return Date().timeIntervalSince(from)
    }

    func testTheDatagramThatFillsTheMinuteEndsThePauseAtOnce() async {
        let relay = relay()
        let took = await paused(relay, until: 1_000) { await relay.testCount(up: 400, down: 600) }
        XCTAssertLessThan(took, 2)
    }

    func testTrafficJustBeforeThePauseIsNotLost() async {
        let relay = relay()
        await relay.testCount(up: 1_000, down: 0)
        let took = await paused(relay, until: 1_000) {}
        XCTAssertLessThan(took, 2)
    }

    func testAByteTooFewLeavesThePauseAloneAndSoDoesAnyTrafficAtTheFastBeat() async {
        for limit in [1_001, nil] as [Int?] {
            let relay = relay()
            let took = await paused(relay, until: limit) { await relay.testCount(up: 400, down: 600) }
            XCTAssertGreaterThan(took, 2.5, "only the cancel may have ended it")
            XCTAssertLessThan(took, 15, "a cancelled pause ends")
        }
    }

    // MARK: - the limits move with the beat

    private let start = Date(timeIntervalSince1970: 1_800_000_000)

    private var carrying: CellularRelay.Stats {
        var stats = CellularRelay.Stats()
        stats.cellularReady = true
        return stats
    }

    private func isStopped(_ report: RelayStatus, at now: Date) -> Bool {
        if case .heartbeatStopped = RelaySupervision.evaluate(run: .running, report: report,
                                                              runningSince: now, now: now) { return true }
        return false
    }

    func testAnIdleReportIsCurrentForThirtySecondsAndRestartsNothingForNinety() {
        let idle = RelayStatus(stats: carrying, updatedAt: start, every: LegPace.idleBeat)
        XCTAssertFalse(idle.isStale(asOf: start.addingTimeInterval(30)))
        XCTAssertTrue(idle.isStale(asOf: start.addingTimeInterval(30.1)))
        XCTAssertFalse(isStopped(idle, at: start.addingTimeInterval(89)))
        XCTAssertTrue(isStopped(idle, at: start.addingTimeInterval(90)))
    }

    func testAtTheFastBeatBothLimitsAreWhatTheyWere() {
        let inUse = RelayStatus(stats: carrying, updatedAt: start)
        XCTAssertFalse(inUse.isStale(asOf: start.addingTimeInterval(10)))
        XCTAssertTrue(inUse.isStale(asOf: start.addingTimeInterval(10.1)))
        XCTAssertFalse(isStopped(inUse, at: start.addingTimeInterval(29)))
        XCTAssertTrue(isStopped(inUse, at: start.addingTimeInterval(30)))
    }

    func testARelayGoingIdleNeverReadsAsStoppedFromItsStore() throws {
        let suite = "leg-pace-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        var policy = RelayStatusFlushPolicy()
        var run = Run()
        let origin = run.now
        for beat in 1...60 {
            run.beat()
            let now = start.addingTimeInterval(run.now - origin)
            // Nothing changes but the beat: the case the keepalive skips.
            RelayStatusStore.writeIfNeeded(carrying, to: defaults, policy: &policy, at: now,
                                           every: run.pace.every)
            let justBeforeTheNext = now.addingTimeInterval(run.pace.every + 0.5)
            let seen = try XCTUnwrap(RelayStatusStore.read(from: defaults))
            XCTAssertFalse(seen.isStale(asOf: justBeforeTheNext), "beat \(beat)")
            XCTAssertFalse(isStopped(seen, at: justBeforeTheNext), "beat \(beat)")
            run.now += run.pace.every
        }
        XCTAssertTrue(run.pace.isIdle, "the run must have reached the slow beat")
    }

    func testANewBeatIsWrittenAtOnce() {
        var policy = RelayStatusFlushPolicy()
        policy.recordFlush(carrying, at: start)
        let next = start.addingTimeInterval(2)
        XCTAssertFalse(policy.shouldFlush(carrying, at: next))
        XCTAssertTrue(policy.shouldFlush(carrying, at: next, every: LegPace.idleBeat))
    }

    func testAnOlderReportIsAFastOneAndNoneCanNameASlowerBeatThanOurs() throws {
        let written = try JSONEncoder().encode(RelayStatus(stats: carrying, updatedAt: start))
        var fields = try XCTUnwrap(JSONSerialization.jsonObject(with: written) as? [String: Any])
        func read() throws -> RelayStatus {
            try JSONDecoder().decode(RelayStatus.self, from: JSONSerialization.data(withJSONObject: fields))
        }
        fields["every"] = nil
        XCTAssertEqual(try read().every, RelayStatus.heartbeatInterval)
        fields["every"] = 86_400
        XCTAssertEqual(try read().every, LegPace.idleBeat)
    }

    func testTheWidgetWaitsAsLongAsTheReportSays() {
        let idle = RelayStatus(stats: carrying, updatedAt: start, every: LegPace.idleBeat)
        XCTAssertEqual(WidgetTimeline.entries(report: idle, now: start).last?.date, start.addingTimeInterval(31))
    }

    // MARK: - the carrier's name

    private func lookups(_ route: ScriptedRoute) -> Int {
        route.log.filter { $0 == ScriptedRoute.key(IspDns.typeA, IspResolver.publicIPName) }.count
    }

    private func namedRoute() -> ScriptedRoute {
        let route = ScriptedRoute()
        route.answer(IspDns.typeA, IspResolver.publicIPName, ["203.0.113.9"])
        route.answer(IspDns.typePTR, IspDns.reversed("203.0.113.9", suffix: "in-addr.arpa"),
                     ["cust-1.example-broadband.net"])
        return route
    }

    /// Waits up to five seconds for `count` lookups.
    private func wait(for count: Int, _ route: ScriptedRoute) async {
        for _ in 0..<100 where lookups(route) < count { try? await Task.sleep(nanoseconds: 50_000_000) }
    }

    func testAnIdleLegWithANameStopsAskingUntilItIsInUseOrTheNetworkChanges() async {
        XCTAssertEqual(IspResolver.defaultRefreshInterval, 60)
        XCTAssertEqual(IspResolver.defaultIdleRefreshInterval, 900)
        let route = namedRoute()
        let resolver = IspResolver(route: route, refreshInterval: 0.2, idleRefreshInterval: 3_600)
        resolver.start()
        defer { resolver.stop() }
        await wait(for: 2, route)
        resolver.setIdle(true)
        // The short pause that was already running may still end.
        try? await Task.sleep(nanoseconds: 600_000_000)
        let atRest = lookups(route)
        try? await Task.sleep(nanoseconds: 800_000_000)
        XCTAssertEqual(lookups(route), atRest, "an idle leg asks every quarter of an hour")

        resolver.networkChanged()
        await wait(for: atRest + 1, route)
        XCTAssertEqual(lookups(route), atRest + 1, "a new network is asked at once")

        resolver.setIdle(false)
        await wait(for: atRest + 3, route)
        XCTAssertGreaterThanOrEqual(lookups(route), atRest + 3, "in use it goes on as before")
    }

    func testAnIdleLegWithoutANameAsksAtTheOrdinaryPace() async {
        let route = ScriptedRoute()
        let resolver = IspResolver(route: route, refreshInterval: 0.1, idleRefreshInterval: 3_600)
        resolver.setIdle(true)
        resolver.start()
        defer { resolver.stop() }
        await wait(for: 4, route)
        XCTAssertGreaterThanOrEqual(lookups(route), 4)
        XCTAssertNil(resolver.name())
    }

    func testAStoppedResolverStaysStopped() async {
        let route = namedRoute()
        let resolver = IspResolver(route: route)
        resolver.setIdle(true)
        resolver.networkChanged()
        resolver.setIdle(false)
        try? await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(lookups(route), 0)
    }
}
