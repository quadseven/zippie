package app.zippie.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * The relay says what state its leg is in and why, in the announce it already
 * sends every 15 seconds. The vocabulary is defined once in docs/leg-report/
 * and these tests read the same fixtures the router, the hub and the iOS kit
 * read, so a rename fails every layer together.
 */
class LegReportTest {

    private val fixtures: JSONObject = run {
        // Gradle runs unit tests with the module directory as the working
        // directory; the shared files sit at the repository root.
        val file = File("../../docs/leg-report/fixtures.json")
        JSONObject(file.readText())
    }

    private fun validFixtures(): List<Pair<String, JSONObject>> =
        fixtures.getJSONArray("valid").let { a ->
            (0 until a.length()).map { a.getJSONObject(it).let { c -> c.getString("name") to c.getJSONObject("report") } }
        }

    private val now = 1_000_000L

    /** Cellular up, listening, the router heard from a second ago, one packet forwarded. */
    private fun stats(
        listening: Boolean = true,
        cellularReady: Boolean = true,
        up: Long = 1,
        inboundAgoMs: Long? = 1_000,
        lastError: String? = null,
        budgetExhausted: String? = null,
    ) = RelayStats(
        listening = listening,
        cellularReady = cellularReady,
        upDatagrams = up,
        lastRouterInboundAtMs = inboundAgoMs?.let { now - it },
        lastError = lastError,
        budgetExhausted = budgetExhausted,
    )

    private fun report(s: RelayStats) = LegReport.from(s, now)

    @Test
    fun `every state and reason the app can send is in the shared vocabulary`() {
        val valid = validFixtures().map { it.second.toString() }.toSet()
        val sent = listOf(
            stats(),
            stats(up = 0, inboundAgoMs = null),
            stats(cellularReady = false),
            stats(cellularReady = false, lastError = "cellular lost; the relay is not carrying"),
            stats(up = 0),
            stats(listening = false),
            stats(budgetExhausted = "day cap spent"),
        ).map { report(it).toJson().toString() }
        for (json in sent) {
            // Compared as JSON text of the fixture shape: {"v":1,"state":...,"reason":...}
            assertTrue("not in docs/leg-report/fixtures.json: $json", json in valid.map { normalise(it) })
        }
    }

    private fun normalise(json: String) = JSONObject(json).toString()

    @Test
    fun `the report is the fixture's own shape`() {
        for ((name, fixture) in validFixtures()) {
            val built = LegReport(fixture.getString("state"), fixture.optString("reason").ifEmpty { null })
            assertEquals("fixture $name", fixture.toString(), built.toJson().toString())
        }
    }

    @Test
    fun `cellular not ready is reported with its reason`() {
        val r = report(stats(cellularReady = false))
        assertEquals("cellular_not_ready", r.state)
        assertEquals("cellular_unusable", r.reason)
        assertEquals("cellular_lost", report(stats(cellularReady = false, lastError = "cellular lost; the relay is not carrying")).reason)
    }

    @Test
    fun `the router sending with nothing forwarded is dropped upstream`() {
        val r = report(stats(up = 0, inboundAgoMs = 2_000))
        assertEquals("dropped_upstream", r.state)
        assertEquals("dropped_upstream", r.reason)
    }

    @Test
    fun `the listener not bound outranks cellular and budget outranks both`() {
        assertEquals("listener_not_ready", report(stats(listening = false, cellularReady = false)).state)
        assertEquals("paused", report(stats(listening = false, budgetExhausted = "cap")).state)
        assertEquals("budget_spent", report(stats(budgetExhausted = "cap")).reason)
    }

    @Test
    fun `carrying and ready_idle carry no reason`() {
        assertEquals(LegReport("carrying", null), report(stats()))
        assertEquals(LegReport("ready_idle", null), report(stats(up = 0, inboundAgoMs = null)))
        // The router went quiet: nothing is being asked of this phone.
        assertEquals("ready_idle", report(stats(inboundAgoMs = RelayVerdict.ROUTER_QUIET_AFTER_MS + 1)).state)
        assertFalse(report(stats()).toJson().has("reason"))
    }

    @Test
    fun `nothing private can be in the report`() {
        val private = stats(cellularReady = false, lastError = "cellular bind failed: 192.0.2.9 Home-Wifi")
        val json = report(private).toJson()
        assertEquals(setOf("v", "state", "reason"), json.keys().asSequence().toSet())
        assertFalse(json.toString().contains("Home-Wifi"))
        assertFalse(json.toString().contains("192.0.2"))
    }

    // ---- on the wire, through the announcer's own seam -------------------

    private class Recorder : ConsolePost {
        var sent: JSONObject? = null
        override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
            sent = JSONObject(body)
            return ConsoleReply(200, """{"lease_s":45}""")
        }
    }

    private val config = LegAnnouncer.Config("192.0.2.7:8787", "tok", "pixel-8-3f9a", "Pixel 8", 51999)

    @Test
    fun `the announce carries the leg report`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config, "192.0.2.151", LegReport("dropped_upstream", "dropped_upstream"))
        val sent = http.sent!!.getJSONObject("leg_report")
        assertEquals(1, sent.getInt("v"))
        assertEquals("dropped_upstream", sent.getString("state"))
        assertEquals("dropped_upstream", sent.getString("reason"))
    }

    @Test
    fun `an announce with no report is what it was before`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config, "192.0.2.151")
        assertFalse(http.sent!!.has("leg_report"))
    }

    @Test
    fun `an unreadable report never costs the announce`() {
        val http = Recorder()
        val outcome = LegAnnouncer(http).announce(config, "192.0.2.151", null)
        assertTrue(outcome is LegAnnouncer.Outcome.Announced)
        assertNull(http.sent!!.optJSONObject("leg_report"))
    }
}
