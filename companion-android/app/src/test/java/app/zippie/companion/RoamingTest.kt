package app.zippie.companion

import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A phone that roams is not on its own carrier, so its mobile data is not used
 * unless its owner allows it.
 */
class RoamingTest {

    private val home = Roaming(roaming = false, allowed = false)
    private val away = Roaming(roaming = true, allowed = false)
    private val unknown = Roaming(roaming = null, allowed = false)

    @Test
    fun `only a phone known to be at home carries, unless the owner allows it`() {
        assertTrue(home.mayCarry)
        assertFalse(away.mayCarry)
        assertFalse("not known yet is not a yes", unknown.mayCarry)
        for (roaming in listOf(true, false, null)) assertTrue(Roaming(roaming, allowed = true).mayCarry)
    }

    @Test
    fun `not knowing yet is not called roaming`() {
        assertTrue(away.held)
        assertFalse(unknown.held)
        assertFalse(Roaming(roaming = true, allowed = true).held)
    }

    @Test
    fun `the state follows the current network and no other`() {
        val watch = RoamingWatch<String>()
        assertNull(watch.roaming)
        watch.available("a")
        assertTrue(watch.capabilities("a", roams = false))
        assertEquals(false, watch.roaming)
        assertFalse("the same answer is no change", watch.capabilities("a", roams = false))
        assertTrue(watch.capabilities("a", roams = true))
        assertEquals(true, watch.roaming)

        watch.available("b")
        assertNull("a new network has not said yet", watch.roaming)
        assertFalse(watch.capabilities("a", roams = false))
        watch.lost("a")
        assertTrue(watch.capabilities("b", roams = false))
        assertEquals("b", watch.network)

        watch.lost("b")
        assertNull(watch.roaming)
        assertNull(watch.network)
    }

    @Test
    fun `the gate is closed while the phone roams and says so`() {
        assertNull(AnnounceHold.closedBecause(null, cellularReady = true, home))
        assertEquals(Roaming.HELD, AnnounceHold.closedBecause(null, cellularReady = true, away))
        assertEquals(AnnounceHold.ROAMING_UNKNOWN, AnnounceHold.closedBecause(null, cellularReady = true, unknown))
        assertNull(AnnounceHold.closedBecause(null, cellularReady = true, Roaming(true, allowed = true)))
        assertEquals(AnnounceHold.CELLULAR_UNBOUND, AnnounceHold.closedBecause(null, cellularReady = false, home))
        assertEquals("cap", AnnounceHold.closedBecause("cap", cellularReady = false, away))
    }

    @Test
    fun `a kept leg outlives a missing network and nothing else`() {
        fun gate(cap: String?, ready: Boolean, roaming: Roaming, keeps: Boolean) =
            AnnounceHold.throughGap(AnnounceHold.closedBecause(cap, ready, roaming), keeps)
        assertNull(gate(null, ready = false, unknown, keeps = true))
        assertEquals(AnnounceHold.CELLULAR_UNBOUND, gate(null, ready = false, unknown, keeps = false))
        assertEquals("cap", gate("cap", ready = false, unknown, keeps = true))
        assertEquals(Roaming.HELD, gate(null, ready = false, away, keeps = true))
        assertEquals(AnnounceHold.ROAMING_UNKNOWN, gate(null, ready = true, unknown, keeps = true))
    }

    @Test
    fun `the goodbye names what closed the gate`() {
        assertEquals("roaming", AnnounceHold.goodbyeReason(Roaming.HELD))
        assertEquals("network_lost", AnnounceHold.goodbyeReason(AnnounceHold.CELLULAR_UNBOUND))
        assertNull(AnnounceHold.goodbyeReason(AnnounceHold.ROAMING_UNKNOWN))
        assertEquals("data_cap", AnnounceHold.goodbyeReason("Daily cap of 2 GB reached."))
    }

    @Test
    fun `the report and the screen say roaming in plain words`() {
        val stats = RelayStats(listening = true, cellularReady = true, roamingHeld = true, upDatagrams = 9)
        assertEquals(LegReport("paused", "roaming"), LegReport.from(stats, 1_000L))
        assertEquals(
            RelayVerdict.Paused(Roaming.HELD),
            RelayVerdict.evaluate(RelayReport(stats, 1_000L), nowMs = 1_000L),
        )
        assertTrue(Roaming.HELD.contains("roaming"))
    }

