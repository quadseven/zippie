package app.zippie.companion

/**
 * The widget's "Contribute to Zippie" switch (#522): its one line and what a
 * tap on it does, decided here so the Glance layout only draws it.
 *
 * Switching off always acts at once: it needs no permission, and it is the
 * direction a person reaches for in a hurry. Switching on opens the app instead
 * when the notification permission is missing, because the app is where that
 * permission is asked for, and a relay started without it runs with no visible
 * notification. Muster's `relay=off` holds the switch, so its tap does nothing,
 * the same as the app's disabled switch.
 */
data class WidgetContribute(val label: String, val tap: Tap) {

    enum class Tap { SWITCH_OFF, SWITCH_ON, OPEN_APP, NONE }

    companion object {
        fun of(optOut: OptOut?, notificationsAllowed: Boolean): WidgetContribute = when (optOut) {
            null -> WidgetContribute("Contribute: on. Tap to switch off", Tap.SWITCH_OFF)
            OptOut.Phone ->
                if (notificationsAllowed) {
                    WidgetContribute("Contribute: off. Tap to switch on", Tap.SWITCH_ON)
                } else {
                    WidgetContribute("Contribute: off. Tap to open the app", Tap.OPEN_APP)
                }
            OptOut.Muster -> WidgetContribute("Contribute: off, set by muster", Tap.NONE)
        }
    }
}
