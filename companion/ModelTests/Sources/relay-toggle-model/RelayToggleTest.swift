import TearHost

/// What the snapshot cannot tell: how many steps carried a tap.
struct TapSteps: Codable, Sendable, Equatable {
    var last = -1
    var count = 0
}

/// Taps on the Relay screen's start and stop button, one or two at a time.
struct RelayToggleTest: TearTest {
    func info() -> TestInfo {
        TestInfo(id: "relay-toggle",
                 description: "the foreground relay under overlapping start and stop taps",
                 maxSteps: 10, bug: RelayToggleApp.plantedBug, hosts: ["phone"], concurrency: 2)
    }

    func hosts() -> [String: AnyTearHost] {
        ["phone": AnyTearHost(RelayToggleApp.self)]
    }

    func state() -> TapSteps { TapSteps() }

    func choices(_ w: World<TapSteps>) -> [Choice<Tap>] {
        [.exact(Tap(startFails: false), weight: 3), .exact(Tap(startFails: true), weight: 1)]
    }

    func act(_ w: inout World<TapSteps>, _ action: Tap) throws {
        if w.state.last != w.step {
            w.state.last = w.step
            w.state.count += 1
        }
        _ = w.send("phone", action)
    }

    func check(_ w: World<TapSteps>) throws {
        guard let json = w.snapshot("phone") else { return }
        let phone = try decodeJSON(json, as: RelaySnapshot.self)
        // A relay that runs outside the slot is one nobody can stop.
        try expect(phone.running, "every-running-relay-is-in-the-slot").toEqual(phone.slotFilled ? 1 : 0)
        // Of the taps in one step the first acts and the others change nothing.
        try expect(phone.operations, "one-operation-per-step").toEqual(w.state.count)
        try assert(!phone.changing, "the-slot-is-free-at-rest")
    }
}
