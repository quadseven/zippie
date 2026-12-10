package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * An opted-out phone (zippie#522) reads "Off by choice", never starts, and is never
 * read as a broken phone. These tests pin the verdict, the start decision and the
 * managed key. The wiring of each call site is in OptOutWiringTest.
 */
class OptOutTest {

    private val now = 1_000_000_000L

    private fun liveReport(): RelayReport =
        RelayReport(RelayStats(cellularReady = true, listening = true), now)

    @Test
    fun `a switched-off phone reads Off by choice even with no report at all`() {
        // Off means nothing has started yet. An opt-out is a decision that stays made,
        // so the screen says that instead.
        val v = RelayVerdict.evaluate(null, now, optOut = OptOut.Phone)
        assertEquals(RelayVerdict.OffByChoice(OptOut.Phone), v)
        assertEquals("Off by choice", v.headline)
    }

    @Test
    fun `a stale report does not make an opted-out phone look dead`() {
        // A stopped relay leaves a report that goes stale. Under an opt-out that
        // must read as a choice, not as NotReporting, which is the alarmed state.
        val old = RelayReport(RelayStats(cellularReady = true, listening = true), now - 10 * 60_000)
        assertEquals(
            RelayVerdict.OffByChoice(OptOut.Muster),
            RelayVerdict.evaluate(old, now, optOut = OptOut.Muster),
        )
    }

    @Test
    fun `a live report is overridden while the opt-out holds`() {
        assertEquals(
            RelayVerdict.OffByChoice(OptOut.Phone),
            RelayVerdict.evaluate(liveReport(), now, optOut = OptOut.Phone),
        )
    }

    @Test
    fun `without an opt-out the verdict is what it always was`() {
        // The default must not change what a phone that is not opted out says.
        assertEquals(RelayVerdict.Off, RelayVerdict.evaluate(null, now))
        assertEquals(RelayVerdict.Off, RelayVerdict.evaluate(null, now, optOut = null))
    }

    @Test
    fun `the detail names the source, and muster's never offers the switch as the fix`() {
        val phone = RelayVerdict.OffByChoice(OptOut.Phone).detail()
        assertTrue(phone.contains("switched off in the app"))
        assertTrue(phone.contains("Switch Contribute to Zippie on"))

        val muster = RelayVerdict.OffByChoice(OptOut.Muster).detail()
        assertTrue(muster.contains("Muster has switched this phone off"))
        // The switch cannot turn a muster-off phone on, so the sentence must not say it can.
        assertFalse(muster.contains("Switch Contribute"))
    }

    @Test
    fun `the start decision stands down first, whatever else is set`() {
        val v = AutoStartDecision.decide(
            managedAutoStart = true, alreadyRunning = false, hasUsableConfig = true,
            budgetAllowed = true, optedOut = OptOut.Muster,
        )
        assertFalse(v.shouldStart)
        assertTrue((v as AutoStartDecision.Stand).reason.contains("opted out"))
    }

    @Test
    fun `an opt-out describes itself without echoing a muster value`() {
        assertTrue(RelayOptOut.describe(OptOut.Muster).contains("muster"))
        assertTrue(RelayOptOut.describe(OptOut.Phone).contains("app"))
    }

    @Test
    fun `relay is a managed key the MDM may set, and only off acts`() {
        assertTrue(ManagedConfig.KEYS.contains(ManagedConfig.KEY_RELAY))
        assertEquals("off", ManagedConfig.musterRelay(mapOf("relay" to " OFF ")))
        assertEquals("on", ManagedConfig.musterRelay(mapOf("relay" to "on")))
        assertNull(ManagedConfig.musterRelay(mapOf("relay" to "disabled")))
        assertNull(ManagedConfig.musterRelay(emptyMap()))
        assertTrue(ManagedConfig.managedKeys(mapOf("relay" to "off")).contains("relay"))
    }
}
