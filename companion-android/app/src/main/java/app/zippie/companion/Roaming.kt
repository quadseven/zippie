package app.zippie.companion

import android.content.Context

/**
 * Whether this phone is on another carrier's network, and whether its owner
 * allows relaying there.
 *
 * WHAT "ROAMING" MEANS HERE is what Android says of the cellular network
 * (NET_CAPABILITY_NOT_ROAMING), and nothing is guessed from a carrier's name.
 * [roaming] is null until Android has spoken about the current network. That
 * takes a moment after it comes up, and in that moment nothing is sent.
 */
data class Roaming(val roaming: Boolean?, val allowed: Boolean) {

    /** Known to roam, and nobody allowed it. */
    val held: Boolean get() = roaming == true && !allowed

    /** Whether the relay may send over cellular. */
    val mayCarry: Boolean get() = allowed || roaming == false

    companion object {
        /** On the screen, in the notification and in the announcement line. */
        const val HELD = "This phone is roaming, so the bond does not use its mobile data. " +
            "It starts again by itself when the roaming ends. " +
            "To use it all the same, switch on Relay while roaming."
    }
}

/**
 * The owner's "Relay while roaming" switch. Off until somebody turns it on.
 *
 * HERE AND NOT IN RelayConfiguration. This is the app's own switch and no
 * managed setting, and a change of that file marks the build as one that a
 * person must install by hand (SETTINGS_FILES in ci/publish-release.py).
 * Device-protected storage, because the relay starts before the first unlock.
 */
object RoamingChoice {
    private const val KEY = "roamingAllowed"

    fun allowed(context: Context): Boolean =
        RelayConfiguration.stablePrefs(context).getBoolean(KEY, false)

    fun set(context: Context, on: Boolean) {
        RelayConfiguration.stablePrefs(context).edit().putBoolean(KEY, on).apply()
    }
}

/**
 * Follows the current cellular network. Written on the network callback's
 * thread only, read from any.
 */
class RoamingWatch<N : Any> {
    @Volatile var network: N? = null
        private set
    @Volatile var roaming: Boolean? = null
        private set

    fun available(network: N) {
        this.network = network
        roaming = null
    }

    /** True when this is news. A word about a network that was left is not. */
    fun capabilities(network: N, roams: Boolean): Boolean {
        if (network != this.network || roams == roaming) return false
        roaming = roams
        return true
    }

    fun lost(network: N) {
        if (network != this.network) return
        this.network = null
        roaming = null
    }
}

/** Why this phone is no leg right now, in the order [LegReport] uses. */
object AnnounceHold {
    const val CELLULAR_UNBOUND = "waiting for the cellular network to bind."
    const val ROAMING_UNKNOWN = "waiting to hear whether this phone is roaming."

    /** Null when the phone may announce. [capReason] is set when its data cap is spent. */
    fun closedBecause(capReason: String?, cellularReady: Boolean, roaming: Roaming): String? = when {
        capReason != null -> capReason
        roaming.held -> Roaming.HELD
        !cellularReady -> CELLULAR_UNBOUND
        !roaming.mayCarry -> ROAMING_UNKNOWN
        else -> null
    }

    /**
     * The same answer for a phone that keeps its leg through a short gap
     * (zippie#911): the missing network alone does not end the leg. The system
     * says nothing about roaming while there is no network, so the unknown is
     * part of the gap. A spent cap and a phone known to roam still end it.
     */
    fun throughGap(closed: String?, keepsLeg: Boolean): String? =
        closed.takeUnless { keepsLeg && it == CELLULAR_UNBOUND }

    /** The word for the router's log. Null sends a plain goodbye. */
    fun goodbyeReason(closed: String): String? = when (closed) {
        Roaming.HELD -> LegAnnouncer.WITHDRAW_ROAMING
        CELLULAR_UNBOUND -> LegAnnouncer.WITHDRAW_NETWORK_LOST
        ROAMING_UNKNOWN -> null
        else -> LegAnnouncer.WITHDRAW_DATA_CAP
    }
}
