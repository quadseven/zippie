import Foundation
import TearHost
import ZippieCompanionKit

/// One tap, and how the relay behaves that it may start. The turns are part of
/// the generated input, so a replay token repeats the timing too.
struct Tap: Codable, Sendable, Equatable {
    let startFails: Bool
    let startTurns: Int
    let stopTurns: Int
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

/// Stands in for the network relay. Every call gives way for the turns its tap
/// names, as the real start and stop do, so another tap can run in between.
@MainActor
final class FakeRelay: ForegroundRelay {
    private let tap: Tap
    private(set) var isRunning = false
    private(set) var isStopping = false

    init(_ tap: Tap) { self.tap = tap }

    func start() async throws {
        await giveWay(tap.startTurns)
        if tap.startFails { throw StartFailed() }
        isRunning = true
    }

    func stop() async {
        isStopping = true
        await giveWay(tap.stopTurns)
        isStopping = false
        isRunning = false
    }

    /// Goes to the back of the main queue, once for each turn. `Task.yield()`
    /// passes through the shared thread pool, and the order in which two taps
    /// come back from there differs from run to run.
    private func giveWay(_ turns: Int) async {
        for _ in 0..<turns {
            await withCheckedContinuation { (next: CheckedContinuation<Void, Never>) in
                DispatchQueue.main.async { next.resume() }
            }
        }
    }
}

/// The planted bugs: the reservation is written and not seen.
enum PlantedBug: String {
    /// Never seen, which is the code before the guard was added.
    case ignoresReservation = "ignores-reservation"
    /// Not seen while a relay stops, so only a tap during `stop()` shows it.
    case ignoresReservationInStop = "ignores-reservation-in-stop"
}

/// The app's shared model, reduced to the slot. The switch is the kit's own.
@MainActor
final class Phone: ForegroundRelaySlot {
    private let bug: PlantedBug?
    private var reserved = false
    private var made: [FakeRelay] = []
    private var stopTaps = 0

    var foregroundRelay: FakeRelay?
    var foregroundChanging: Bool {
        get {
            switch bug {
            case nil: return reserved
            case .ignoresReservation: return false
            case .ignoresReservationInStop: return reserved && foregroundRelay?.isStopping != true
            }
        }
        set { reserved = newValue }
    }

    init(bug: PlantedBug?) { self.bug = bug }

    func tap(_ tap: Tap) async -> TapReply {
        let stops = foregroundRelay != nil && !foregroundChanging
        if stops { stopTaps += 1 }
        do {
            try await toggleForeground {
                let relay = FakeRelay(tap)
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
    private final class Replies: @unchecked Sendable {
        var values: [TapReply] = []
    }

    private let phone: Phone

    init(ctx: HostCtx) throws {
        let bug = ctx.bug.flatMap(PlantedBug.init(rawValue:))
        phone = try onMainActorSync { Phone(bug: bug) }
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
