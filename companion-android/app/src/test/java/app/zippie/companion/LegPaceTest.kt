package app.zippie.companion

import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/**
 * An idle leg beats slower, and nothing takes the slower beat for a dead relay
 * (zippie#911). The same cases as `LegPaceTests` in ZippieCompanionKit.
 */
class LegPaceTest {

    @get:Rule
    val tmp = TemporaryFolder()

    /** What the router's own questions put through a leg at rest: about 16 KB a
     *  minute, and about 40 KB at its working pace. */
    private val restBytesPerS = 16L * 1024 / 60
    private val workingCheckBytesPerS = 40L * 1024 / 60

    /** A 24 kbit/s voice call with its packet headers, both directions. */
    private val callBytesPerS = 10_000L

    /** Beats [pace] for [seconds] of steady traffic, at its own pace, and
     *  returns how many beats that took. */
    private fun run(pace: LegPace, clock: Clock, seconds: Int, bytesPerS: Long): Int {
        val until = clock.ms + seconds * 1_000L
        var beats = 0
        while (clock.ms < until) {
            pace.beat(clock.ms, clock.bytes)
            beats++
            clock.ms += pace.everyMs
            clock.bytes += bytesPerS * pace.everyMs / 1_000
        }
        return beats
    }

    private class Clock(var ms: Long = 5_000_000L, var bytes: Long = 0L)

    // ---- the pace ----------------------------------------------------------

    @Test
    fun `a leg that carries only the router's questions beats every ten seconds`() {
        for (rate in listOf(0L, restBytesPerS, workingCheckBytesPerS)) {
            val pace = LegPace()
            val clock = Clock()
            run(pace, clock, 70, rate)
            assertTrue("$rate bytes a second is an idle leg", pace.idle)
            assertEquals(LegPace.IDLE_BEAT_MS, pace.everyMs)
            assertEquals("one idle hour", 360, run(pace, clock, 3_600, rate))
        }
    }

    @Test
    fun `a relay is not idle before it was watched for a whole minute`() {
        val pace = LegPace()
        val clock = Clock()
        assertEquals(30, run(pace, clock, 60, 0L))
        assertFalse(pace.idle)
        pace.beat(clock.ms, clock.bytes)
        assertTrue(pace.idle)
    }

    @Test
    fun `in use the beat is the two seconds it always was`() {
        val pace = LegPace()
        val clock = Clock()
        assertEquals("one hour of a call", 1_800, run(pace, clock, 3_600, callBytesPerS))
        assertFalse(pace.idle)
        assertEquals(2_000L, RelayReport.HEARTBEAT_MS)
        assertEquals(RelayReport.HEARTBEAT_MS, pace.everyMs)
    }

    @Test
    fun `a call that ends goes quiet a minute later and not before`() {
        val pace = LegPace()
        val clock = Clock()
        run(pace, clock, 120, callBytesPerS)
        run(pace, clock, 40, 0L)
        assertFalse(pace.idle)
        run(pace, clock, 30, 0L)
        assertTrue(pace.idle)
    }

    @Test
    fun `traffic around the limit does not switch the pace every minute`() {
        val pace = LegPace()
        val clock = Clock()
        run(pace, clock, 70, 0L)
        clock.bytes += LegPace.IDLE_BELOW_BYTES
        pace.beat(clock.ms, clock.bytes)
        assertFalse("back in use at once", pace.idle)
        run(pace, clock, 298, 0L)
        assertFalse("and it stays so for five minutes", pace.idle)
        run(pace, clock, 4, 0L)
        assertTrue(pace.idle)
    }

    @Test
    fun `a count that starts again or a clock that jumps back is watched anew`() {
        for (jump in listOf<(Clock) -> Unit>({ it.bytes = 0 }, { it.ms -= 1_000_000 })) {
            val pace = LegPace()
            val clock = Clock(bytes = 50_000)
            run(pace, clock, 70, 0L)
            assertTrue(pace.idle)
            jump(clock)
            pace.beat(clock.ms, clock.bytes)
            assertFalse(pace.idle)
        }
    }

    @Test
    fun `a new heartbeat starts at the fast beat`() {
        val pace = LegPace()
        val clock = Clock()
        run(pace, clock, 70, 0L)
        pace.reset()
        assertFalse(pace.idle)
        assertEquals(RelayReport.HEARTBEAT_MS, pace.everyMs)
    }

    // ---- back in use -------------------------------------------------------

    /** True when a pause of a minute ended within five seconds. */
    private fun pauseEnds(pace: LegPace, during: () -> Unit): Boolean {
        val ended = CountDownLatch(1)
        val waiting = Thread {
            try {
                pace.await(60_000)
                ended.countDown()
            } catch (e: InterruptedException) {
                // The test gave up on it.
            }
        }
        waiting.start()
        // Only once it really waits: before that the flag alone would do, and
        // a missing wake would pass.
        val limit = System.nanoTime() + 5_000_000_000L
        while (waiting.isAlive && waiting.state != Thread.State.TIMED_WAITING && System.nanoTime() < limit) {
            Thread.sleep(5)
        }
        during()
        val inTime = ended.await(5, TimeUnit.SECONDS)
        waiting.interrupt()
        waiting.join(5_000)
        return inTime
    }

    @Test
    fun `the datagram that fills the minute ends the pause at once`() {
        val pace = LegPace()
        val clock = Clock(bytes = 1_000)
        run(pace, clock, 70, 0L)
        assertTrue(pauseEnds(pace) { pace.traffic(1_000 + LegPace.IDLE_BELOW_BYTES) })
        pace.beat(clock.ms, 1_000 + LegPace.IDLE_BELOW_BYTES)
        assertFalse("and the next beat is a fast one", pace.idle)
    }

