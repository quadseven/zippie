import Foundation

/// The announcer's outcome, carried on the relay report so the app can show
/// it without parsing a log line (zippie#713).
public struct RelayAnnounce: Sendable, Equatable, Codable {
    public enum Kind: String, Sendable, Codable {
        case accepted
        case refused
        case unreachable
    }

    public var kind: Kind
    public var reason: String?

    public init(kind: Kind, reason: String? = nil) {
        self.kind = kind
        self.reason = reason
    }

    /// The outcome itself. Accepted carries no reason.
    public init(_ outcome: LegAnnouncer.Outcome) {
        switch outcome {
        case .announced:
            self.init(kind: .accepted, reason: nil)
        case .refused(let why):
            self.init(kind: .refused, reason: why)
        case .unreachable(let why):
            self.init(kind: .unreachable, reason: why)
        }
    }
}

/// A relay report plus the time it was written.
///
/// The timestamp is not decoration. Once the relay moves into the Network
/// Extension, the app can no longer see the relay object - it sees only
/// whatever the extension last left behind. "Zero packets" then has two
/// completely different meanings:
///
///   - the extension is alive and the router simply has not sent anything yet
///   - the extension is dead (crashed, jetsammed for exceeding the extension
///     memory limit, or never started) and these counters are a corpse
///
/// Without a heartbeat those are indistinguishable, and the UI would show a
/// confident "0 pkt" while the leg carried nothing. So the provider rewrites
/// this record on a fixed interval even when nothing changed, and a report
/// older than the interval means "not reporting", not "idle".
public struct RelayStatus: Sendable, Equatable, Codable {
    public var stats: CellularRelay.Stats
    public var updatedAt: Date
    /// Nil when this report was written before the outcome was stored, or
    /// when the relay has not announced. Missing on decode so an older
    /// extension's report still reads.
    public var announce: RelayAnnounce?

    /// The extension withdrew this phone's leg because it had no mobile data
    /// for the whole hold, and stopped everything that sends or ticks (#911).
    ///
    /// A resting report is soon stale and stays that way, which
    /// is the point: nothing rewrites it. `RelayVerdict` and
    /// `RelaySupervision` read this before they read the timestamp, so a
    /// deliberate silence is never mistaken for a dead extension.
    public var resting: Bool

    /// The beat this report was written at: `heartbeatInterval`, or
    /// `LegPace.idleBeat` on an idle leg (#911). It travels with the report
    /// because the limits depend on it: ten quiet seconds are a fault at the
    /// fast beat and nothing at all at the slow one.
    public var every: TimeInterval

    public init(stats: CellularRelay.Stats, updatedAt: Date,
                announce: RelayAnnounce? = nil, resting: Bool = false,
                every: TimeInterval = RelayStatus.heartbeatInterval) {
        self.stats = stats
        self.updatedAt = updatedAt
        self.announce = announce
        self.resting = resting
        self.every = every
    }

    private enum CodingKeys: String, CodingKey {
        case stats, updatedAt, announce, resting, every
    }

    /// A report written by an extension from before #911 carries no `resting`
    /// key. A stored property with a default does NOT make the synthesized
    /// decoder tolerate a missing key, so this is written out: an older report
    /// decodes as not resting rather than failing to decode at all.
    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        stats = try container.decode(CellularRelay.Stats.self, forKey: .stats)
        updatedAt = try container.decode(Date.self, forKey: .updatedAt)
        announce = try container.decodeIfPresent(RelayAnnounce.self, forKey: .announce)
        resting = try container.decodeIfPresent(Bool.self, forKey: .resting) ?? false
        // A build that knew one beat only wrote at it. Held between the two
        // beats, so a damaged number cannot keep a dead relay looking alive.
        let written = try container.decodeIfPresent(TimeInterval.self, forKey: .every) ?? Self.heartbeatInterval
        every = min(max(written, Self.heartbeatInterval), LegPace.idleBeat)
    }

    /// How often the provider is expected to rewrite the record.
    public static let heartbeatInterval: TimeInterval = 2

    /// Generous multiple of the heartbeat. A phone under memory pressure can
    /// stall a background task for a few seconds without being dead, and
    /// flapping "stale" on every hiccup would train the operator to ignore it.
    public static let stalenessThreshold: TimeInterval = 5 * heartbeatInterval

    /// Slower persistence floor for unchanged idle heartbeats. Strictly below
    /// `stalenessThreshold` (10s) and `RelaySupervision.heartbeatStoppedAfter`
    /// (30s), leaving a full heartbeat of jitter margin so a healthy idle
    /// tunnel never reads as stale or heartbeat-stopped.
    public static let idleKeepaliveInterval: TimeInterval = 4 * heartbeatInterval

    /// From this age on the screen says "not reporting". At the idle beat two
    /// whole beats may be missed.
    public var staleAfter: TimeInterval {
        every > Self.heartbeatInterval ? 3 * every : Self.stalenessThreshold
    }

    public func isStale(asOf now: Date = Date(), threshold: TimeInterval? = nil) -> Bool {
        now.timeIntervalSince(updatedAt) > threshold ?? staleAfter
    }
}

