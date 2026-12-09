package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class RelayOptOutTest {

    @Test
    fun `a phone with nothing set relays as it always has`() {
        // The default must not change behaviour: no muster value and the switch
        // left on is not an opt-out.
        assertNull(RelayOptOut.decide(musterRelay = null, phoneSwitchOn = true))
    }

    @Test
    fun `the owner's switch off opts the phone out`() {
        assertEquals(OptOut.Phone, RelayOptOut.decide(musterRelay = null, phoneSwitchOn = false))
    }

    @Test
    fun `muster off opts the phone out even with the switch on`() {
        assertEquals(OptOut.Muster, RelayOptOut.decide(musterRelay = "off", phoneSwitchOn = true))
    }

    @Test
    fun `muster beats the switch, so the app names muster when both are off`() {
        // "A muster setting beats the phone switch": when both say off, the app
        // must say the operator set it, because a switch that will not turn on
        // would otherwise look broken.
        assertEquals(OptOut.Muster, RelayOptOut.decide(musterRelay = "off", phoneSwitchOn = false))
    }

    @Test
    fun `muster on does not turn a switched-off phone back on`() {
        // Muster's power in this direction is to take a phone out, not to put
        // one in. Turning relaying on stays the owner's act.
        assertEquals(OptOut.Phone, RelayOptOut.decide(musterRelay = "on", phoneSwitchOn = false))
    }

    @Test
    fun `muster on with the switch on is not an opt-out`() {
        assertNull(RelayOptOut.decide(musterRelay = "on", phoneSwitchOn = true))
    }

    @Test
    fun `muster values are trimmed and case-insensitive`() {
        assertEquals("off", RelayOptOut.musterValue("  OFF "))
        assertEquals("on", RelayOptOut.musterValue("On"))
    }

    @Test
    fun `an unknown or non-text muster value is absent, never an opt-out`() {
        // A typo ("of", "0", "disabled") must not silently take a phone out.
        assertNull(RelayOptOut.musterValue("of"))
        assertNull(RelayOptOut.musterValue("disabled"))
        assertNull(RelayOptOut.musterValue(""))
        assertNull(RelayOptOut.musterValue(null))
        assertNull(RelayOptOut.musterValue(true))
        assertNull(RelayOptOut.decide(RelayOptOut.musterValue("of"), phoneSwitchOn = true))
    }
}
