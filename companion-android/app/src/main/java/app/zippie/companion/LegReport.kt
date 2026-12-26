package app.zippie.companion

import org.json.JSONObject

/**
 * What this relay says about its own leg, sent inside the announce it already
 * renews every 15 seconds (the relay heartbeat). While cellular is not bound the
 * phone does not announce (zippie#603), and sends it on a withdraw instead.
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
 * dropped_upstream, carrying, ready_idle. Version 1 has no stopping or
 * not-configured state: this relay withdraws when it stops and cannot announce
 * without its settings, so nothing could send them. They return with the change
 * that lets an app send them.
 */
data class LegReport(val state: String, val reason: String? = null) {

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
            if (!stats.listening) return LegReport("listener_not_ready", "listener_failed")
            if (!stats.cellularReady) {
                val lost = stats.lastError?.startsWith("cellular lost") == true
                return LegReport("cellular_not_ready", if (lost) "cellular_lost" else "cellular_unusable")
            }
            val inbound = stats.lastRouterInboundAtMs
            val routerTalking = inbound != null && nowMs - inbound <= quietAfterMs
            if (!routerTalking) return LegReport("ready_idle")
            // The router is sending and nothing has left this phone: the same
            // evidence RelayVerdict.NotForwarding reads.
            return if (stats.upDatagrams > 0) LegReport("carrying")
            else LegReport("dropped_upstream", "dropped_upstream")
        }
    }
}
