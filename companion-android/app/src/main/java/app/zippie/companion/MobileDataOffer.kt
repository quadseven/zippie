package app.zippie.companion

/**
 * Whether this phone offers its relay, decided by what the SYSTEM reports about
 * mobile data. quadseven/zippie#911.
 *
 * Aeroplane mode, no SIM, mobile data switched off and no service are one case:
 * the system says there is no mobile data, so the phone does not offer itself.
 * It sends no announce, no heartbeat, no report and no probe, withdraws its leg
 * once, and leaves no timer running.
 *
 * A SHORT GAP IS HELD FOR 60 SECONDS. A road tunnel or a dead spot lasts half a
 * minute and more, and a leg thrown out and taken in again is exactly the churn
 * a phone in a car must not produce. So a loss of mobile data first HOLDS the
 * leg: a gap shorter than the hold keeps it, and a gap as long as the hold
 * withdraws it once.
 *
 * ONE FRESH ANSWER EMPTIES ANY WAIT THAT GREW FROM EARLIER SILENT JOINS. A
 * rejoin that brought no answer from home does not buy a whole new hold: what
 * the earlier gaps spent is still spent. A datagram from home after the rejoin
 * empties it.
 *
 * THE SAME RULE ON BOTH PHONES. MobileDataOffer.swift in the iOS app has this
 * name, these phases, these effects and this arithmetic, so the two apps cannot
 * disagree about when a phone offers itself.
 *
 * NOT SYNCHRONIZED. Every call is made from one thread - the thread the
 * system's network callbacks run on - and [phase] is volatile so other threads
 * can read it. [now] is seconds on a clock that keeps running while the phone
 * sleeps.
 */
class MobileDataOffer(val hold: Double = HOLD_SECONDS) {

    enum class Phase {
        /** Nothing has been heard from the system yet. The relay runs as it did
         *  before this rule existed. */
        STARTING,

        /** The system reports mobile data. The phone offers itself. */
        OFFERING,

        /** The system reports no mobile data, and the hold has not run out. A
         *  leg is kept through it. */
        HOLDING,

        /** The hold ran out. The leg is withdrawn and nothing runs that could
         *  send, until the system reports mobile data again. */
        RESTING,
    }

    /** What the owner must do about a message or a timer. */
    enum class Effect {
        NONE,

        /** Withdraw the leg once and stop everything that could send. */
        REST,

        /** Offer the relay again. */
        OFFER,
    }

    @Volatile var phase: Phase = Phase.STARTING
        private set

    /** Seconds of the hold already spent by gaps that ended without an answer
     *  from home. */
    private var owed: Double = 0.0

    /** When the current gap began, on the caller's clock. */
    private var lostAt: Double? = null

    /** The relay's count of datagrams home sent back when this phone last
     *  started offering. Only a higher count is a fresh answer. */
    private var repliesAtJoin: Long = 0L

    val isResting: Boolean get() = phase == Phase.RESTING

    /** True while the router may hold this phone's leg: everything but rest. */
    val keepsLeg: Boolean get() = phase != Phase.RESTING

    /**
     * What the system reports about mobile data, read at [now].
     *
     * [homeReplies] is the relay's running count of datagrams home sent back
     * over cellular, read at the same moment.
     *
     * A message that finds the hold already over - the timer runs on a clock
     * the phone's sleep can hold back - rests first, whatever the message says.
     * A caller that means to act on the same message's news that mobile data
     * is back calls again and gets [Effect.OFFER].
     */
    fun mobileData(available: Boolean, now: Double, homeReplies: Long): Effect {
        val lost = lostAt
        if (phase == Phase.HOLDING && lost != null && expired(lost, now)) return rest()
        if (available) {
            return when (phase) {
                Phase.STARTING -> { join(0.0, homeReplies); Effect.NONE }
                Phase.HOLDING -> { join((now - (lost ?: now)).coerceAtLeast(0.0), homeReplies); Effect.NONE }
                Phase.RESTING -> { join(0.0, homeReplies); Effect.OFFER }
                Phase.OFFERING -> Effect.NONE
            }
        }
        return when (phase) {
            Phase.STARTING, Phase.OFFERING -> {
                phase = Phase.HOLDING
                lostAt = now
                repliesAtJoin = homeReplies
                Effect.NONE
            }
            Phase.HOLDING, Phase.RESTING -> Effect.NONE
        }
    }

    /**
     * The hold's one timer, at [now]. [Effect.REST] exactly once, when the hold
     * has run out; [Effect.NONE] in every other phase, and before it.
     */
    fun holdExpired(now: Double): Effect {
        val lost = lostAt ?: return Effect.NONE
        if (phase != Phase.HOLDING) return Effect.NONE
        return if (expired(lost, now)) rest() else Effect.NONE
    }

    /**
     * Seconds until the hold ends, or null when no timer is owed. Null is what
     * a resting phone answers: there is nothing left to wait for.
     */
    fun holdEnds(now: Double): Double? {
        val lost = lostAt ?: return null
        if (phase != Phase.HOLDING) return null
        return (lost + (hold - owed) - now).coerceAtLeast(0.0)
    }

    /** [count] is the relay's running count of datagrams home sent back. A
     *  count above what it was when this phone started offering is a fresh
     *  answer, and empties the wait. */
    fun homeReplies(count: Long) {
        if (phase == Phase.OFFERING && count > repliesAtJoin) owed = 0.0
    }

    private fun expired(lost: Double, now: Double): Boolean = now - lost >= hold - owed

    private fun join(gap: Double, homeReplies: Long) {
        owed += gap
        lostAt = null
        phase = Phase.OFFERING
        repliesAtJoin = homeReplies
    }

    private fun rest(): Effect {
        phase = Phase.RESTING
        owed = 0.0
        lostAt = null
        return Effect.REST
    }

    companion object {
        /** The shared rule's hold, in seconds. */
        const val HOLD_SECONDS = 60.0
    }
}