    private class Router : ConsolePost {
        val sent = CopyOnWriteArrayList<Pair<String, JSONObject>>()
        override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
            sent += url.substringAfterLast('/') to JSONObject(body)
            return ConsoleReply(200, """{"lease_s":45}""")
        }
        fun last(path: String) = sent.last { it.first == path }.second
        fun count(path: String) = sent.count { it.first == path }
    }

    private val config = LegAnnouncer.Config("192.0.2.7:8787", "tok", "pixel-8-3f9a", "Pixel 8", 51999)

    private fun waitUntil(what: String, done: () -> Boolean) {
        val end = System.nanoTime() + 5_000_000_000L
        while (!done()) {
            assertTrue("timed out: $what", System.nanoTime() < end)
            Thread.sleep(5)
        }
    }

    @Test
    fun `an announcement says whether the phone roams`() {
        val router = Router()
        val announcer = LegAnnouncer(router)
        announcer.announce(config, "192.0.2.9")
        assertFalse("nothing known, nothing said", router.last("announce").has("roaming"))
        announcer.announce(config, "192.0.2.9", roaming = home)
        assertEquals(false, router.last("announce").get("roaming"))
        assertFalse(router.last("announce").has("roaming_allowed"))
        announcer.announce(config, "192.0.2.9", roaming = Roaming(true, allowed = true))
        assertEquals(true, router.last("announce").get("roaming"))
        assertEquals(true, router.last("announce").get("roaming_allowed"))
    }

    @Test
    fun `starting to roam withdraws at once and coming home announces at once`() {
        val router = Router()
        var now = home
        val announcer = LegAnnouncer(router, renewIntervalMs = 60_000)
        announcer.start(
            config,
            address = { "192.0.2.9" },
            gate = object : LegAnnouncer.Gate {
                override fun closedBecause() = AnnounceHold.closedBecause(null, true, now)
                override fun goodbyeReason(closed: String) = AnnounceHold.goodbyeReason(closed)
            },
            legReport = { LegReport.from(RelayStats(listening = true, cellularReady = true, roamingHeld = now.held), 0L) },
            roaming = { now },
        ) {}
        try {
            waitUntil("the first announce") { router.count("announce") == 1 }
            now = away
            announcer.wake()
            waitUntil("the goodbye") { router.count("withdraw") == 1 }
            assertEquals("roaming", router.last("withdraw").getString("reason"))
            assertEquals("roaming", router.last("withdraw").getJSONObject("leg_report").getString("reason"))
            now = home
            announcer.wake()
            waitUntil("the announce at home") { router.count("announce") == 2 }
        } finally {
            announcer.stop()
        }
    }

    // ---- the service, read as text: the app has no instrumented test target (#48)

    private fun source(name: String): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, "companion-android/app/src/main/java/app/zippie/companion/$name")
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        error("cannot find $name")
    }

    @Test
    fun `the service hears of roaming from the cellular network and acts at once`() {
        val callback = source("RelayService.kt")
            .substringAfter("private fun registerCellularCallbackLocked(").substringBefore("networkCallback = callback")
        assertTrue(callback.contains("NET_CAPABILITY_NOT_ROAMING"))
        assertTrue(callback.contains("onRoamingChanged()"))
        assertFalse(
            "no lookup on the cellular network before it is known whether it roams",
            callback.contains("ispResolver.onRoute(CellularDnsRoute("),
        )
        val changed = source("RelayService.kt")
            .substringAfter("private fun onRoamingChanged() {").substringBefore("\n    }")
        assertTrue(changed.contains("announcer.wake()"))
        assertTrue(changed.contains("publish()"))
    }

    @Test
    fun `a datagram is not sent over cellular while the phone roams`() {
        val pump = source("RelayService.kt").substringAfter("private fun pumpUp() {").substringBefore("private fun pumpDown")
        val check = pump.indexOf("if (!roamingNow().mayCarry) continue")
        assertTrue(check in 0 until pump.indexOf("cell.send(txPacket)"))
    }

    @Test
    fun `the switch is off until somebody turns it on`() {
        assertTrue(source("Roaming.kt").contains("getBoolean(KEY, false)"))
        assertTrue(source("RelayScreen.kt").contains("RoamingSwitch(onRoamingAllowedChanged)"))
        assertTrue(source("MainActivity.kt").contains("onRoamingAllowedChanged = ::setRoamingAllowed"))
    }
}
