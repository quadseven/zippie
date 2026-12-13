package app.zippie.companion

import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RelayPowerAndPersistenceTest {

    // ---- BatteryExemptionCache ---------------------------------------------

    @Test
    fun `battery exemption cache avoids repeated reads within 60s and refreshes on cadence`() {
        val calls = AtomicInteger(0)
        var current = true
        val cache = BatteryExemptionCache(refreshIntervalMs = 60_000L) {
            calls.incrementAndGet()
            current
        }

        assertTrue(cache.get(nowMs = 1_000L))
        assertEquals(1, calls.get())

        current = false
        assertTrue(cache.get(nowMs = 30_000L))
        assertTrue(cache.get(nowMs = 60_999L))
        assertEquals(1, calls.get())

        assertFalse(cache.get(nowMs = 61_000L))
        assertEquals(2, calls.get())
    }

    @Test
    fun `battery exemption cache refresh forces immediate re-read`() {
        val calls = AtomicInteger(0)
        var current = false
        val cache = BatteryExemptionCache(refreshIntervalMs = 60_000L) {
            calls.incrementAndGet()
            current
        }

        assertFalse(cache.refresh(nowMs = 1_000L))
        assertEquals(1, calls.get())

        current = true
        assertTrue(cache.refresh(nowMs = 2_000L))
        assertEquals(2, calls.get())
    }

    // ---- LedgerSaveGate ----------------------------------------------------

    @Test
    fun `ledger save gate skips unchanged ticks and writes on counter or exhaustion change`() {
        val gate = LedgerSaveGate()
        val initial = LedgerSnapshot(dayUsed = 0L, monthUsed = 0L, budgetExhausted = false)
        gate.seed(initial)

        assertFalse(gate.shouldPersist(initial))

        val afterTraffic = LedgerSnapshot(dayUsed = 4_096L, monthUsed = 4_096L, budgetExhausted = false)
        assertTrue(gate.shouldPersist(afterTraffic))
        gate.markPersisted(afterTraffic)
        assertFalse(gate.shouldPersist(afterTraffic))

        val afterMonthOnly = LedgerSnapshot(dayUsed = 4_096L, monthUsed = 8_192L, budgetExhausted = false)
        assertTrue(gate.shouldPersist(afterMonthOnly))
        gate.markPersisted(afterMonthOnly)

        val exhausted = LedgerSnapshot(dayUsed = 4_096L, monthUsed = 8_192L, budgetExhausted = true)
        assertTrue(gate.shouldPersist(exhausted))
        gate.markPersisted(exhausted)
        assertFalse(gate.shouldPersist(exhausted))
    }

    // ---- WidgetRefreshGate -------------------------------------------------

    @Test
    fun `widget refresh gate skips when screen is off or state is unchanged`() {
        val gate = WidgetRefreshGate(minIntervalMs = 30_000L)
        val listening = WidgetRelayKey("Listening", "Waiting for router", WidgetContent.Tone.IDLE)
        val carrying = WidgetRelayKey("Carrying", "Part of the bond", WidgetContent.Tone.LIVE)

        // Screen off: skipped even on first state.
        assertFalse(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, listening, isInteractive = false, nowMs = 1_000L),
        )

        // Screen turns on: refreshes because listening was never drawn.
        assertTrue(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, listening, isInteractive = true, nowMs = 2_000L),
        )

        // Unchanged state even well past 30s: skipped.
        assertFalse(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, listening, isInteractive = true, nowMs = 60_000L),
        )

        // Changed state while screen is off: skipped, and does not consume the change.
        assertFalse(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, carrying, isInteractive = false, nowMs = 61_000L),
        )

        // Screen turns back on: refreshes to show carrying.
        assertTrue(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, carrying, isInteractive = true, nowMs = 62_000L),
        )
    }

    @Test
    fun `widget refresh gate always allows force redraw on clean stop`() {
        val gate = WidgetRefreshGate(minIntervalMs = 30_000L)
        val carrying = WidgetRelayKey("Carrying", "Part of the bond", WidgetContent.Tone.LIVE)

        assertTrue(
            gate.shouldRefresh(WidgetRefreshSource.RELAY, carrying, isInteractive = true, nowMs = 1_000L),
        )
        // Immediately after (within 30s) and with screen off, force = true must still redraw.
        assertTrue(
            gate.shouldRefresh(
                WidgetRefreshSource.RELAY,
                visibleKey = null,
                isInteractive = false,
                nowMs = 1_500L,
                force = true,
            ),
        )
    }

    // ---- ForegroundPoller --------------------------------------------------

    @Test
    fun `foreground poller stops when leaving started and refreshes immediately on return`() {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        try {
            val polls = AtomicInteger(0)
            val firstPoll = CountDownLatch(1)
            val secondPoll = CountDownLatch(1)
            val block = CompletableDeferred<Unit>()
            val poller = ForegroundPoller(
                scope = scope,
                intervalMs = 5_000L,
                onPoll = {
                    val n = polls.incrementAndGet()
                    if (n == 1) firstPoll.countDown()
                    if (n == 2) secondPoll.countDown()
                },
                delayFn = { block.await() },
            )

            assertFalse(poller.isPolling)
            assertEquals(0, polls.get())

            // Enter STARTED: immediate poll.
            poller.setForeground(true)
            assertTrue(firstPoll.await(2, TimeUnit.SECONDS))
            assertTrue(poller.isPolling)
            assertEquals(1, polls.get())

            // Leave STARTED: polling stops.
            poller.setForeground(false)
            assertFalse(poller.isPolling)

            // Return to STARTED: immediate second poll.
            poller.setForeground(true)
            assertTrue(secondPoll.await(2, TimeUnit.SECONDS))
            assertEquals(2, polls.get())
        } finally {
            scope.cancel()
        }
    }

    // ---- Wiring tripwires --------------------------------------------------

    @Test
    fun `relay service uses cellular gate instead of busy sleep`() {
        val service = File("src/main/java/app/zippie/companion/RelayService.kt").readText()
        assertFalse("Thread.sleep(200) busy-sleep must stay removed", service.contains("Thread.sleep(200)"))
        assertTrue(service.contains("cellularGate.awaitSocket()"))
        assertTrue(service.contains("batteryExemptionCache.get()"))
        assertTrue(service.contains("ledgerSaveGate.shouldPersist("))
    }

    @Test
    fun `main activity binds bond view model polling to started lifecycle`() {
        val activity = File("src/main/java/app/zippie/companion/MainActivity.kt").readText()
        assertTrue(activity.contains("Lifecycle.Event.ON_START -> model.setForeground(true)"))
        assertTrue(activity.contains("Lifecycle.Event.ON_STOP -> model.setForeground(false)"))
    }
}
