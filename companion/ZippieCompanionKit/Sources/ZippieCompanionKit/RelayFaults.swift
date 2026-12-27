import Foundation

/// A source recovers independently. Declaration order gives the legacy
/// lastError field a stable priority when several operations are failing.
public enum FaultSource: String, CaseIterable, Hashable, Codable, Sendable {
    /// The cellular connection is unavailable or failed. Cleared by `.ready`.
    case cellular

    /// The Wi-Fi listener is unavailable or failed. Cleared by `.ready`.
    case listener

    /// Router to home, the cellular half: the send to home.
    case cellSend

    /// Home to router, the cellular half: the receive from home.
    case cellReceive

    /// Home to router, the Wi-Fi half: the send to the router.
    case lanSend

    /// Router to home, the Wi-Fi half: the receive from the router.
    case lanReceive

    /// The listener refused a non-local source. Settled by valid router traffic.
    case routerSource
}

/// One source that has failed at least once since the relay started.
///
/// `current == false` means it has worked or been cleared since: something that
/// happened, not something that is wrong.
public struct RelayFault: Equatable, Codable, Sendable {
    public let source: FaultSource
    /// The latest failure's own words.
    public let message: String
    /// Every failure of this source since the relay started.
    public let count: Int
    public let lastAt: Date
    public let current: Bool

    public init(source: FaultSource,
                message: String,
                count: Int,
                lastAt: Date,
                current: Bool) {
        self.source = source
        self.message = message
        self.count = count
        self.lastAt = lastAt
        self.current = current
    }
}

/// Keep one record per operation. A packet fault needs a success and a
/// quiet interval since the last failure. A readiness event is conclusive.
struct RelayFaults: Sendable {
    /// Fifteen heartbeats. A fault that returns more slowly than this reads as
    /// over in between, and its count and age still say that it returns.
    static let settleInterval: TimeInterval = 30

    private struct Slot: Sendable {
        var message = ""
        var count = 0
        var lastAt = Date.distantPast
        /// Failed, and not seen to work since.
        var unanswered = false
        /// Cleared by an event that settles it at once, so it does not wait out
        /// the settling time.
        var closed = false
    }

    private var slots: [FaultSource: Slot] = [:]

    mutating func failed(_ source: FaultSource, message: String, at now: Date = Date()) {
        var slot = slots[source] ?? Slot()
        slot.message = message
        slot.count += 1
        slot.lastAt = now
        slot.closed = false
        slot.unanswered = true
        slots[source] = slot
    }

    /// `source` did its job once. Cheap to call for every datagram.
    mutating func worked(_ source: FaultSource) {
        guard !slots.isEmpty, var slot = slots[source], slot.unanswered else { return }
        slot.unanswered = false
        slots[source] = slot
    }

    /// What `source` was failing on is gone, so it is over now rather than
    /// after the settling time: cellular is ready, or the listener is ready.
    /// Not for the packet path, which cannot know that one good send ended
    /// anything.
    mutating func cleared(_ source: FaultSource) {
        guard var slot = slots[source] else { return }
        slot.unanswered = false
        slot.closed = true
        slots[source] = slot
    }

    mutating func receivedRouterDatagram() {
        worked(.lanReceive)
        worked(.routerSource)
    }

    mutating func sentDatagram(upstream: Bool) {
        worked(upstream ? .cellSend : .lanSend)
    }

    /// Every source that has failed since the relay started, in order of
    /// importance. Empty when nothing has.
    func snapshot(at now: Date = Date()) -> [RelayFault] {
        guard !slots.isEmpty else { return [] }
        var out: [RelayFault] = []
        for source in FaultSource.allCases {
            guard let slot = slots[source], slot.count > 0 else { continue }
            out.append(RelayFault(
                source: source,
                message: slot.message,
                count: slot.count,
                lastAt: slot.lastAt,
                current: isCurrent(slot, at: now)
            ))
        }
        return out
    }

    private func isCurrent(_ slot: Slot, at now: Date) -> Bool {
        if slot.unanswered { return true }
        if slot.closed { return false }
        let elapsed = now.timeIntervalSince(slot.lastAt)
        // A clock that stepped back reads as settled: the operation has worked,
        // and a wrong clock must not hold an alarming line for hours.
        return elapsed >= 0 && elapsed < Self.settleInterval
    }

    /// The words for `CellularRelay.Stats.lastError`: the most important fault
    /// that is still happening, or nil when none is.
    static func current(_ faults: [RelayFault]) -> String? {
        faults.first(where: \.current)?.message
    }
}

/// The fault lines of the Relay screen. Kept out of the SwiftUI view so the
/// words and the warning choice can be proven without a phone.
public enum RelayFaultLines {

    public struct Line: Equatable, Sendable {
        public let text: String
        public let alarming: Bool

        public init(text: String, alarming: Bool) {
            self.text = text
            self.alarming = alarming
        }
    }

    /// `now` is the time of the report the faults came with, so a line's age
    /// belongs to the same moment as its count.
    public static func of(_ faults: [RelayFault], at now: Date) -> [Line] {
        // Still wrong first; what is over never sits above it.
        let current = faults.filter(\.current)
        let over = faults.filter { !$0.current }
        return current.map { Line(text: "\($0.message) (\(history($0, at: now)))", alarming: true) }
            + over.map { Line(text: "Earlier: \($0.message) (\(history($0, at: now)))", alarming: false) }
    }

    private static func history(_ fault: RelayFault, at now: Date) -> String {
        let times = fault.count == 1 ? "once" : "\(fault.count) times"
        let age = RelayVerdict.ago(max(0, now.timeIntervalSince(fault.lastAt)))
        return fault.count == 1 ? "\(times), \(age) ago" : "\(times), last \(age) ago"
    }
}
