import Foundation

/// What this relay says about its own leg, sent inside the announce it already
/// renews every 15 seconds (the relay heartbeat).
///
/// THE PHONE KNOWS WHY. The router can only count missed replies; the relay
/// already knows whether its cellular path is ready, whether its listener is
/// bound and whether traffic it was sent went nowhere. This carries that.
///
/// LABELS ONLY. The vocabulary is defined once in docs/leg-report/schema.json
/// and LegReportTests reads the shared fixtures there. Never a raw error
/// string, address, network name or setting: `CellularRelay.Stats.lastError`
/// is free text and is consulted only to choose between two fixed labels.
///
/// MIRRORS companion-android LegReport.kt, same order, same labels. Order, first
/// that applies: paused, listener_not_ready, cellular_not_ready,
/// dropped_upstream, carrying, ready_idle. A relay that has stopped sends
/// `stopped` on its goodbye instead (`RelayStopReason`). There is no
/// not-configured state: without its settings a phone can send nothing.
public struct LegReport: Equatable, Sendable {
    public static let version = 1

    public let state: String
    public let reason: String?

    public init(state: String, reason: String? = nil) {
        self.state = state
        self.reason = reason
    }

    /// The announce body's `leg_report` object.
    public var json: [String: Any] {
        var fields: [String: Any] = ["v": Self.version, "state": state]
        if let reason { fields["reason"] = reason }
        return fields
    }

    public static func from(_ stats: CellularRelay.Stats, now: Date = Date(),
                            quietAfter: TimeInterval = RelayVerdict.routerQuietAfter) -> LegReport {
        if stats.budgetExhausted != nil { return .init(state: "paused", reason: "budget_spent") }
        if stats.listenerState != "ready" {
            return .init(state: "listener_not_ready", reason: "listener_failed")
        }
        if !stats.cellularReady {
            // Older reports carried only the error text.
            let lost = stats.hadCellular || stats.lastError?.hasPrefix("cellular lost") == true
            return .init(state: "cellular_not_ready", reason: lost ? "cellular_lost" : "cellular_unusable")
        }
        func recent(_ at: Date?) -> Bool {
            at.map { (0...quietAfter).contains(now.timeIntervalSince($0)) } ?? false
        }
        guard recent(stats.lastRouterInboundAt) else { return .init(state: "ready_idle") }
        // The router is sending, and home answers every keepalive. A count of
        // packets sent would say "carrying" for good after the first one.
        if recent(stats.lastHomeReplyAt) { return .init(state: "carrying") }
        // The first packet after a pause has had no time for an answer.
        guard let asked = stats.unansweredSince, now.timeIntervalSince(asked) > quietAfter else {
            return .init(state: "ready_idle")
        }
        return .init(state: "dropped_upstream", reason: "dropped_upstream")
    }

    /// Since when the router has been sending without an answer from home, for
    /// a packet that arrives now. A pause of the router, or a clock that went
    /// back, starts it again.
    static func unansweredSince(_ since: Date?, lastInbound: Date?, now: Date,
                                quietAfter: TimeInterval = RelayVerdict.routerQuietAfter) -> Date {
        guard let since, let lastInbound,
              (0...quietAfter).contains(now.timeIntervalSince(lastInbound)) else { return now }
        return since
    }
}
