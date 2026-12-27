package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * When a relay fault is still happening, and when it is over (zippie#702).
 *
 * The case behind it: one send to the router failed while the phone's Wi-Fi was
 * away, and the screen went on showing it in red over a relay that was carrying.
 * Expected values come from the ticket's acceptance criteria. The settling time
 * is given to each test, so none of them reads it from the code under test.
 */
class RelayFaultsTest {

    private val unreachable = "down: sendto failed: ENETUNREACH (Network is unreachable)"

    private fun faults() = RelayFaults(settleMs = 30_000L)

    private fun RelayFaults.of(source: FaultSource, nowMs: Long): RelayFault =
        snapshot(nowMs).single { it.source == source }

    private fun RelayFaults.lastError(nowMs: Long): String? = RelayFaults.current(snapshot(nowMs))

    @Test
    fun `a relay that never failed has nothing to say`() {
        val f = faults()
        f.worked(FaultSource.LAN_SEND)
        assertEquals(emptyList<RelayFault>(), f.snapshot(1_000L))
        assertNull(f.lastError(1_000L))
    }

    @Test
    fun `one failed send stops being current once sends have worked, and is still told`() {
        val f = faults()
        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 100_000L)
        assertEquals(unreachable, f.lastError(100_000L))

        f.worked(FaultSource.LAN_SEND)

        assertNull("the fault is over and must not be the relay's error", f.lastError(130_000L))
        assertEquals(
            RelayFault(FaultSource.LAN_SEND, unreachable, count = 1, lastAtMs = 100_000L, current = false),
            f.of(FaultSource.LAN_SEND, 130_000L),
        )
    }

    @Test
    fun `the settling time ends exactly when it says`() {
        val f = faults()
        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 100_000L)
        f.worked(FaultSource.LAN_SEND)
        assertTrue(f.of(FaultSource.LAN_SEND, 129_999L).current)
        assertFalse(f.of(FaultSource.LAN_SEND, 130_000L).current)
    }

    /** Silence is not a repair. */
    @Test
    fun `a fault with no success since stays current however old it is`() {
        val f = faults()
        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 100_000L)
        val twoDaysLater = 100_000L + 2 * 86_400_000L
        assertEquals(unreachable, f.lastError(twoDaysLater))
    }

    @Test
    fun `sends that fail and work in turn read as one steady fault whose count climbs`() {
        val f = faults()
        var now = 100_000L
        for (i in 1..50) {
            f.failed(FaultSource.LAN_SEND, unreachable, now)
            assertTrue("after failure $i", f.of(FaultSource.LAN_SEND, now).current)
            f.worked(FaultSource.LAN_SEND)
            now += 2_000L
            val seen = f.of(FaultSource.LAN_SEND, now)
            assertTrue("after the success that followed failure $i", seen.current)
            assertEquals(i.toLong(), seen.count)
        }
    }

    @Test
    fun `a fault that returns after it was over is current again and keeps its count`() {
        val f = faults()
        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 100_000L)
        f.worked(FaultSource.LAN_SEND)
        assertFalse(f.of(FaultSource.LAN_SEND, 500_000L).current)

        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 500_000L)
        val again = f.of(FaultSource.LAN_SEND, 500_000L)
        assertTrue(again.current)
        assertEquals(2L, again.count)
        assertEquals(500_000L, again.lastAtMs)
    }

    /** Every pair, so a source added later cannot share a record with another. */
    @Test
    fun `an operation that worked, or was cleared, leaves every other fault alone`() {
        for (broken in FaultSource.entries) {
            for (fine in FaultSource.entries - broken) {
                val f = faults()
                f.failed(broken, "broken", nowMs = 100_000L)
                f.worked(fine)
                f.cleared(fine)
                assertEquals("$fine must not clear $broken", "broken", f.lastError(900_000L))
            }
        }
    }

    @Test
    fun `an event that ends a fault ends it at once`() {
        val f = faults()
        f.failed(FaultSource.CELLULAR, "cellular lost; the relay is not carrying", nowMs = 100_000L)
        f.cleared(FaultSource.CELLULAR)
        assertNull(f.lastError(100_001L))
        assertEquals(1L, f.of(FaultSource.CELLULAR, 100_001L).count)

        f.failed(FaultSource.CELLULAR, "cellular bind failed: timeout", nowMs = 100_002L)
        assertEquals("cellular bind failed: timeout", f.lastError(100_003L))
    }

    /** NoCellular prints this text, so a dropped datagram must not replace the
     *  reason that it was dropped. */
    @Test
    fun `lost cellular outranks the drops it causes, whichever came last`() {
        val f = faults()
        f.failed(FaultSource.CELLULAR, "cellular lost; the relay is not carrying", nowMs = 100_000L)
        f.failed(FaultSource.CELL_SEND, "dropped upstream: cellular not ready", nowMs = 100_500L)
        assertEquals("cellular lost; the relay is not carrying", f.lastError(100_500L))
    }

    @Test
    fun `a clock that steps back does not hold a mended fault in red`() {
        val f = faults()
        f.failed(FaultSource.LAN_SEND, unreachable, nowMs = 10_000_000L)
        f.worked(FaultSource.LAN_SEND)
        assertFalse(f.of(FaultSource.LAN_SEND, 5_000_000L).current)
    }
}
