package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The widget's "Contribute to Zippie" switch (#522): what it says and what a
 * tap does, decided without Android so it is proven here. Expected values are
 * literal, so the test does not trust the code it checks.
 */
class WidgetContributeTest {

    @Test
    fun `a contributing phone offers to switch off`() {
        assertEquals(
            WidgetContribute("Contribute: on. Tap to switch off", WidgetContribute.Tap.SWITCH_OFF),
            WidgetContribute.of(optOut = null, notificationsAllowed = true),
        )
    }

    @Test
    fun `switching off never waits on the notification permission`() {
        assertEquals(
            WidgetContribute("Contribute: on. Tap to switch off", WidgetContribute.Tap.SWITCH_OFF),
            WidgetContribute.of(optOut = null, notificationsAllowed = false),
        )
    }

    @Test
    fun `a phone switched off by its owner offers to switch on`() {
        assertEquals(
            WidgetContribute("Contribute: off. Tap to switch on", WidgetContribute.Tap.SWITCH_ON),
            WidgetContribute.of(optOut = OptOut.Phone, notificationsAllowed = true),
        )
    }

    @Test
    fun `switching on without the notification permission opens the app to ask for it`() {
        assertEquals(
            WidgetContribute("Contribute: off. Tap to open the app", WidgetContribute.Tap.OPEN_APP),
            WidgetContribute.of(optOut = OptOut.Phone, notificationsAllowed = false),
        )
    }

    @Test
    fun `muster's off holds the switch and the tap does nothing`() {
        assertEquals(
            WidgetContribute("Contribute: off, set by muster", WidgetContribute.Tap.NONE),
            WidgetContribute.of(optOut = OptOut.Muster, notificationsAllowed = true),
        )
        assertEquals(
            WidgetContribute("Contribute: off, set by muster", WidgetContribute.Tap.NONE),
            WidgetContribute.of(optOut = OptOut.Muster, notificationsAllowed = false),
        )
    }
}
