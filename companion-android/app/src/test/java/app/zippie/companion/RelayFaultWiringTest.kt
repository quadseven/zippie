package app.zippie.companion

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * That [RelayService] tells the fault record what happened (zippie#702).
 *
 * Read from the source, like [CellularHandoverWiringTest], because the service
 * cannot be built off a phone. Comments are stripped, so prose never satisfies a
 * check. The behavior of the record itself is in [RelayFaultsTest].
 */
class RelayFaultWiringTest {

    private fun code(name: String): String =
        File("src/main/java/app/zippie/companion/$name").readText()
            .replace(Regex("""/\*.*?\*/""", RegexOption.DOT_MATCHES_ALL), "")
            .lineSequence().joinToString("\n") { it.substringBefore("//") }

    private fun body(source: String, signature: String): String {
        assertTrue("$signature is missing", source.contains(signature))
        return source.substringAfter(signature).substringBefore("\n    private fun ")
    }

    private val service = code("RelayService.kt")
    private val pumpUp = body(service, "private fun pumpUp()")
    private val pumpDown = body(service, "private fun pumpDown()")

    /** The statement right after [call], where a failure cannot have reached. */
    private fun assertNext(pump: String, call: String, next: String) {
        val lines = pump.lines().map { it.trim() }.filter { it.isNotEmpty() }
        val at = lines.indexOf(call)
        assertTrue("$call is missing", at >= 0)
        assertEquals("the line after $call", next, lines[at + 1])
    }

    /** THE DEFECT: nothing on the packet path ever said that a send had worked,
     *  so one failed send stayed on the screen until cellular bound again. */
    @Test
    fun `a send that worked is reported for its own direction`() {
        assertNext(pumpDown, "lan.send(txPacket)", "faults.worked(FaultSource.LAN_SEND)")
        assertNext(pumpUp, "cell.send(txPacket)", "faults.worked(FaultSource.CELL_SEND)")
    }

    /** After the catch block, whose every path leaves the pass with continue. */
    @Test
    fun `a receive that worked is reported for its own side`() {
        for ((pump, receive, worked) in listOf(
            Triple(pumpUp, "lan.receive(rxPacket)", "faults.worked(FaultSource.LAN_RECEIVE)"),
            Triple(pumpDown, "cell.receive(rxPacket)", "faults.worked(FaultSource.CELL_RECEIVE)"),
        )) {
            assertEquals("$worked must appear once", 2, pump.split(worked).size)
            val between = pump.substringAfter(receive).substringBefore(worked)
            assertTrue("$worked must follow the catch of $receive", between.contains("continue"))
            assertFalse("$worked must not wait for a send", between.contains(".send("))
        }
    }

    @Test
    fun `each packet failure names the operation that failed`() {
        val expected = listOf(
            pumpUp to """noteRateLimited("upstream receive: ${'$'}{e.message}", FaultSource.LAN_RECEIVE)""",
            pumpUp to """noteRateLimited("dropped upstream: cellular not ready", FaultSource.CELL_SEND)""",
            pumpUp to """noteRateLimited("up: ${'$'}{e.message}", FaultSource.CELL_SEND)""",
            pumpDown to """noteRateLimited("downstream receive: ${'$'}{e.message}", FaultSource.CELL_RECEIVE)""",
            pumpDown to """noteRateLimited("down dropped: no router peer learned yet", FaultSource.LAN_SEND)""",
            pumpDown to """noteRateLimited("down dropped: LAN socket is gone", FaultSource.LAN_SEND)""",
            pumpDown to """noteRateLimited("down: ${'$'}{e.message}", FaultSource.LAN_SEND)""",
        )
        for ((pump, call) in expected) assertTrue("missing: $call", pump.contains(call))
        assertEquals(
            "a new packet failure needs a line here",
            expected.size,
            (pumpUp + pumpDown).split("noteRateLimited(").size - 1,
        )
    }

    @Test
    fun `the packet loops never publish, lock or read the fault record`() {
        for (pump in listOf(pumpUp, pumpDown)) {
            assertFalse("no publish per datagram", pump.contains("publish("))
            assertFalse("no lock per datagram", pump.contains("synchronized("))
            assertFalse("no snapshot per datagram", pump.contains("faults.snapshot("))
        }
        val worked = code("RelayFaults.kt").substringAfter("fun worked(").substringBefore("\n    }")
        assertTrue("worked() must do nothing unless a failure is open", worked.contains("if (slot.unanswered)"))
        assertFalse("worked() must take no lock", worked.contains("synchronized"))
        assertFalse("worked() must not read the clock", worked.contains("currentTimeMillis"))
    }

    @Test
    fun `a cellular bind clears the cellular faults and nothing towards the router`() {
        val cleared = Regex("""faults\.cleared\(FaultSource\.(\w+)\)""")
            .findAll(body(service, "private fun onCellularBound(")).map { it.groupValues[1] }.toList()
        assertEquals(listOf("CELLULAR", "CELL_SEND", "CELL_RECEIVE"), cleared)
    }

    @Test
    fun `a pin that took clears the pin fault and nothing else`() {
        val cleared = Regex("""faults\.cleared\(FaultSource\.(\w+)\)""")
            .findAll(body(service, "private fun pinLegSocket(")).map { it.groupValues[1] }.toList()
        assertEquals(listOf("LEG_PIN"), cleared)
    }

    @Test
    fun `the published error is the current one, never a remembered one`() {
        val snapshot = body(service, "private fun snapshot()")
        assertTrue(snapshot.contains("lastError = RelayFaults.current(seenFaults)"))
        assertTrue(snapshot.contains("faults = seenFaults"))
        assertFalse("the service must keep no second copy of the error", service.contains("var lastError"))
    }

    @Test
    fun `the screen draws the fault lines and not the raw error`() {
        val screen = code("RelayScreen.kt")
        assertTrue(screen.contains("RelayFaultLines.of(stats.faults"))
        assertFalse("stats.lastError would draw the same fault twice", screen.contains("stats.lastError"))
    }
}