/// Change-gated persistence policy for `RelayStatusStore`.
///
/// Flushes immediately on the first report or whenever any field of
/// `CellularRelay.Stats` changes, and suppresses unchanged idle writes until
/// `idleKeepaliveInterval` elapses. A resting report is written once, when the
/// phone goes to rest, and is never kept alive after that (#911).
public struct RelayStatusFlushPolicy: Sendable {
    public let idleKeepaliveInterval: TimeInterval
    private var lastFlushedStats: CellularRelay.Stats?
    private var lastFlushedAt: Date?
    /// Whether the last write said the phone was resting. Resting changes what
    /// an otherwise identical report MEANS, so it is part of what the gate
    /// compares (#911).
    private var lastFlushedResting = false
    /// The beat the last write named. It changes the limits a reader applies,
    /// so a new beat is written at once: left to the keepalive, the stored
    /// report would still name the fast beat and read as "not reporting" before
    /// the next slow one (#911).
    private var lastFlushedEvery: TimeInterval?

    public init(idleKeepaliveInterval: TimeInterval = RelayStatus.idleKeepaliveInterval) {
        self.idleKeepaliveInterval = idleKeepaliveInterval
    }

    public func shouldFlush(_ stats: CellularRelay.Stats, at now: Date = Date(),
                            resting: Bool = false,
                            every: TimeInterval = RelayStatus.heartbeatInterval) -> Bool {
        guard let lastStats = lastFlushedStats, let lastAt = lastFlushedAt else {
            return true
        }
        // THE RESTING REPORT IS WRITTEN ONCE (#911). Nothing ticks at rest, so
        // there is no heartbeat to keep alive, and a keepalive write would only
        // make a deliberate silence look like a live report.
        if resting, lastFlushedResting {
            return false
        }
        if stats != lastStats {
            return true
        }
        if resting != lastFlushedResting || every != lastFlushedEvery {
            return true
        }
        let elapsed = now.timeIntervalSince(lastAt)
        if elapsed < 0 {
            return true
        }
        return elapsed >= idleKeepaliveInterval
    }

    public mutating func recordFlush(_ stats: CellularRelay.Stats, at now: Date = Date(),
                                     resting: Bool = false,
                                     every: TimeInterval = RelayStatus.heartbeatInterval) {
        lastFlushedStats = stats
        lastFlushedAt = now
        lastFlushedResting = resting
        lastFlushedEvery = every
    }

    public mutating func reset() {
        lastFlushedStats = nil
        lastFlushedAt = nil
    }
}

/// Cross-process handoff of the relay's counters, app group defaults as the
/// mailbox.
///
/// UserDefaults rather than a file or a socket because the payload is tiny,
/// write-often/read-often, and needs no ordering guarantees: the app only ever
/// wants the LATEST snapshot, and a lost intermediate write costs nothing. A
/// file would need its own atomic-replace dance for the same result.
public enum RelayStatusStore {
    static let key = "relayStatus"

    /// Stored as JSON rather than as separate defaults keys so a reader can
    /// never observe a half-updated report - four counters written one at a
    /// time can be read mid-write and show up 12 / down 0 for a frame.
    public static func write(_ stats: CellularRelay.Stats,
                             announce: RelayAnnounce? = nil,
                             to defaults: UserDefaults,
                             at now: Date = Date(),
                             resting: Bool = false,
                             every: TimeInterval = RelayStatus.heartbeatInterval) {
        let status = RelayStatus(stats: stats, updatedAt: now, announce: announce, resting: resting, every: every)
        guard let data = try? JSONEncoder().encode(status) else { return }
        defaults.set(data, forKey: key)
    }

    /// Writes `stats` only when `policy` decides a flush is needed, updating
    /// `policy` when the write lands. Returns true when a write was performed.
    @discardableResult
    public static func writeIfNeeded(_ stats: CellularRelay.Stats,
                                     announce: RelayAnnounce? = nil,
                                     to defaults: UserDefaults,
                                     policy: inout RelayStatusFlushPolicy,
                                     at now: Date = Date(),
                                     resting: Bool = false,
                                     every: TimeInterval = RelayStatus.heartbeatInterval) -> Bool {
        guard policy.shouldFlush(stats, at: now, resting: resting, every: every) else { return false }
        write(stats, announce: announce, to: defaults, at: now, resting: resting, every: every)
        policy.recordFlush(stats, at: now, resting: resting, every: every)
        return true
    }

    public static func read(from defaults: UserDefaults) -> RelayStatus? {
        guard let data = defaults.data(forKey: key) else { return nil }
        return try? JSONDecoder().decode(RelayStatus.self, from: data)
    }

    /// Called by the provider on a clean stop. Clearing is deliberately
    /// different from writing a zeroed report: absent means "nothing is
    /// running", which is the truth after `stopTunnel`, whereas a zeroed
    /// report would read as "running and carrying nothing".
    public static func clear(from defaults: UserDefaults) {
        defaults.removeObject(forKey: key)
    }
}
