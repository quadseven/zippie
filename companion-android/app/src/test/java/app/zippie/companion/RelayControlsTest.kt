package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RelayControlsTest {
    private val now = 1_000_000_000L

    @Test
    fun `a deliberate opt out has no relay button and no stale battery message`() {
        for (reason in listOf(OptOut.Phone, OptOut.Muster)) {
            val off = RelayVerdict.evaluate(RelayReport(RelayStats(), now), now, optOut = reason)
            assertFalse(off.showStop)
            assertFalse(off.showStart)
            assertFalse(off.showBatterySettings)
        }
        assertTrue(RelayVerdict.Off.showStart)
        assertTrue(RelayVerdict.Carrying.showStop)
    }

    @Test
    fun `the battery fault owns its only warning and links to settings`() {
        val stats = RelayStats(
            cellularReady = true,
            listening = true,
            ignoringBatteryOptimizations = false,
        )
        val restricted = RelayReport(stats, now)
        val verdict = RelayVerdict.evaluate(restricted, now)
        assertTrue(verdict.showBatterySettings)
        assertEquals(BatteryExemption.AT_RISK_REASON, verdict.detail())
        assertFalse(RelayVerdict.NotReporting.showBatterySettings)
    }
}
