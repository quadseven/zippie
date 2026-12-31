package app.zippie.companion

/**
 * How fast the relay's heartbeat runs: every 2 seconds in use, every 10 when
 * the leg is idle (zippie#911).
 *
 * IDLE IS A VOLUME, NOT SILENCE. A leg is never silent: the router asks every
 * leg twice a second and checks delivery every 15 seconds, about 16 KB a minute
 * at rest. So a leg is idle when fewer than [IDLE_BELOW_BYTES] went through it
 * in the last [WINDOW_MS], both directions together. A call is far above that.
 *
 * The same numbers as `LegPace` in ZippieCompanionKit. The rule is written in
 * the ticket.
 *
 * [beat] and [reset] belong to the heartbeat thread. The packet threads call
 * only [traffic], which is one volatile read until the leg is busy again.
 */
class LegPace {

    private data class Sample(val atMs: Long, val bytes: Long)

    private val lock = Object()
    private val samples = ArrayDeque<Sample>()
    private var woken = false

    /** Not idle again before this moment, once traffic has ended an idle spell. */
    private var notBeforeMs: Long? = null

    /** The running total that ends the slow beat. [NEVER] at the fast one. */
    @Volatile private var busyAtBytes = NEVER

    @Volatile var idle: Boolean = false
        private set

    /** The pause until the next beat, and what the report says about itself. */
    val everyMs: Long get() = if (idle) IDLE_BEAT_MS else RelayReport.HEARTBEAT_MS

    /**
     * One beat: [totalBytes] is the relay's running count at [nowMs], on a clock
     * that keeps running while the phone sleeps.
     *
     * A relay is not idle before it has been watched for a whole window, and
     * not again within [BUSY_HOLD_MS] of coming back into use. Without that,
     * traffic around the limit would switch the pace every minute.
     */
    fun beat(nowMs: Long, totalBytes: Long) = synchronized(lock) {
        val last = samples.lastOrNull()
        if (last != null && (nowMs < last.atMs || totalBytes < last.bytes)) {
            samples.clear()
            notBeforeMs = null
        }
        samples.addLast(Sample(nowMs, totalBytes))
        // The first sample is the newest one that is at least a window old.
        while (samples.size > 1 && nowMs - samples[1].atMs >= WINDOW_MS) samples.removeFirst()
        val from = samples.first()
        val quiet = totalBytes - from.bytes < IDLE_BELOW_BYTES
        if (idle && !quiet) notBeforeMs = nowMs + BUSY_HOLD_MS
        idle = quiet && nowMs - from.atMs >= WINDOW_MS && nowMs >= (notBeforeMs ?: nowMs)
        busyAtBytes = if (idle) from.bytes + IDLE_BELOW_BYTES else NEVER
    }

    /** A new heartbeat starts watching from nothing, at the fast beat. */
    fun reset() = synchronized(lock) {
        samples.clear()
        notBeforeMs = null
        woken = false
        idle = false
        busyAtBytes = NEVER
    }

    /** Called for every datagram relayed. Ends the slow beat's pause at once
     *  when the window has filled up. */
    fun traffic(totalBytes: Long) {
        if (totalBytes < busyAtBytes) return
        synchronized(lock) {
            if (totalBytes < busyAtBytes) return
            busyAtBytes = NEVER
            woken = true
            lock.notifyAll()
        }
    }

    /** Wait for the next beat. Returns early after [traffic] ended the pause. */
    @Throws(InterruptedException::class)
    fun await(ms: Long = everyMs) = synchronized(lock) {
        // One wait, no loop: an early return is one beat too many, no more.
        if (!woken) lock.wait(ms)
        woken = false
    }

    companion object {
        const val WINDOW_MS = 60_000L
        const val IDLE_BELOW_BYTES = 64L * 1024
        const val IDLE_BEAT_MS = 10_000L
        const val BUSY_HOLD_MS = 300_000L
        private const val NEVER = Long.MAX_VALUE
    }
}
