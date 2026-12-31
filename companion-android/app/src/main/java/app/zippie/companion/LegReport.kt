package app.zippie.companion

import org.json.JSONObject

/**
 * What this relay says about its own leg, sent inside the announce it already
 * renews every 15 seconds (the relay heartbeat). While cellular is not bound the
 * phone does not announce (#603), and sends it on a withdraw instead.
 *
 * THE PHONE KNOWS WHY. On 2026-12-20 this phone's leg read as plain silence on
 * the hub for hours while the phone knew its cellular uplink was not ready and
 * that traffic was being dropped upstream. The router can only count missed
 * replies; this carries the fact the relay already had.
 *
 * LABELS ONLY. The vocabulary is defined once in docs/leg-report/schema.json
 * and LegReportTest reads the shared fixtures there. Never a raw error string,
 * address, network name or setting: [RelayStats.lastError] is free text and is
 * consulted here only to choose between two fixed labels, never copied.
 *
 * MIRRORS ZippieCompanionKit/LegReport.swift, same order, same labels.
 * Order, first that applies: paused, listener_not_ready, cellular_not_ready,
 * dropped_upstream, carrying, ready_idle. The iPhone also says `stopped` on its
 * goodbye. This app does not yet: its goodbye has the short reasons of
 * [LegAnnouncer]. There is no not-configured state: without its settings a phone
 * can send nothing.
 */
data class LegReport(val state: String, val reason: String? = null) {

    /** Says that nothing is wrong, which cannot explain why a phone is held. */
    val healthy: Boolean get() = state == "carrying" || state == "ready_idle"

    fun toJson(): JSONObject {
        val json = JSONObject().put("v", VERSION).put("state", state)
        if (reason != null) json.put("reason", reason)
        return json
    }

    companion object {
        const val VERSION = 1

        fun from(
            stats: RelayStats,
            nowMs: Long,
            quietAfterMs: Long = RelayVerdict.ROUTER_QUIET_AFTER_MS,
        ): LegReport {
            if (stats.budgetExhausted != null) return LegReport("paused", "budget_spent")
            if (stats.roamingHeld) return LegReport("paused", "roaming")
            if (!stats.listening) return LegReport("listener_not_ready", "listener_failed")
            if (!stats.cellularReady) {
                val lost = stats.lastError?.startsWith("cellular lost") == true
                return LegReport("cellular_not_ready", if (lost) "cellular_lost" else "cellular_unusable")
            }
            fun recent(atMs: Long?) = atMs != null && nowMs - atMs in 0..quietAfterMs
            if (!recent(stats.lastRouterInboundAtMs)) return LegReport("ready_idle")
            // The router is sending, and home answers every keepalive. A count
            // of packets sent would say "carrying" for good after the first one.
            if (recent(stats.lastHomeReplyAtMs)) return LegReport("carrying")
            // The first packet after a pause has had no time for an answer.
            val asked = stats.unansweredSinceMs
            return if (asked != null && nowMs - asked > quietAfterMs) {
                LegReport("dropped_upstream", "dropped_upstream")
            } else {
                LegReport("ready_idle")
            }
        }

        /**
         * Since when the router has been sending without an answer from home,
         * for a packet that arrives now. A pause of the router, or a clock that
         * went back, starts it again.
         */
        fun unansweredSince(
            sinceMs: Long?,
            lastInboundAtMs: Long?,
            nowMs: Long,
            quietAfterMs: Long = RelayVerdict.ROUTER_QUIET_AFTER_MS,
        ): Long =
            if (sinceMs != null && lastInboundAtMs != null && nowMs - lastInboundAtMs in 0..quietAfterMs) {
                sinceMs
            } else {
                nowMs
            }
    }
}
