package app.zippie.companion

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The Bond row of the Diagnostics screen says what the Relay screen says.
 *
 * THE DEFECT (zippie#708). Nothing filled `carrying`, so the row read "not carrying" on every
 * phone, including one whose Relay screen said Carrying.
 */
class DiagnosticsCarryingTest {

    private val now = 1_000_000L

    /** Heard from the router a second ago and has forwarded for it. */
    private val carrying = BondUiState(
        relay = RelayReport(
            RelayStats(
                listening = true,
                cellularReady = true,
                upDatagrams = 12,
                lastRouterInboundAtMs = now - 1_000L,
            ),
            updatedAtMs = now,
        ),
        nowMs = now,
    )

    private fun bondRow(state: BondUiState, optOut: OptOut? = null): DiagnosticRow =
        state.diagnostics(Diagnostics(legName = "phone-8-3f9a"), optOut).rows(now).single { it.label == "Bond" }

    @Test
    fun `a phone whose relay carries is shown as carrying`() {
        assertEquals("Carrying", carrying.relayVerdict(optOut = null).headline)
        assertEquals(
            DiagnosticRow("Bond", "carrying", Tone.GOOD, "known to the router as phone-8-3f9a"),
            bondRow(carrying),
        )
        assertEquals("Carrying", carrying.diagnostics(Diagnostics(), optOut = null).headline)
    }

    @Test
    fun `a phone that is not carrying is not shown as carrying`() {
        val report = carrying.relay!!
        val cases = mapOf(
            "no relay is running" to carrying.copy(relay = null),
            "the relay stopped reporting" to carrying.copy(nowMs = now + 60_000L),
            "cellular is not bound" to carrying.copy(
                relay = report.copy(stats = report.stats.copy(cellularReady = false)),
            ),
            "nothing has been forwarded" to carrying.copy(
                relay = report.copy(stats = report.stats.copy(upDatagrams = 0)),
            ),
        )
        for ((why, state) in cases) assertEquals(why, "not carrying", bondRow(state).value)
        assertEquals("opted out", "not carrying", bondRow(carrying, OptOut.Phone).value)
    }

    /** The router's word counts on both screens (#281). */
    @Test
    fun `a router that sees nothing from this phone turns the row off`() {
        val leg = Leg(
            id = "phone-8-3f9a", name = "Phone", state = LegState.DOWN, stateWord = "down",
            upBytes = 0, downBytes = 0, rttMs = null, isYou = true, note = null,
            usageNote = null, isCarrying = false, neverAnswered = true,
        )
        assertEquals("not carrying", bondRow(carrying.copy(legs = listOf(leg))).value)
    }

    @Test
    fun `filling the row leaves the other measurements as they were`() {
        val measured = Diagnostics(
            legName = "phone-8-3f9a", ssid = "Guest", mdm = DiagnosticState.Ok(), measuredAtEpochMs = now,
        )
        assertEquals(measured.copy(carrying = true), carrying.diagnostics(measured, optOut = null))
    }

    /** Read from the source: a composable cannot be drawn in this test. */
    @Test
    fun `both screens ask the same state for the verdict`() {
        fun code(name: String) = File("src/main/java/app/zippie/companion/$name").readText()
            .lineSequence().joinToString("\n") { it.substringBefore("//") }
        assertTrue(code("RelayScreen.kt").contains("state.relayVerdict(optOut = AndroidManagedConfig.optOut("))
        val drawn = code("MainActivity.kt").substringAfter("DiagnosticsScreen(").substringBefore("onBack =")
        assertTrue(
            "Diagnostics must be drawn from the state's verdict",
            drawn.contains("diagnostics = state.diagnostics("),
        )
        assertTrue(drawn.contains("optOut = AndroidManagedConfig.optOut("))
    }
}
