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
/// dropped_upstream, carrying, ready_idle. Version 1 has no stopping or
/// not-configured state: the relay withdraws when it stops and cannot announce
/// without its settings, so nothing could send them. They return with the change
/// that lets an app send them.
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
            let lost = stats.lastError?.hasPrefix("cellular lost") == true
            return .init(state: "cellular_not_ready", reason: lost ? "cellular_lost" : "cellular_unusable")
        }
        guard let inbound = stats.lastRouterInboundAt, now.timeIntervalSince(inbound) <= quietAfter else {
            return .init(state: "ready_idle")
        }
        // The router is sending. Nothing forwarded is the same evidence
        // RelayVerdict reads as "not relaying".
        return stats.upDatagrams > 0
            ? .init(state: "carrying")
            : .init(state: "dropped_upstream", reason: "dropped_upstream")
    }
}
