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

    /** Cellular up, listening, the router heard from a second ago, home answered as well. */
    private fun stats(
        listening: Boolean = true,
        cellularReady: Boolean = true,
        up: Long = 1,
        replyAgoMs: Long? = 1_000,
        inboundAgoMs: Long? = 1_000,
        unansweredAgoMs: Long? = null,
        lastError: String? = null,
        budgetExhausted: String? = null,
    ) = RelayStats(
        listening = listening,
        cellularReady = cellularReady,
        upDatagrams = up,
        lastRouterInboundAtMs = inboundAgoMs?.let { now - it },
        lastHomeReplyAtMs = replyAgoMs?.let { now - it },
        unansweredSinceMs = unansweredAgoMs?.let { now - it },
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
            stats(up = 0, replyAgoMs = null, unansweredAgoMs = 25_001),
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
        val r = report(stats(up = 0, replyAgoMs = null, inboundAgoMs = 2_000, unansweredAgoMs = 25_001))
        assertEquals("dropped_upstream", r.state)
        assertEquals("dropped_upstream", r.reason)
    }

    @Test
    fun `a relay that once carried and gets no answer now is dropped upstream`() {
        assertEquals("carrying", report(stats(up = 5_000, replyAgoMs = 25_000)).state)
        assertEquals("dropped_upstream", report(stats(up = 5_000, replyAgoMs = 25_001, unansweredAgoMs = 25_001)).state)
        assertEquals("dropped_upstream", report(stats(up = 5_000, replyAgoMs = null, unansweredAgoMs = 25_001)).state)
    }

    @Test
    fun `a packet that home had no time to answer is not dropped upstream`() {
        assertEquals("ready_idle", report(stats(up = 1, replyAgoMs = null, inboundAgoMs = 50, unansweredAgoMs = 50)).state)
        assertEquals("ready_idle", report(stats(replyAgoMs = 60_000, inboundAgoMs = 50, unansweredAgoMs = 25_000)).state)
    }

    @Test
    fun `the time without an answer starts again after a pause of the router`() {
        assertEquals(now, LegReport.unansweredSince(null, null, now))
        assertEquals(now - 9_000, LegReport.unansweredSince(now - 9_000, now - 1_000, now))
        assertEquals(now, LegReport.unansweredSince(now - 90_000, now - 25_001, now))
        // The clock went back since the last packet.
        assertEquals(now, LegReport.unansweredSince(now + 9_000, now + 10_000, now))
    }

    @Test
    fun `a clock that went back does not make a silent relay carry`() {
        assertEquals("ready_idle", report(stats(replyAgoMs = -3_600_000, inboundAgoMs = -3_600_000)).state)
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
        LegAnnouncer(http).announce(config, "192.0.2.151", legReport = LegReport("dropped_upstream", "dropped_upstream"))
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
        val outcome = LegAnnouncer(http).announce(config, "192.0.2.151", legReport = null)
        assertTrue(outcome is LegAnnouncer.Outcome.Announced)
        assertNull(http.sent!!.optJSONObject("leg_report"))
    }

    // ---- held: no bound cellular, so no announce (#603) -------------

    /** Every request, in order: its path and its body. */
    private class Wire : ConsolePost {
        private val requests = mutableListOf<Pair<String, JSONObject>>()
        override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
            val path = if (url.endsWith(LegAnnouncer.WITHDRAW_PATH)) "withdraw" else "announce"
            synchronized(requests) { requests.add(path to JSONObject(body)) }
            return ConsoleReply(200, """{"lease_s":45}""")
        }
        fun all(): List<Pair<String, JSONObject>> = synchronized(requests) { requests.toList() }
    }

    private fun waitUntil(what: String, condition: () -> Boolean) {
        for (i in 0 until 250) {
            if (condition()) return
            Thread.sleep(20)
        }
        throw AssertionError("timed out waiting for: $what")
    }

    private val phone = LegAnnouncer.Config("192.0.2.7:8787", "tok", "phone", "Phone", 51999)

    @Test
    fun `a held phone says why on every pass and never announces`() {
        val cases = fixtures.getJSONArray("withdraw")
        var checked = 0
        for (i in 0 until cases.length()) {
            val case = cases.getJSONObject(i)
            if (case.isNull("published")) continue
            val published = case.getJSONObject("published")
            val wire = Wire()
            val announcer = LegAnnouncer(wire, renewIntervalMs = 20)
            announcer.start(
                phone,
                address = { "192.0.2.151" },
                gate = LegAnnouncer.Gate { "cellular not bound" },
                legReport = { LegReport(published.getString("state"), published.getString("reason")) },
            ) {}
            waitUntil("three held passes") { wire.all().size >= 3 }
            announcer.stop()
            for ((path, body) in wire.all()) {
                assertEquals("a held phone must not become a leg", "withdraw", path)
                assertEquals(
                    "fixture ${case.getString("name")}",
                    normalise(case.getJSONObject("body").toString()),
                    normalise(body.toString()),
                )
            }
            checked++
        }
        assertEquals("the shared withdraw fixtures were not read", 2, checked)
    }

    /** Stopping, and opting out, end the relay: no report may follow either. */
    @Test
    fun `a held phone that is stopped sends nothing more`() {
        val wire = Wire()
        val announcer = LegAnnouncer(wire, renewIntervalMs = 20)
        announcer.start(
            phone,
            address = { "192.0.2.151" },
            gate = LegAnnouncer.Gate { "cellular not bound" },
            legReport = { LegReport("cellular_not_ready", "cellular_unusable") },
        ) {}
        waitUntil("a held pass") { wire.all().isNotEmpty() }
        announcer.stop(reason = LegAnnouncer.WITHDRAW_OFF_BY_CHOICE)
        Thread.sleep(100)
        val sent = wire.all().size
        Thread.sleep(200)
        assertEquals("a stopped relay went on reporting", sent, wire.all().size)
    }

    @Test
    fun `the report moves from the announce to the withdraw and back with the gate`() {
        val bound = java.util.concurrent.atomic.AtomicBoolean(true)
        val wire = Wire()
        val announcer = LegAnnouncer(wire, renewIntervalMs = 60_000)
        announcer.start(
            phone,
            address = { "192.0.2.151" },
            gate = LegAnnouncer.Gate { if (bound.get()) null else "cellular lost" },
            legReport = {
                if (bound.get()) LegReport("ready_idle") else LegReport("cellular_not_ready", "cellular_lost")
            },
        ) {}
        waitUntil("the first announce") { wire.all().size == 1 }
        bound.set(false)
        announcer.wake()
        waitUntil("the withdraw") { wire.all().size == 2 }
        bound.set(true)
        announcer.wake()
        waitUntil("the second announce") { wire.all().size == 3 }
        val seen = wire.all().map { (path, body) -> path to body.getJSONObject("leg_report").getString("state") }
        announcer.stop()
        assertEquals(
            listOf("announce" to "ready_idle", "withdraw" to "cellular_not_ready", "announce" to "ready_idle"),
            seen,
        )
    }

    /** The leg's goodbye keeps its short reason (#777); the passes after it only explain. */
    @Test
    fun `the first withdraw of a held leg carries both words and the next one only the report`() {
        val bound = java.util.concurrent.atomic.AtomicBoolean(true)
        val wire = Wire()
        val announcer = LegAnnouncer(wire, renewIntervalMs = 60_000)
        announcer.start(
            phone,
            address = { "192.0.2.151" },
            gate = object : LegAnnouncer.Gate {
                override fun closedBecause(): String? = if (bound.get()) null else "cellular lost"
                override fun goodbyeReason(closed: String): String = "network_lost"
            },
            legReport = { LegReport("cellular_not_ready", "cellular_lost") },
        ) {}
        waitUntil("the announce") { wire.all().size == 1 }
        bound.set(false)
        announcer.wake()
        waitUntil("the goodbye") { wire.all().size == 2 }
        announcer.wake()
        waitUntil("the next held pass") { wire.all().size == 3 }
        val withdraws = wire.all().drop(1).map { it.second }
        announcer.stop()
        assertEquals("network_lost", withdraws[0].getString("reason"))
        assertFalse(withdraws[1].has("reason"))
        for (body in withdraws) {
            assertEquals("cellular_lost", body.getJSONObject("leg_report").getString("reason"))
        }
    }

    /** The gate was read as closed and cellular bound a moment later. */
    @Test
    fun `a held phone never explains itself with a healthy state`() {
        val wire = Wire()
        val passes = java.util.concurrent.atomic.AtomicInteger()
        val announcer = LegAnnouncer(wire, renewIntervalMs = 20)
        announcer.start(
            phone,
            address = { "192.0.2.151" },
            gate = LegAnnouncer.Gate { "cellular lost" },
            legReport = { LegReport(if (passes.incrementAndGet() % 2 == 0) "ready_idle" else "carrying") },
        ) {}
        waitUntil("four held passes") { passes.get() >= 4 }
        announcer.stop()
        assertEquals(emptyList<String>(), wire.all().map { it.first })
    }

    @Test
    fun `a held worker that was replaced does not take the new leg away`() {
        val wire = Wire()
        val asked = java.util.concurrent.atomic.AtomicBoolean()
        val go = java.util.concurrent.atomic.AtomicBoolean()
        val oldPassDone = java.util.concurrent.atomic.AtomicBoolean()
        val announcer = LegAnnouncer(wire, renewIntervalMs = 60_000)
        announcer.start(
            phone,
            address = { "192.0.2.151" },
            gate = LegAnnouncer.Gate { "cellular lost" },
            legReport = {
                asked.set(true)
                // Not a wait that the interrupt of the new start would end.
                while (!go.get()) Thread.yield()
                LegReport("cellular_not_ready", "cellular_lost")
            },
        ) { oldPassDone.set(true) }
        waitUntil("the held pass") { asked.get() }
        announcer.start(phone, address = { "192.0.2.151" }) {}
        waitUntil("the announce of the new worker") { wire.all().isNotEmpty() }
        go.set(true)
        waitUntil("the end of the old pass") { oldPassDone.get() }
        val seen = wire.all().map { it.first }
        announcer.stop()
        assertEquals(listOf("announce"), seen)
    }

    /** RelayService needs a real Android runtime (#48), so its source is read. */
    @Test
    fun `the gate names the cap before cellular as the report does`() {
        val src = File("src/main/java/app/zippie/companion/RelayService.kt").readText()
        val gate = src.substringAfter("override fun closedBecause(): String? =").substringBefore("override fun")
        // The order itself is AnnounceHold's and is tested in RoamingTest.
        assertTrue(gate, "AnnounceHold.closedBecause(ledger.verdict().reason, cellularReady, roamingNow())" in gate)
    }

    @Test
    fun `the service takes the cap from the ledger as its gate does`() {
        val src = File("src/main/java/app/zippie/companion/RelayService.kt").readText()
        val start = src.substringAfter("legReport = {").substringBefore("{ outcome ->")
        assertTrue(start, "budgetExhausted = ledger.verdict().reason" in start)
        assertTrue(start, "LegReport.from(stats, " in start)
    }

    @Test
    fun `the service notes the answer of home before it can drop it`() {
        val src = File("src/main/java/app/zippie/companion/RelayService.kt").readText()
        val pump = src.substringAfter("cell.receive(rxPacket)")
        assertTrue(pump.indexOf("lastHomeReplyAtMs = ") in 0 until pump.indexOf("downDroppedNoPeer"))
    }
}
