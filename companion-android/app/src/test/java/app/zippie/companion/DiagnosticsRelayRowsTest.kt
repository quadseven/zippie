package app.zippie.companion

import java.io.File
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/**
 * The three diagnostics rows zippie#713 left blank.
 *
 * Last announce and the session total are taken from the relay's report at
 * draw time, the same way the Bond row has been since zippie#709. They are
 * not parsed out of the announcement sentence. A report that is missing or
 * older than [RelayReport.STALENESS_MS] is not current, so it contributes
 * neither value. Last check-in has no source this app can read, so the row
 * is absent.
 */
class DiagnosticsRelayRowsTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private val now = 1_700_000_000_000L

    /** The router's own refusal text, the same words the display test already uses. */
    private val reason = "bad or missing bearer token"

    private fun state(
        outcome: AnnounceOutcome?,
        up: Long,
        down: Long,
        updatedAtMs: Long = now,
        relay: Boolean = true,
    ): BondUiState = BondUiState(
        relay = if (!relay) null else RelayReport(
            RelayStats(upBytes = up, downBytes = down, announceOutcome = outcome),
            updatedAtMs = updatedAtMs,
        ),
        nowMs = now,
    )

    /** An older reading the screen must not keep once the report is known. */
    private val staleMeasured = Diagnostics(
        lastAnnounce = DiagnosticState.Ok(detail = "old"),
        bytesCarried = 999L,
    )

    private fun drawn(state: BondUiState): Diagnostics =
        state.diagnostics(staleMeasured, optOut = null)

    @Test
    fun `an accepted announce shows accepted, from the outcome`() {
        // Box: the row shows accepted. The ok word is the row's own default,
        // not a sentence read back out of RelayStats.announce (left null here).
        val row = drawn(state(AnnounceOutcome.Accepted, up = 300, down = 100))
            .rows(now).first { it.label == "Last announce" }
        assertEquals("accepted", row.value)
        assertEquals(Tone.GOOD, row.tone)
    }

    @Test
    fun `a refused announce shows the router's own words`() {
        // Box: refused, with the router's words. The value is the existing
        // Refused summary, which is the prefix "refused: " plus that text.
        val outcome = LegAnnouncer.Outcome.Refused(reason).stored()
        val d = drawn(state(outcome, up = 300, down = 100))
        val row = d.rows(now).first { it.label == "Last announce" }
        assertEquals("refused: $reason", row.value)
        assertEquals(Tone.BAD, row.tone)
        assertEquals(
            "The router refused this phone - refused: $reason",
            d.headline,
        )
    }

    @Test
    fun `carried this session is both directions`() {
        // Box: bytes of the running relay, both directions. 300 + 100 = 400.
        // humanBytes prints a count under 1024 as "N B".
        val row = drawn(state(AnnounceOutcome.Accepted, up = 300, down = 100))
            .rows(now).first { it.label == "Carried this session" }
        assertEquals("400 B", row.value)
    }

    @Test
    fun `a live relay that has carried nothing drops an old total`() {
        val row = drawn(state(AnnounceOutcome.Accepted, up = 0, down = 0))
            .rows(now).firstOrNull { it.label == "Carried this session" }
        assertNull(row)
    }

    @Test
    fun `a stale report shows none of its old values`() {
        // Box: a relay that has stopped reporting is not current.
        // One millisecond past the staleness window.
        val d = drawn(
            state(
                AnnounceOutcome.Accepted,
                up = 300,
                down = 100,
                updatedAtMs = now - RelayReport.STALENESS_MS - 1,
            ),
        )
        val announce = d.rows(now).first { it.label == "Last announce" }
        assertEquals("not checked", announce.value)
        assertNull(d.rows(now).firstOrNull { it.label == "Carried this session" })
    }

    @Test
    fun `a missing report shows none of its old values`() {
        val d = drawn(state(AnnounceOutcome.Accepted, up = 300, down = 100, relay = false))
        val announce = d.rows(now).first { it.label == "Last announce" }
        assertEquals("not checked", announce.value)
        assertNull(d.rows(now).firstOrNull { it.label == "Carried this session" })
    }

    @Test
    fun `an unreachable announce is not shown as accepted`() {
        val d = drawn(
            state(LegAnnouncer.Outcome.Unreachable("timed out").stored(), up = 1, down = 1),
        )
        assertEquals("not checked", d.rows(now).first { it.label == "Last announce" }.value)
    }

    @Test
    fun `the check-in row is gone`() {
        // Box: no source this app can read. The device manager's agent is
        // the thing that checks in. A row that can only say "never" is gone.
        assertNull(Diagnostics().rows(now).firstOrNull { it.label == "Last check-in" })
    }

    @Test
    fun `the outcome survives the report file and an older file still reads`() {
        val path = File(tmp.newFolder(), "relay_report.json")
        val report = RelayReport(
            RelayStats(
                upBytes = 300,
                downBytes = 100,
                announceOutcome = AnnounceOutcome.Refused(reason),
            ),
            updatedAtMs = now,
        )
        RelayReportFile(path).publish(report)
        assertEquals(
            AnnounceOutcome.Refused(reason),
            RelayReportFile(path).read()?.stats?.announceOutcome,
        )

        val legacy = JSONObject(path.readText())
        legacy.remove("announceOutcome")
        path.writeText(legacy.toString())
        val read = RelayReportFile(path).read()
        assertNull(read?.stats?.announceOutcome)
        assertEquals(300L, read?.stats?.upBytes)
    }

    @Test
    fun `the service stores the outcome on the report it publishes`() {
        val text = source("app/src/main/java/app/zippie/companion/RelayService.kt")
        assertTrue(text.contains("announceOutcome = outcome.stored()"))
        assertTrue(text.contains("announceOutcome = announceOutcome"))
        assertTrue(text.contains("announceOutcome = null"))
    }

    private fun source(relative: String): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, relative)
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        throw AssertionError("cannot find $relative - if it moved, move this check with it")
    }
}
