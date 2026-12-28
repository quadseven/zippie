import Foundation
import TearHost
import ZippieCompanionKit

struct Tap: Codable, Sendable, Equatable {
    let startFails: Bool
}

struct TapReply: Codable, Sendable, Equatable {
    let failed: Bool
}

struct RelaySnapshot: Codable, Sendable, Equatable {
    var slotFilled = false
    var changing = false
    /// Relays that started and were not stopped.
    var running = 0
    /// Starts and stops the taps carried out.
    var operations = 0
}

struct StartFailed: Error {}

/// Stands in for the network relay. Every call gives way a few times, as the
/// real start and stop do, so another tap can run in between.
@MainActor
final class FakeRelay: ForegroundRelay {
    private let fails: Bool
    private(set) var isRunning = false

    init(fails: Bool) { self.fails = fails }

    func start() async throws {
        await giveWay()
        if fails { throw StartFailed() }
        isRunning = true
    }

    func stop() async {
        await giveWay()
        isRunning = false
    }

    private func giveWay() async {
        for _ in 0..<3 { await Task.yield() }
    }
}

/// The app's shared model, reduced to the slot. The switch is the kit's own.
@MainActor
final class Phone: ForegroundRelaySlot {
    /// The planted bug: the reservation is written and never seen, which is
    /// the code before the guard was added.
    private let ignoresReservation: Bool
    private var reserved = false
    private var made: [FakeRelay] = []
    private var stopTaps = 0

    var foregroundRelay: FakeRelay?
    var foregroundChanging: Bool {
        get { ignoresReservation ? false : reserved }
        set { reserved = newValue }
    }

    init(ignoresReservation: Bool) { self.ignoresReservation = ignoresReservation }

    func tap(_ tap: Tap) async -> TapReply {
        let stops = foregroundRelay != nil && !foregroundChanging
        if stops { stopTaps += 1 }
        do {
            try await toggleForeground {
                let relay = FakeRelay(fails: tap.startFails)
                made.append(relay)
                return relay
            }
            return TapReply(failed: false)
        } catch {
            return TapReply(failed: true)
        }
    }

    func snapshot() -> RelaySnapshot {
        RelaySnapshot(slotFilled: foregroundRelay != nil, changing: reserved,
                      running: made.filter(\.isRunning).count,
                      operations: made.count + stopTaps)
    }
}

/// The host. The serving loop blocks its own thread; the taps of one round
/// start together on the main actor, as two touches in the app do.
final class RelayToggleApp: TearHostApp, @unchecked Sendable {
    static let plantedBug = "ignores-reservation"

    private final class Replies: @unchecked Sendable {
        var values: [TapReply] = []
    }

    private let phone: Phone

    init(ctx: HostCtx) throws {
        let planted = ctx.bug == Self.plantedBug
        phone = try onMainActorSync { Phone(ignoresReservation: planted) }
    }

    func act(_ action: Tap, ctx: HostCtx) throws -> TapReply {
        try round([action], ctx: ctx)[0]
    }

    func round(_ actions: [Tap], ctx: HostCtx) throws -> [TapReply] {
        let phone = self.phone
        let replies = Replies()
        let done = DispatchSemaphore(value: 0)
        Task { @MainActor in
            let taps = actions.map { action in
                Task { @MainActor in await phone.tap(action) }
            }
            for tap in taps {
                let reply = await tap.value
                replies.values.append(reply)
            }
            done.signal()
        }
        done.wait()
        return replies.values
    }

    func observe(ctx: HostCtx) -> RelaySnapshot? {
        let phone = self.phone
        return try? onMainActorSync { phone.snapshot() }
    }
}
