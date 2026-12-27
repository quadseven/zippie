package app.zippie.companion

import java.io.File
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A restart is a stop, a wait, and a start (#777).
 *
 * The stop used to be followed at once by the start. The service answers the
 * stop with stopSelf(), and that also drops a start command already queued
 * behind it, so the relay could end up stopped and nothing said so.
 */
class RelayRestartTest {

    private val running = RelayReport(RelayStats(listening = true), updatedAtMs = 1_000L)

    @Test
    fun `the wait lasts until the service has cleared its report`() = runBlocking {
        val report = MutableStateFlow<RelayReport?>(running)
        val stopped = async { RelayRestart.awaitStopped(report, timeoutMs = 5_000L) }
        delay(100)
        assertFalse("the old relay still reports", stopped.isCompleted)
        report.value = null
        assertTrue(stopped.await())
    }

    @Test
    fun `a relay that never stops is reported, not waited for`() = runBlocking {
        assertFalse(RelayRestart.awaitStopped(MutableStateFlow(running), timeoutMs = 50L))
    }

    @Test
    fun `a relay that is already gone needs no wait`() = runBlocking {
        assertTrue(RelayRestart.awaitStopped(MutableStateFlow(null), timeoutMs = 50L))
    }

    /** The receiver needs a real Android runtime, so its order is read from the source. */
    @Test
    fun `the receiver waits between the stop and the start`() {
        val source = File("src/main/java/app/zippie/companion/BootReceiver.kt").readText()
        val start = source.substringAfter("private suspend fun start(")
        val stop = start.indexOf("RelayService.ACTION_STOP")
        val wait = start.indexOf("RelayRestart.awaitStopped(")
        val begin = start.indexOf("context.startForegroundService(")
        assertTrue("stop $stop, wait $wait, start $begin", stop in 0 until wait && wait < begin)
    }

    /** The two clocks only help if production passes the one that stops in sleep. */
    @Test
    fun `the heartbeat is written and judged on the clock that stops in sleep`() {
        val main = "src/main/java/app/zippie/companion/"
        val receiver = File(main + "BootReceiver.kt").readText()
        assertTrue(receiver.contains("RelayLiveness.evaluate(report, SystemClock.uptimeMillis())"))
        val stats = File(main + "RelayStats.kt").readText()
        assertTrue(stats.contains("beatMs = SystemClock.uptimeMillis()"))
    }
}
