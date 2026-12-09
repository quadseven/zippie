package app.zippie.companion

/**
 * Whether this phone is out of relaying by choice, and who made that choice.
 *
 * WHY THIS IS NOT "PAUSED". A paused relay (the daily data cap, a router that
 * is not in reach) is waiting for something that will change, and the phone
 * may start again on its own. An opt-out is a decision a person or the operator
 * made, and it stays made until someone reverses it. The app must not start a
 * relay behind that decision, schedule wake work for it, or call the phone
 * broken when it stays quiet.
 *
 * TWO SOURCES, ONE PRECEDENCE. The operator's muster setting (`relay=off` in
 * the device's managed configuration) beats the owner's switch in the app. The
 * app says which one holds, so a person looking at a switch that will not turn
 * on can see why.
 */
sealed class OptOut {

    /** Muster set `relay=off` on this device. The phone cannot switch it back on. */
    object Muster : OptOut()

    /** The owner switched "Contribute to Zippie" off in the app. */
    object Phone : OptOut()
}

object RelayOptOut {

    /** The one managed value that opts a phone out. Everything else is not an opt-out. */
    const val MUSTER_OFF = "off"

    /** The managed values muster is allowed to send for `relay`. Anything else is
     *  refused and treated as absent, so a typo never silently changes a phone. */
    private val MUSTER_VALUES = setOf(MUSTER_OFF, "on")

    /**
     * The muster value for `relay`, trimmed and lowercased, or null when it is
     * absent, blank or not one of the allowed values.
     */
    fun musterValue(raw: Any?): String? =
        (raw as? String)?.trim()?.lowercase()?.takeIf { it in MUSTER_VALUES }

    /**
     * Decide whether the phone is opted out, and by whom.
     *
     * [musterRelay] is the parsed muster value (see [musterValue]), null when
     * muster has not set one. [phoneSwitchOn] is the app switch, which defaults
     * to on so a phone that has never seen the switch relays exactly as before.
     *
     * `relay=on` from muster does NOT turn a switched-off phone back on. Muster
     * can take a phone out of relaying, and the owner's own "off" stands on its
     * own; turning relaying on is still the owner's act.
     */
    fun decide(musterRelay: String?, phoneSwitchOn: Boolean): OptOut? {
        if (musterRelay == MUSTER_OFF) return OptOut.Muster
        if (!phoneSwitchOn) return OptOut.Phone
        return null
    }

    /** One line for the log: who made the choice. Never a value from muster, only the fact. */
    fun describe(optOut: OptOut): String = when (optOut) {
        OptOut.Muster -> "muster has this phone switched off (relay=off)"
        OptOut.Phone -> "switched off in the app"
    }
}
