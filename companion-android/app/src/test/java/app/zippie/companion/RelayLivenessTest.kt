package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Supervision already wakes forever - `setAndAllowWhileIdle`, every 15 minutes,
 * indefinitely. What it lacked was the ability to tell a working relay from a
 * frozen one, so every wake-up confirmed the broken state and changed nothing.
 */
class RelayLivenessTest {

    private val now = 1_000_000L

    private fun report(ageMs: Long) =
        RelayReport(RelayStats(listening = true), updatedAtMs = now - ageMs)

    @Test
    fun `no report at all is absent, not frozen`() {
        // The process was reclaimed and the in-memory store went with it. An
        // ordinary start is right; stopping first would be a pointless no-op.
        val v = RelayLiveness.evaluate(null, now)
        assertEquals(RelayLiveness.Absent, v)
        assertFalse(v.needsHardRestart)
    }

    @Test
    fun `a relay reporting on schedule is healthy and must not be touched`() {
        val v = RelayLiveness.evaluate(report(RelayReport.HEARTBEAT_MS), now)
        assertEquals(RelayLiveness.Healthy, v)
        assertFalse("restarting a working relay drops the bond's leg", v.needsHardRestart)
    }

    @Test
    fun `a heartbeat that stopped is frozen and needs a hard restart`() {
        val quiet = RelayLiveness.FROZEN_AFTER_MS + 1
        val v = RelayLiveness.evaluate(report(quiet), now)
        assertTrue(v.needsHardRestart)
        assertEquals(RelayLiveness.Frozen(quiet), v)
    }

    @Test
    fun `the restart threshold is later than the screen's staleness threshold`() {
        // The UI may say "not reporting" early - being wrong is free there.
        // This decision costs a healthy leg when it is wrong, so it waits.
        assertTrue(
            "a restart must never fire before the screen would even complain",
            RelayLiveness.FROZEN_AFTER_MS > RelayReport.STALENESS_MS)
        val borderline = report(RelayReport.STALENESS_MS + 1)
        assertFalse(
            "stale enough to display is NOT stale enough to restart",
            RelayLiveness.evaluate(borderline, now).needsHardRestart)
    }

    @Test
    fun `exactly at the threshold counts as frozen`() {
        assertTrue(RelayLiveness.evaluate(
            report(RelayLiveness.FROZEN_AFTER_MS), now).needsHardRestart)
    }

    @Test
    fun `a clock that went backwards never reads as frozen`() {
        // These phones sit unattended for weeks and do get NTP corrections.
        // Waiting one more cycle costs 15 minutes; a restart loop costs the bond.
        val future = RelayReport(RelayStats(), updatedAtMs = now + 60_000)
        assertEquals(RelayLiveness.Healthy, RelayLiveness.evaluate(future, now))
    }

    @Test
    fun `a relay whose phone slept is healthy, however old its wall clock stamp is`() {
        // #777: Thread.sleep does not run while the processor is suspended, so
        // the heartbeat of a sleeping phone is old by the wall clock and young
        // by the clock it waits on. Ten minutes old on one, one second on the other.
        val beforeSleep = RelayReport(RelayStats(listening = true), updatedAtMs = 400_000L, beatMs = 999_000L)
        assertEquals(RelayLiveness.Healthy, RelayLiveness.evaluate(beforeSleep, nowMs = 1_000_000L))
    }

    @Test
    fun `a heartbeat that stopped while the phone was awake is frozen`() {
        // The wall clock stepped back after the write, so only awake time shows it.
        val dead = RelayReport(RelayStats(listening = true), updatedAtMs = 5_000_000L, beatMs = 80_000L)
        assertEquals(RelayLiveness.Frozen(12_000L), RelayLiveness.evaluate(dead, nowMs = 92_000L))
    }

    @Test
    fun `a resting relay is quiet on purpose, not frozen`() {
        // zippie#911: with no mobile data the relay withdraws its leg and stops
        // its heartbeat. The very record that reads as frozen here is the one
        // the same test above calls frozen, so the two cannot be confused:
        // restarting a resting relay would not bring mobile data back, it
        // would only tear down a service that is waiting correctly.
        val resting = RelayReport(
            RelayStats(listening = true, resting = true),
            updatedAtMs = 5_000_000L,
            beatMs = 80_000L,
        )
        val v = RelayLiveness.evaluate(resting, nowMs = 92_000L)
        assertEquals(RelayLiveness.Resting, v)
        assertFalse(v.needsHardRestart)
    }
}
