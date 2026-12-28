import XCTest
@testable import ZippieCompanionKit

/// Runs the switch behind the Relay screen's start and stop button with taps
/// that overlap. `companion/ModelTests` runs it with generated ones.
@MainActor
final class ForegroundRelayToggleTests: XCTestCase {
    private struct StartFailed: Error {}

    private final class Relay: ForegroundRelay, @unchecked Sendable {
        @MainActor var running = false
        @MainActor var stops = 0
        /// Keeps the first stop waiting until the test lets it go on.
        @MainActor var holdsFirstStop = false
        @MainActor var stopsBegun = 0
        let fails: Bool

        init(fails: Bool = false) { self.fails = fails }

        @MainActor func start() async throws {
            await Task.yield()
            if fails { throw StartFailed() }
            running = true
        }

        @MainActor func stop() async {
            stopsBegun += 1
            let isFirst = stopsBegun == 1
            repeat { await Task.yield() } while isFirst && holdsFirstStop
            running = false
            stops += 1
        }
    }

    private final class Slot: ForegroundRelaySlot {
        var foregroundChanging = false
        var foregroundRelay: Relay?
        var made: [Relay] = []

        func tap(fails: Bool = false) async throws {
            try await toggleForeground {
                let relay = Relay(fails: fails)
                made.append(relay)
                return relay
            }
        }
    }

    func testTwoTapsAtOnceStartOneRelay() async throws {
        let slot = Slot()
        let first = Task { try await slot.tap() }
        let second = Task { try await slot.tap() }
        try await first.value
        try await second.value
        XCTAssertEqual(slot.made.count, 1)
        XCTAssertTrue(slot.foregroundRelay === slot.made.first)
        XCTAssertEqual(slot.foregroundRelay?.running, true)
        XCTAssertFalse(slot.foregroundChanging)
    }

    func testTwoTapsAtOnceStopTheRelayOnce() async throws {
        let slot = Slot()
        try await slot.tap()
        let first = Task { try await slot.tap() }
        let second = Task { try await slot.tap() }
        try await first.value
        try await second.value
        XCTAssertEqual(slot.made.count, 1)
        XCTAssertEqual(slot.made.first?.stops, 1)
        XCTAssertNil(slot.foregroundRelay)
        XCTAssertFalse(slot.foregroundChanging)
    }

    func testATapWhileTheRelayStopsChangesNothing() async throws {
        let slot = Slot()
        try await slot.tap()
        let relay = slot.made[0]
        relay.holdsFirstStop = true
        let stopping = Task { try await slot.tap() }
        for _ in 0..<100 where relay.stopsBegun == 0 { await Task.yield() }
        XCTAssertEqual(relay.stopsBegun, 1, "the second tap must come during the stop")

        try await slot.tap()
        XCTAssertEqual(relay.stopsBegun, 1)
        XCTAssertEqual(slot.made.count, 1)
        XCTAssertTrue(slot.foregroundRelay === relay)
        XCTAssertTrue(slot.foregroundChanging)

        relay.holdsFirstStop = false
        try await stopping.value
        XCTAssertNil(slot.foregroundRelay)
        XCTAssertFalse(slot.foregroundChanging)
        try await slot.tap()
        XCTAssertEqual(slot.made.count, 2)
        XCTAssertEqual(slot.foregroundRelay?.running, true)
    }

    func testAFailedStartEmptiesTheSlotAndTheNextTapStarts() async throws {
        let slot = Slot()
        do {
            try await slot.tap(fails: true)
            XCTFail("the failed start must reach the caller")
        } catch is StartFailed {}
        XCTAssertNil(slot.foregroundRelay)
        XCTAssertFalse(slot.foregroundChanging)
        try await slot.tap()
        XCTAssertEqual(slot.foregroundRelay?.running, true)
    }

    func testNoRelayToStartReleasesTheSlot() async throws {
        let slot = Slot()
        try await slot.toggleForeground { nil }
        XCTAssertNil(slot.foregroundRelay)
        XCTAssertFalse(slot.foregroundChanging)
    }
}
