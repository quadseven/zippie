package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The words and the colour choice of the Relay screen's fault lines
 * (zippie#702). The expected lines are written out here in full.
 */
class RelayFaultLinesTest {

    private val now = 1_000_000L
    private val unreachable = "down: sendto failed: ENETUNREACH (Network is unreachable)"

    private fun fault(source: FaultSource, message: String, count: Long, agoMs: Long, current: Boolean) =
        RelayFault(source, message, count, now - agoMs, current)

    @Test
    fun `nothing failed, nothing said`() {
        assertEquals(emptyList<RelayFaultLines.Line>(), RelayFaultLines.of(emptyList(), now))
    }

    @Test
    fun `a fault that is still happening is alarming, with its count and age`() {
        assertEquals(
            listOf(RelayFaultLines.Line("$unreachable (57 times, last 3s ago)", alarming = true)),
            RelayFaultLines.of(listOf(fault(FaultSource.LAN_SEND, unreachable, 57, 3_000L, true)), now),
        )
    }

    @Test
    fun `a fault that is over is told without alarm`() {
        assertEquals(
            listOf(RelayFaultLines.Line("Earlier: $unreachable (once, 5m ago)", alarming = false)),
            RelayFaultLines.of(listOf(fault(FaultSource.LAN_SEND, unreachable, 1, 300_000L, false)), now),
        )
    }

    @Test
    fun `what is wrong now comes above what is over`() {
        val lines = RelayFaultLines.of(
            listOf(
                fault(FaultSource.CELLULAR, "cellular lost; the relay is not carrying", 2, 180_000L, false),
                fault(FaultSource.LAN_SEND, unreachable, 4, 0L, true),
            ),
            now,
        )
        assertEquals(
            listOf(
                RelayFaultLines.Line("$unreachable (4 times, last 0s ago)", alarming = true),
                RelayFaultLines.Line(
                    "Earlier: cellular lost; the relay is not carrying (2 times, last 3m ago)",
                    alarming = false,
                ),
            ),
            lines,
        )
    }

    @Test
    fun `a failure stamped after the report does not read as a negative age`() {
        assertEquals(
            "up: EPERM (once, 0s ago)",
            RelayFaultLines.of(listOf(fault(FaultSource.CELL_SEND, "up: EPERM", 1, -400L, true)), now).single().text,
        )
    }
}
