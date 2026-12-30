package app.zippie.companion

/**
 * What can go wrong in the relay, one entry per thing that can be seen to work
 * again on its own.
 *
 * ONE PER OPERATION, NOT ONE PER RELAY. A single "last error" could only be
 * cleared by a single event, and that event was a cellular bind: one send that
 * failed while the phone's Wi-Fi was away stayed on the screen, in red, for as
 * long as cellular stayed up. An operation here is cleared only by itself, so a
 * LAN send that worked says nothing about cellular, and the reverse.
 *
 * DECLARATION ORDER IS THE ORDER OF IMPORTANCE. [RelayFaults.current] reports
 * the first source that is failing, never the most recent one, so two faults at
 * once do not take turns on the screen.
 */
enum class FaultSource {
    /** The relay could not start, or is stopping. Nothing clears it. */
    RELAY,

    /** The cellular network is lost, or would not bind. Cleared by a bind. */
    CELLULAR,

    /** Router to home, the cellular half: the send to home. */
    CELL_SEND,

    /** Home to router, the cellular half: the receive from home. */
    CELL_RECEIVE,

    /** Home to router, the Wi-Fi half: the send to the router. */
    LAN_SEND,

    /** Router to home, the Wi-Fi half: the receive from the router. */
    LAN_RECEIVE,

    /** The leg socket is not pinned to Wi-Fi. Cleared by a pin that took. */
    LEG_PIN,
}

/**
 * One source that has failed at least once since the relay started.
 *
 * [current] false means it has worked since: something that happened, not
 * something that is wrong.
 */
data class RelayFault(
    val source: FaultSource,
    /** The latest failure's own words. */
    val message: String,
    /** Every failure of this source since the relay started. */
    val count: Long,
    val lastAtMs: Long,
    val current: Boolean,
)

/**
 * The relay's faults, and whether each is still happening.
 *
 * THE RULE. A packet operation is failing until it has worked again AND
 * [SETTLE_MS] has passed since it last failed. Both halves are needed. Without
 * the first, a fault on a relay that has gone quiet would clear itself with no
 * evidence that anything was mended. Without the second, sends that fail and
 * work in turn would flip between red and clear on every report. With both, a
 * fault that comes and goes stays one steady red line whose count climbs, at
 * the price of a single failure staying red for up to [SETTLE_MS] after the
 * send that proved it over.
 *
 * THE PACKET PATH CALLS [worked] FOR EVERY DATAGRAM. It is one volatile read
 * when nothing is wrong, and one volatile write after a failure: no lock, no
 * allocation, no clock and no publish. The two-second heartbeat carries the
 * change to the screen. Failures are the rare path and may take the lock.
 */
class RelayFaults(private val settleMs: Long = SETTLE_MS) {

    private class Slot {
        /** Failed, and not seen to work since. */
        @Volatile var unanswered = false

        // Below, guarded by the slot's own lock.
        var message = ""
        var count = 0L
        var lastAtMs = 0L

        /** Cleared by an event that settles it at once, so it does not wait
         *  out the settling time. */
        var closed = false
    }

    private val slots = Array(FaultSource.entries.size) { Slot() }

    fun failed(source: FaultSource, message: String, nowMs: Long = System.currentTimeMillis()) {
        val slot = slots[source.ordinal]
        synchronized(slot) {
            slot.message = message
            slot.count++
            slot.lastAtMs = nowMs
            slot.closed = false
            slot.unanswered = true
        }
    }

    /** [source] did its job once. Safe to call for every datagram. */
    fun worked(source: FaultSource) {
        val slot = slots[source.ordinal]
        if (slot.unanswered) slot.unanswered = false
    }

    /**
     * What [source] was failing on is gone, so it is over now rather than after
     * the settling time: cellular has bound, or the socket has been pinned. Not
     * for the packet path, which cannot know that one good send ended anything.
     */
    fun cleared(source: FaultSource) {
        val slot = slots[source.ordinal]
        synchronized(slot) {
            slot.unanswered = false
            slot.closed = true
        }
    }

    /** Every source that has failed since the relay started, in order of
     *  importance. Empty, and allocates no list, when nothing has. */
    fun snapshot(nowMs: Long = System.currentTimeMillis()): List<RelayFault> {
        var out: MutableList<RelayFault>? = null
        for (source in FaultSource.entries) {
            val slot = slots[source.ordinal]
            val fault = synchronized(slot) {
                if (slot.count == 0L) null
                else RelayFault(source, slot.message, slot.count, slot.lastAtMs, isCurrent(slot, nowMs))
            } ?: continue
            out = (out ?: mutableListOf()).apply { add(fault) }
        }
        return out ?: emptyList()
    }

    private fun isCurrent(slot: Slot, nowMs: Long): Boolean {
        if (slot.unanswered) return true
        if (slot.closed) return false
        // A clock that stepped back reads as settled: the operation has worked,
        // and a wrong clock must not hold a red line for hours.
        return nowMs - slot.lastAtMs in 0 until settleMs
    }

    companion object {
        /** Fifteen heartbeats. A fault that returns more slowly than this reads
         *  as over in between, and its count and age still say that it returns. */
        const val SETTLE_MS = 30_000L

        /** The words for [RelayStats.lastError]: the most important fault that
         *  is still happening, or null when none is. */
        fun current(faults: List<RelayFault>): String? = faults.firstOrNull { it.current }?.message
    }
}

/** The fault lines of the Relay screen. Kept out of the composable so the words
 *  and the colour choice can be proven without a phone. */
object RelayFaultLines {

    data class Line(val text: String, val alarming: Boolean)

    /** [nowMs] is the time of the report the faults came with, so a line's age
     *  belongs to the same moment as its count. */
    fun of(faults: List<RelayFault>, nowMs: Long): List<Line> {
        // Still wrong first; what is over never sits above it.
        val (current, over) = faults.partition { it.current }
        return current.map { Line("${it.message} (${history(it, nowMs)})", alarming = true) } +
            over.map { Line("Earlier: ${it.message} (${history(it, nowMs)})", alarming = false) }
    }

    private fun history(fault: RelayFault, nowMs: Long): String {
        val times = if (fault.count == 1L) "once" else "${fault.count} times"
        val age = RelayVerdict.ago((nowMs - fault.lastAtMs).coerceAtLeast(0))
        return if (fault.count == 1L) "$times, $age ago" else "$times, last $age ago"
    }
}