    @Test
    fun `traffic just before the pause is not lost`() {
        val pace = LegPace()
        run(pace, Clock(), 70, 0L)
        pace.traffic(LegPace.IDLE_BELOW_BYTES)
        assertTrue(pauseEnds(pace) {})
    }

    @Test
    fun `a byte too few leaves the pause alone, and so does any traffic at the fast beat`() {
        val idle = LegPace()
        run(idle, Clock(), 70, 0L)
        idle.traffic(LegPace.IDLE_BELOW_BYTES - 1)
        val busy = LegPace()
        run(busy, Clock(), 10, callBytesPerS)
        busy.traffic(1_000_000_000)
        for (pace in listOf(idle, busy)) {
            val from = System.nanoTime()
            pace.await(300)
            assertTrue(System.nanoTime() - from >= 250_000_000L)
        }
    }

    // ---- the limits move with the beat -------------------------------------

    private val stats = RelayStats(listening = true, cellularReady = true)

    @Test
    fun `an idle report is current for thirty seconds and restarts nothing for sixty`() {
        val idle = RelayReport(stats, updatedAtMs = 0L, everyMs = LegPace.IDLE_BEAT_MS)
        assertFalse(idle.isStale(30_000))
        assertTrue(idle.isStale(30_001))
        assertEquals(RelayLiveness.Healthy, RelayLiveness.evaluate(idle, 59_999))
        assertTrue(RelayLiveness.evaluate(idle, 60_000).needsHardRestart)
    }

    @Test
    fun `at the fast beat both limits are what they were`() {
        val inUse = RelayReport(stats, updatedAtMs = 0L)
        assertFalse(inUse.isStale(10_000))
        assertTrue(inUse.isStale(10_001))
        assertEquals(RelayLiveness.Healthy, RelayLiveness.evaluate(inUse, 11_999))
        assertTrue(RelayLiveness.evaluate(inUse, 12_000).needsHardRestart)
    }

    @Test
    fun `a relay going idle never reads as stopped from its file`() {
        val path = File(tmp.newFolder(), "relay_report.json")
        val file = RelayReportFile(path)
        val pace = LegPace()
        val clock = Clock()
        repeat(60) {
            pace.beat(clock.ms, clock.bytes)
            // Counters move on every beat, which is what the throttle is for.
            clock.bytes += restBytesPerS
            file.publish(RelayReport(stats.copy(upBytes = clock.bytes), clock.ms, everyMs = pace.everyMs))
            val justBeforeTheNext = clock.ms + pace.everyMs + 500
            val seen = RelayReportFile(path).read()!!
            assertFalse("beat ${it + 1}", seen.isStale(justBeforeTheNext))
            assertEquals(RelayLiveness.Healthy, RelayLiveness.evaluate(seen, justBeforeTheNext))
            clock.ms += pace.everyMs
        }
        assertTrue("the run must have reached the slow beat", pace.idle)
    }

    @Test
    fun `a new beat is written at once, whatever the throttle says`() {
        val path = File(tmp.newFolder(), "relay_report.json")
        val file = RelayReportFile(path)
        file.publish(RelayReport(stats, 0))
        file.publish(RelayReport(stats, 2_000, everyMs = LegPace.IDLE_BEAT_MS))
        assertEquals(LegPace.IDLE_BEAT_MS, RelayReportFile(path).read()!!.everyMs)
        file.publish(RelayReport(stats, 4_000))
        assertEquals(RelayReport.HEARTBEAT_MS, RelayReportFile(path).read()!!.everyMs)
    }

    @Test
    fun `an older record is a fast one, and no record can name a slower beat than ours`() {
        val path = File(tmp.newFolder(), "relay_report.json")
        path.writeText("""{"version":1,"updatedAtMs":0}""")
        assertEquals(RelayReport.HEARTBEAT_MS, RelayReportFile(path).read()!!.everyMs)
        path.writeText("""{"version":1,"updatedAtMs":0,"everyMs":86400000}""")
        assertEquals(LegPace.IDLE_BEAT_MS, RelayReportFile(path).read()!!.everyMs)
    }

    // ---- the carrier's name ------------------------------------------------

    @Test
    fun `an idle leg looks the name up every fifteen minutes, one in use every five`() {
        for ((idle, minutes) in listOf(true to 15L, false to 5L)) {
            var now = 0L
            var lookups = 0
            val answers = IspRoute { name, _ ->
                if (name == IspResolver.PUBLIC_IP_NAME) listOf("198.51.100.17") else listOf("customer.provider.test")
            }
            val resolver = IspResolver(clock = { now }, threadFactory = { work ->
                lookups++
                Thread().also { work.run() }
            })
            resolver.onRoute(answers)
            assertEquals("a new network is looked up at once", 1, lookups)
            now = minutes * 60_000 - 1
            resolver.update(idle)
            assertEquals(1, lookups)
            now++
            resolver.update(idle)
            assertEquals(2, lookups)
            assertEquals("Provider", resolver.name())
        }
    }

    @Test
    fun `an idle leg without a name asks at the ordinary pace`() {
        var now = 0L
        var lookups = 0
        val resolver = IspResolver(clock = { now }, threadFactory = { work ->
            lookups++
            Thread().also { work.run() }
        })
        resolver.onRoute { _, _ -> emptyList() }
        now = 5 * 60_000
        resolver.update(idle = true)
        assertEquals(2, lookups)
        assertNull(resolver.name())
    }
}
