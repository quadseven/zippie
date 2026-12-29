import Foundation

/// When a phone with no mobile data stops offering its relay (#911).
///
/// A phone whose mobile data is off, or which has no signal, cannot carry
/// anything for the bond. Before this rule it went on announcing itself as a
/// leg, holding its socket and renewing its lease, and the router kept a leg
/// that could never answer.
///
/// The rule is a pure value: the system's own word about mobile data goes in,
/// an effect comes out, and time is a number the caller supplies. Nothing here
/// knows about a clock, a timer or a radio.
///
/// - `.starting`: nothing has been said yet. The relay runs as it always has.
/// - `.offering`: mobile data is available and the leg is offered.
/// - `.holding`: mobile data is gone and the leg is KEPT for `hold` seconds, so
///   a lift, a tunnel or a momentary loss costs the bond nothing.
/// - `.resting`: the hold ran out. The leg is withdrawn and nothing runs until
///   mobile data comes back. There is no timer in this phase at all.
///
/// A rejoin that home never answers is not a comeback: the time spent without
/// mobile data stays owed, so two silent gaps add up to one hold rather than
/// buying a fresh one each. One fresh answer from home empties the wait.
///
/// The wiring - the path monitor that feeds it, the one sleep that holds, and
/// the stop and start each effect carries out - is the tunnel extension's. It
/// supplies the clock, which must keep running while the phone sleeps, so a
/// gap is measured as the time it really was.
public struct MobileDataOffer: Equatable, Sendable {

    public enum Phase: String, Equatable, Sendable, CaseIterable {
        case starting, offering, holding, resting
    }

    /// What the caller has to do about the message it just delivered.
    public enum Effect: Equatable, Sendable {
        /// Nothing.
        case none
        /// Withdraw the leg and stop everything that sends or ticks.
        case rest
        /// Start it all again.
        case offer
    }

    /// How long a phone keeps its leg without mobile data before it rests.
    public static let hold: TimeInterval = 60

    public private(set) var phase: Phase = .starting

    private let hold: TimeInterval
    /// Time already spent without mobile data since the last answer from home.
    private var owed: TimeInterval = 0
    /// When mobile data was lost, for the hold that is running now.
    private var lostAt: TimeInterval?
    /// What `homeReplies` read when the phone last joined, so an answer that
    /// was already counted before the join cannot pass for a fresh one.
    private var repliesAtJoin: Int = 0

    public init(hold: TimeInterval = MobileDataOffer.hold) {
        self.hold = hold
    }

    /// The system's word about mobile data.
    ///
    /// `homeReplies` is the relay's running count of datagrams home has sent
    /// back over cellular. It is read on every entry to `.offering`, so a
    /// count that moved while the phone was away is not mistaken for an answer
    /// to this join.
    ///
    /// A MESSAGE THAT FINDS THE HOLD ALREADY OVER RESTS FIRST, whatever it
    /// says. The hold's timer sleeps on a clock the phone's own sleep can hold
    /// back, so the message that wakes the phone may be the first thing to
    /// find the hold expired - and a gap longer than the hold withdraws the
    /// leg once even when the same message says mobile data is back. A caller
    /// that means to act on that news calls again and gets `.offer`.
    @discardableResult
    public mutating func mobileData(_ available: Bool, at now: TimeInterval,
                                    homeReplies: Int) -> Effect {
        if phase == .holding, let lostAt = lostAt, expired(lostAt, at: now) { return rest() }
        if available {
            switch phase {
            case .starting:
                phase = .offering
                repliesAtJoin = homeReplies
                return .none
            case .offering:
                return .none
            case .holding:
                // Leaving the hold: the gap is owed, unless the clock went
                // backwards, in which case it is not a gap at all.
                if let lostAt = lostAt { owed += max(0, now - lostAt) }
                lostAt = nil
                phase = .offering
                repliesAtJoin = homeReplies
                // The leg was never withdrawn, so nothing restarts.
                return .none
            case .resting:
                phase = .offering
                repliesAtJoin = homeReplies
                return .offer
            }
        }
        switch phase {
        case .starting, .offering:
            phase = .holding
            lostAt = now
            repliesAtJoin = homeReplies
            return .none
        case .holding:
            // The same news twice: the hold that is running is unchanged.
            return .none
        case .resting:
            // Never a second withdraw.
            return .none
        }
    }

    /// The hold ran out - or did not. Only ever asked while `.holding`.
    @discardableResult
    public mutating func holdExpired(at now: TimeInterval) -> Effect {
        guard phase == .holding, let lostAt = lostAt else { return .none }
        // A clock that went backwards never rests; the caller re-arms.
        if now < lostAt { return .none }
        guard expired(lostAt, at: now) else { return .none }
        return rest()
    }

    /// How long the hold still has to run, or nil when no hold is running.
    public func holdEnds(at now: TimeInterval) -> TimeInterval? {
        guard phase == .holding, let lostAt = lostAt else { return nil }
        return max(0, lostAt + (hold - owed) - now)
    }

    /// What the relay has counted of answers from home since it started.
    ///
    /// Only while `.offering`, and only a count above the one read at the
    /// join: one fresh answer empties any wait that grew from earlier silent
    /// joins.
    public mutating func homeReplies(_ count: Int) {
        guard phase == .offering, count > repliesAtJoin else { return }
        owed = 0
    }

    /// Whether the hold that began at `lostAt` has run out by `now`. A clock
    /// that went backwards is never expired, which is what the caller re-arms
    /// for.
    private func expired(_ lostAt: TimeInterval, at now: TimeInterval) -> Bool {
        now - lostAt >= hold - owed
    }

    /// The one way into `.resting`, so the phase and what is owed cannot be
    /// left half set by two paths.
    private mutating func rest() -> Effect {
        phase = .resting
        owed = 0
        lostAt = nil
        return .rest
    }

    public var isResting: Bool { phase == .resting }

    /// Whether the leg is still this phone's to keep.
    public var keepsLeg: Bool { phase != .resting }
}
