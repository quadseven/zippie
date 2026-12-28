import TearHost

/// What the snapshot cannot tell: how many steps carried a tap.
struct TapSteps: Codable, Sendable, Equatable {
    var last = -1
    var count = 0
}

/// Taps on the Relay screen's start and stop button, one or two at a time. The
/// tests differ in the bug they can plant.
struct RelayToggleTest: TearTest {
    let id: String
    let bug: PlantedBug

    static let all = [
        RelayToggleTest(id: "relay-toggle", bug: .ignoresReservation),
        RelayToggleTest(id: "tap-during-stop", bug: .ignoresReservationInStop),
    ]

    func info() -> TestInfo {
        TestInfo(id: id,
                 description: "the foreground relay under overlapping start and stop taps",
                 maxSteps: 10, bug: bug.rawValue, hosts: ["phone"], concurrency: 2)
    }

    func hosts() -> [String: AnyTearHost] {
        ["phone": AnyTearHost(RelayToggleApp.self)]
    }

    func state() -> TapSteps { TapSteps() }

    func choices(_ w: World<TapSteps>) -> [Choice<Tap>] {
        // A start that outlasts a stop, the other way round, and as long as it.
        var all: [Choice<Tap>] = []
        for start in [1, 3] {
            for stop in [1, 3] {
                all.append(.exact(Tap(startFails: false, startTurns: start, stopTurns: stop), weight: 3))
                all.append(.exact(Tap(startFails: true, startTurns: start, stopTurns: stop), weight: 1))
            }
        }
        return all
    }

    func act(_ w: inout World<TapSteps>, _ action: Tap) throws {
        if w.state.last != w.step {
            w.state.last = w.step
            w.state.count += 1
        }
        _ = w.send("phone", action)
    }

    func check(_ w: World<TapSteps>) throws {
        // Taken at the start and after every step: without one nothing is proven.
        guard let json = w.snapshot("phone") else {
            throw TestFailure.assert("the-phone-has-a-snapshot")
        }
        let phone = try decodeJSON(json, as: RelaySnapshot.self)
        // A relay that runs outside the slot is one nobody can stop.
        try expect(phone.running, "every-running-relay-is-in-the-slot").toEqual(phone.slotFilled ? 1 : 0)
        // Of the taps in one step the first acts and the others change nothing.
        try expect(phone.operations, "one-operation-per-step").toEqual(w.state.count)
        try assert(!phone.changing, "the-slot-is-free-at-rest")
    }
}
