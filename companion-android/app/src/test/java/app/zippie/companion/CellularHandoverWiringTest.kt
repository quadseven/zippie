package app.zippie.companion

import java.io.File
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Source-wiring guards for cellular handover and teardown in [RelayService].
 *
 * Follows the same pattern as [LegSocketPinTest]: strips comments before
 * checking method bodies so warning prose never satisfies a wiring check.
 */
class CellularHandoverWiringTest {

    private val relativePath = "app/src/main/java/app/zippie/companion/RelayService.kt"

    private fun source(): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, relativePath)
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        throw AssertionError("cannot find $relativePath - if it moved, move this check with it")
    }

    private fun codeOnly(text: String): String =
        text.replace(Regex("""/\*.*?\*/""", RegexOption.DOT_MATCHES_ALL), "")
            .lineSequence()
            .joinToString("\n") { line -> line.substringBefore("//") }

    private fun body(source: String, signature: String): String {
        val start = source.indexOf(signature)
        assertTrue("$signature is missing from RelayService", start >= 0)
        val rest = source.substring(start + signature.length)
        val end = rest.indexOf("\n    private fun ")
        return if (end < 0) rest else rest.substring(0, end)
    }

    @Test
    fun requestCellularDelegatesOnAvailableAndOnLostWithNetworkToController() {
        // The callback is built in one place for the first request and for the
        // stall watchdog's re-request (zippie#603).
        val requestBody = codeOnly(body(source(), "private fun registerCellularCallbackLocked("))

        assertTrue(
            "requestCellular must pass network from onAvailable to cellular controller",
            requestBody.contains("controller.onAvailable(network)"),
        )
        assertTrue(
            "requestCellular must pass network from onLost to cellular controller so stale " +
                "networks cannot close the active socket during handover",
            requestBody.contains("controller.onLost(network)"),
        )
    }

    @Test
    fun theStallWatchdogStartsAfterTheFirstRequest() {
        val requestBody = codeOnly(body(source(), "private fun requestCellular("))
        val registerIdx = requestBody.indexOf("registerCellularCallbackLocked(")
        val watchIdx = requestBody.indexOf("controller.watch()")

        assertTrue("requestCellular must register the cellular callback", registerIdx >= 0)
        assertTrue(
            "requestCellular must start the stall watchdog after the request (zippie#603)",
            watchIdx > registerIdx,
        )
    }

    @Test
    fun aStallWithdrawsTheRequestAndMakesItAgain() {
        val src = codeOnly(source())
        val stalled = src.substring(src.indexOf("override fun onStalled("))
        assertTrue(
            "onStalled must re-request the cellular network (zippie#603)",
            stalled.substringBefore("\n                }").contains("reRequestCellular(waitedMs)"),
        )

        val reRequest = codeOnly(body(source(), "private fun reRequestCellular("))
        val runningIdx = reRequest.indexOf("if (!running) return")
        val unregisterIdx = reRequest.indexOf("unregisterNetworkCallback(old)")
        val registerIdx = reRequest.indexOf("registerCellularCallbackLocked(")
        assertTrue("reRequestCellular must hold cellularRequestLock", reRequest.contains("synchronized(cellularRequestLock)"))
        assertTrue("reRequestCellular must do nothing once the service stops", runningIdx >= 0)
        assertTrue(
            "reRequestCellular must withdraw the old request before making a new one",
            runningIdx < unregisterIdx && unregisterIdx < registerIdx,
        )

        val destroyBody = codeOnly(body(source(), "override fun onDestroy("))
        assertTrue(
            "onDestroy must withdraw the request under the same lock as the re-request",
            destroyBody.contains("synchronized(cellularRequestLock)"),
        )
    }

    @Test
    fun onDestroyStopsCellularControllerBeforeQuittingCallbackThread() {
        val destroyBody = codeOnly(body(source(), "override fun onDestroy("))
        val stopIdx = destroyBody.indexOf("cellularController?.stop()")
        val clearHandlerIdx = destroyBody.indexOf("callbackHandler?.removeCallbacksAndMessages(null)")
        val quitIdx = destroyBody.indexOf("callbackThread?.quitSafely()")

        assertTrue("onDestroy must stop cellularController", stopIdx >= 0)
        assertTrue("onDestroy must clear pending callbackHandler messages", clearHandlerIdx >= 0)
        assertTrue("onDestroy must quit callbackThread", quitIdx >= 0)
        assertTrue(
            "onDestroy must stop cellularController before quitting callbackThread",
            stopIdx < quitIdx,
        )
        assertTrue(
            "onDestroy must clear callbackHandler before quitting callbackThread",
            clearHandlerIdx < quitIdx,
        )
    }

    @Test
    fun theAnnouncementIsGatedOnABoundCellularSocket() {
        // zippie#603: no bound socket, no announcement. A gate that is dropped
        // or that reads something other than cellularReady puts the unbound
        // leg back on the router.
        val start = codeOnly(body(source(), "private fun startAnnouncing("))
        val gateIdx = start.indexOf("gate =")
        val startIdx = start.indexOf("announcer.start(")
        assertTrue("startAnnouncing must start the announcer", startIdx >= 0)
        assertTrue(
            "startAnnouncing must pass the announcer a gate (zippie#603)",
            gateIdx > startIdx,
        )
        assertTrue(
            "the gate must read cellularReady",
            start.substring(gateIdx).substringBefore("onAnnounced").contains("cellularReady"),
        )
    }

    @Test
    fun everyCellularStateChangeWakesTheAnnouncer() {
        val bound = codeOnly(body(source(), "private fun onCellularBound("))
        val failed = codeOnly(body(source(), "private fun onCellularBindFailed("))
        val lost = codeOnly(body(source(), "private fun onCellularLost("))
        for ((name, text) in listOf("onCellularBound" to bound, "onCellularBindFailed" to failed, "onCellularLost" to lost)) {
            assertTrue(
                "$name must wake the announcer so the gate change is acted on at once (zippie#603)",
                text.contains("announcer.wake()"),
            )
        }
        assertTrue(
            "onCellularBound must set cellularReady before it wakes the announcer",
            bound.indexOf("cellularReady = true") in 0 until bound.indexOf("announcer.wake()"),
        )
        assertTrue(
            "onCellularLost must clear cellularReady before it wakes the announcer",
            lost.indexOf("cellularReady = false") in 0 until lost.indexOf("announcer.wake()"),
        )
    }

    @Test
    fun aHeldAnnouncementNeverReadsAsAnnounced() {
        // RelayStats.isAnnounced is a prefix test on this text, and the
        // second-chance guard trusts it.
        val text = codeOnly(body(source(), "private fun onAnnounced("))
        val held = text.substring(text.indexOf("Outcome.Held"))
        assertTrue(
            "the held text must start with Not announcing",
            held.substringBefore("}").contains("\"Not announcing: "),
        )
    }

    /** #777. The bind retry, its watchdog and the renewal run on clocks that
     *  stop in sleep, so each way out of the bond buys a bounded minute awake. */
    @Test
    fun losingCellularKeepsThePhoneAwakeForABoundedTime() {
        val src = source()
        assertTrue(codeOnly(body(src, "private fun onCellularLost(")).contains("stayAwakeToRecover()"))
        assertTrue(
            codeOnly(body(src, "private fun registerCellularCallbackLocked("))
                .contains("if (!cellularReady) stayAwakeToRecover()"),
        )
        assertTrue(codeOnly(body(src, "override fun onStartCommand(")).contains("recoverLegIfAbsent()"))
        assertTrue(codeOnly(body(src, "private fun recoverLegIfAbsent(")).contains("stayAwakeToRecover()"))
        assertTrue(codeOnly(body(src, "private fun stayAwakeToRecover(")).contains("acquire(RECOVERY_AWAKE_MS)"))
        assertFalse(
            "a failed bind repeats without coverage and would hold the phone awake",
            codeOnly(body(src, "private fun onCellularBindFailed(")).contains("stayAwakeToRecover()"),
        )
        assertTrue(codeOnly(body(src, "override fun onDestroy(")).contains("releaseRecovery()"))
        assertTrue(
            java.io.File("src/main/AndroidManifest.xml").readText().contains("android.permission.WAKE_LOCK"),
        )
    }
}
