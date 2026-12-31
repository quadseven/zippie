package app.zippie.companion

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Source-wiring guards for a phone with no mobile data in [RelayService]
 * (zippie#911).
 *
 * The rule itself is proved by [MobileDataOfferTest] and the goodbye by
 * [LegAnnouncerTest]; what cannot be proved off a device is that the service
 * wires them the way the ticket asks. These checks read the source with the
 * comments stripped, as [CellularHandoverWiringTest] does, so prose can never
 * satisfy one of them.
 *
 * The properties they hold in place:
 *
 * - the system's own network message is what decides, on a request that is held
 *   through rest - with wifi up, Android may keep mobile data down when nobody
 *   asks for it, and the phone would never wake;
 * - the gap is measured on a clock that keeps running while the phone sleeps;
 * - the hold has exactly one timer, and rest leaves none;
 * - nothing that could send runs at rest.
 */
class MobileDataWiringTest {

    private fun source(relativePath: String): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, relativePath)
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        throw AssertionError("cannot find $relativePath - if it moved, move this check with it")
    }

    private val service: String by lazy {
        codeOnly(source("app/src/main/java/app/zippie/companion/RelayService.kt"))
    }

    private val boot: String by lazy {
        codeOnly(source("app/src/main/java/app/zippie/companion/BootReceiver.kt"))
    }

    private fun codeOnly(text: String): String =
        text.replace(Regex("""/\*.*?\*/""", RegexOption.DOT_MATCHES_ALL), "")
            .lineSequence()
            .joinToString("\n") { line -> line.substringBefore("//") }

    private fun body(text: String, signature: String, nextMember: String = "\n    private fun "): String {
        val start = text.indexOf(signature)
        assertTrue("$signature is missing", start >= 0)
        val rest = text.substring(start + signature.length)
        val end = rest.indexOf(nextMember)
        return if (end < 0) rest else rest.substring(0, end)
    }

    private fun indexAfter(text: String, needle: String, from: Int = 0): Int {
        val at = text.indexOf(needle, from)
        assertTrue("expected to find: $needle", at >= 0)
        return at
    }

    // ---- the system's own message ------------------------------------------

    @Test
    fun `a start watches mobile data before it announces or beats`() {
        val start = body(service, "override fun onStartCommand(")
        val request = indexAfter(start, "requestCellular()")
        val watch = indexAfter(start, "watchMobileData()", request)
        val announce = indexAfter(start, "startAnnouncing()", watch)
        indexAfter(start, "startHeartbeat()", announce)
    }

    @Test
    fun `the watcher asks for mobile data, so a resting phone on wifi can wake`() {
        // A relay phone is on the router's wifi. With wifi up Android may take
        // mobile data down once no app asks for it, and rest gives the relay's
        // own request back. A passive callback would then wait for good.
        val watch = body(service, "private fun watchMobileData(")
        assertTrue("the watcher must hold a request", watch.contains("cm.requestNetwork(request, callback, handler)"))
        assertFalse("a passive callback cannot bring mobile data back", watch.contains("registerNetworkCallback("))

        // Every message re-reads the system's own list rather than trusting the
        // one network object it was handed: a phone can hold two cellular
        // networks at once, and losing one of them is not losing mobile data.
        val callback = watch.substring(watch.indexOf("object : ConnectivityManager.NetworkCallback()"))
        assertTrue(callback.contains("override fun onAvailable(network: Network) = onMobileData(mobileDataNow())"))
        assertTrue(callback.contains("override fun onLost(network: Network) = onMobileData(mobileDataNow(lost = network))"))
        assertTrue(callback.contains("onCapabilitiesChanged("))
        assertTrue(callback.contains("= onMobileData(mobileDataNow())"))

        val now = body(service, "private fun mobileDataNow(")
        assertTrue(now.contains("cm.allNetworks"))
        assertTrue("the list may still hold the network just lost", now.contains("if (network == lost) return@any false"))
        assertTrue(now.contains("TRANSPORT_CELLULAR"))
        assertTrue(now.contains("NET_CAPABILITY_INTERNET"))
    }

    @Test
    fun `the gap is measured on a clock that keeps running while the phone sleeps`() {
        // A gap is real time: a phone that sleeps through a tunnel has still
        // been without mobile data for as long as the tunnel lasted.
        val nowS = body(service, "private fun nowS(")
        assertTrue(nowS.contains("SystemClock.elapsedRealtime()"))
        assertFalse("the wall clock steps back when it is corrected", nowS.contains("currentTimeMillis"))

        val onMobileData = body(service, "private fun onMobileData(")
        assertTrue(onMobileData.contains("val now = nowS()"))
        assertTrue(onMobileData.contains("offer.mobileData(available, now, replies)"))
    }

    @Test
    fun `a message that finds the hold over rests first, then offers on the same word`() {
        // The timer runs on a clock the phone's sleep can hold back, so the
        // message that says mobile data is back may be the first thing to find
        // the hold over. The leg must go before it is offered again.
        val onMobileData = body(service, "private fun onMobileData(")
        val first = indexAfter(onMobileData, "offer.mobileData(available, now, replies)")
        val guard = indexAfter(onMobileData, "effect == MobileDataOffer.Effect.REST && available", first)
        val leave = indexAfter(onMobileData, "rest()", guard)
        val second = indexAfter(onMobileData, "offer.mobileData(true, now, replies)", leave)
        assertTrue(second < indexAfter(onMobileData, "when (effect)"))
        assertTrue(onMobileData.contains("MobileDataOffer.Effect.REST -> rest()"))
        assertTrue(onMobileData.contains("MobileDataOffer.Effect.OFFER -> startOffering()"))
    }

    @Test
    fun `the offer again comes from the watcher, and the watcher is the only thing left`() {
        val offering = body(service, "private fun startOffering(")
        val request = indexAfter(offering, "requestCellular()")
        val announce = indexAfter(offering, "startAnnouncing()", request)
        indexAfter(offering, "startHeartbeat()", announce)
        assertFalse(
            "nothing may be scheduled to offer the relay again",
            offering.contains("postDelayed(") || offering.contains("Timer("),
        )

        val destroy = body(service, "override fun onDestroy(")
        assertTrue("the watcher must be unregistered when the service goes", destroy.contains("mobileDataCallback"))
        assertTrue(destroy.contains("unregisterNetworkCallback(callback)"))
    }

    // ---- one timer, and none at rest ----------------------------------------

    @Test
    fun `the hold has one timer, armed and cancelled in one place`() {
        val settle = body(service, "private fun settle(")
        assertTrue(settle.contains("handler.removeCallbacks(holdRunnable)"))
        assertTrue(settle.contains("handler.postDelayed(holdRunnable,"))
        assertTrue(
            "arming a hold for a kept leg must hold the processor for a bounded time, " +
                "because the renewal and this timer both wait on clocks that stop in sleep",
            settle.contains("stayAwakeForHold(") && settle.contains("HOLD_AWAKE_MARGIN_MS"),
        )
        assertTrue(settle.contains("announcer.hasLeg"))

        val expired = body(service, "private fun onHoldExpired(")
        assertTrue(expired.contains("offer.holdExpired(nowS())"))
        assertTrue(expired.contains("rest()"))
    }

    @Test
    fun `rest leaves no timer and stops everything that could send`() {
        val rest = body(service, "private fun rest(")
        assertTrue("the hold's timer must be cancelled", rest.contains("callbackHandler?.removeCallbacks(holdRunnable)"))
        assertTrue("the leg is withdrawn once", rest.contains("announcer.leave(LegAnnouncer.WITHDRAW_NETWORK_LOST)"))
        assertTrue("the heartbeat must end", rest.contains("heartbeatThread?.interrupt()"))
        assertTrue("the cellular request, its bind retries and its watchdog must go", rest.contains("withdrawCellularRequest()"))
        assertTrue("the last report says the phone is resting", rest.contains("publish()"))
        assertFalse(
            "the watcher's request is what wakes a resting phone, so rest must not touch it",
            rest.contains("mobileDataCallback"),
        )
        assertFalse(
            "nothing may be scheduled at rest",
            rest.contains("postDelayed(") || rest.contains("Timer("),
        )

        val withdraw = body(service, "private fun withdrawCellularRequest(")
        assertTrue(withdraw.contains("unregisterNetworkCallback(callback)"))
        assertFalse(withdraw.contains("mobileDataCallback"))
        assertTrue(withdraw.contains("cellularController?.stop()"))
    }

    @Test
    fun `a resting phone forwards nothing`() {
        // The router may still be waking a leg it has not yet given up on. A
        // phone with no mobile data drops those datagrams without a word.
        val pumpUp = body(service, "private fun pumpUp(")
        val drop = indexAfter(pumpUp, "if (offer.isResting) continue")
        indexAfter(pumpUp, "if (!guard.accept(rxPacket.address, rxPacket.port)) continue", drop)
    }

    @Test
    fun `the heartbeat ends at rest and hands the answer count to the callback thread`() {
        val heartbeat = body(service, "private fun startHeartbeat(")
        assertTrue(
            "a thread that finds it is no longer the heartbeat ends at once",
            heartbeat.contains("while (running && heartbeatThread === mine)"),
        )
        assertTrue(heartbeat.contains("break"))
        assertTrue(
            "the rule belongs to the callback thread, so the count is handed over",
            heartbeat.contains("callbackHandler?.post { offer.homeReplies(downDatagrams.get()) }"),
        )
    }

    @Test
    fun `the heartbeat runs at the leg's pace and every relayed datagram can end its pause`() {
        val heartbeat = body(service, "private fun startHeartbeat(")
        indexAfter(heartbeat, "pace.reset()")
        val judged = indexAfter(heartbeat, "pace.beat(SystemClock.elapsedRealtime(), relayedBytes())")
        val written = indexAfter(heartbeat, "publish()", judged)
        indexAfter(heartbeat, "ispResolver.update(pace.idle)", written)
        indexAfter(heartbeat, "pace.await(pauseMs)", written)
        assertFalse("a fixed pause would undo the pace", heartbeat.contains("Thread.sleep("))
        assertTrue(body(service, "private fun publish(").contains("everyMs = pace.everyMs"))
        for ((pump, counter) in listOf("pumpUp" to "upBytes", "pumpDown" to "downBytes")) {
            val code = body(service, "private fun $pump(")
            indexAfter(code, "pace.traffic(relayedBytes())", indexAfter(code, "$counter.addAndGet("))
        }
    }

    @Test
    fun `the announcement does not know the pace`() {
        assertFalse(codeOnly(source("app/src/main/java/app/zippie/companion/LegAnnouncer.kt")).contains("LegPace"))
        assertFalse(body(service, "private fun startAnnouncing(").contains("pace."))
        assertEquals(15_000L, LegAnnouncer.RENEW_INTERVAL_MS)
        assertEquals(45.0, LegAnnouncer.LEASE_S, 0.0)
    }

    // ---- nothing may announce while it may not -------------------------------

    @Test
    fun `nothing starts or wakes an announcer the rule forbids`() {
        for (signature in listOf(
            "private fun startAnnouncing(",
            "internal fun recoverAnnounceIfUnlocked(",
            "private fun recoverLegIfAbsent(",
        )) {
            val text = body(service, signature)
            assertTrue("$signature must respect the rule first", text.contains("if (!mayAnnounce) return"))
        }
        val may = body(service, "private val mayAnnounce:", nextMember = "\n    private ")
        assertTrue(may.contains("val phase = offer.phase"))
        assertTrue(may.contains("MobileDataOffer.Phase.HOLDING"))
        assertTrue(may.contains("announcer.hasLeg"))
    }

    @Test
    fun `the gate reads the rule's phase once, and that phase is volatile`() {
        // The gate is read on the announcer's thread and on the recovery
        // threads, while the rule is written on the callback thread. The phase
        // is volatile, so the last word is seen at once; and the gate reads it
        // ONCE, because two reads could see HOLDING and then RESTING, and open
        // the gate on a resting phone.
        val rule = codeOnly(source("app/src/main/java/app/zippie/companion/MobileDataOffer.kt"))
        assertTrue(
            "other threads read the phase, so it must be volatile",
            rule.contains("@Volatile var phase: Phase"),
        )

        val may = body(service, "private val mayAnnounce:", nextMember = "\n    private ")
        assertTrue(may.contains("val phase = offer.phase"))
        assertFalse("a second read of the phase could see RESTING", may.contains("offer.keepsLeg"))
        assertTrue(may.contains("phase != MobileDataOffer.Phase.RESTING"))
        assertTrue(may.contains("phase != MobileDataOffer.Phase.HOLDING || announcer.hasLeg"))
    }

    @Test
    fun `the announcer's gate is muted while the phone may not announce`() {
        val startAnnouncing = body(service, "private fun startAnnouncing(")
        assertTrue(startAnnouncing.contains("override fun muted(): Boolean = !mayAnnounce"))
        // Rest first, then AnnounceHold's own order: a resting phone says why
        // it is not announcing in its own words.
        val resting = indexAfter(startAnnouncing, "if (offer.isResting) {")
        // A gap shorter than the hold KEEPS the leg, so the gate stays open
        // for a phone that has one. RoamingTest holds what ends it all the same.
        val gap = indexAfter(startAnnouncing, "AnnounceHold.throughGap(", resting)
        val hold = indexAfter(startAnnouncing, "AnnounceHold.closedBecause(ledger.verdict().reason,", gap)
        indexAfter(startAnnouncing, "keepsLeg = offer.keepsLeg && announcer.hasLeg", hold)
        assertTrue(
            "the goodbye of a phone going to rest names the lost network, not the data cap",
            startAnnouncing.contains("if (closed == RESTING) LegAnnouncer.WITHDRAW_NETWORK_LOST"),
        )
    }

    @Test
    fun `a message while the goodbye is going out does not stop it`() {
        val settle = body(service, "private fun settle(")
        val resting = indexAfter(settle, "offer.isResting -> Unit")
        val silent = indexAfter(settle, "!mayAnnounce -> if (isAnnouncing) announcer.stop(", resting)
        indexAfter(settle, "!isAnnouncing -> startAnnouncing()", silent)
    }

    // ---- what the screen and supervision read --------------------------------

    @Test
    fun `the report says the phone is resting`() {
        val snapshot = body(service, "private fun snapshot(")
        assertTrue(snapshot.contains("resting = offer.isResting"))
    }

    @Test
    fun `supervision leaves a resting relay alone`() {
        val start = body(boot, "private suspend fun start(", nextMember = "\n    private ")
        val resting = indexAfter(start, "liveness is RelayLiveness.Resting")
        assertTrue(
            "a resting relay is not stopped before a start",
            start.indexOf("liveness is RelayLiveness.Frozen") < resting,
        )
    }
}
