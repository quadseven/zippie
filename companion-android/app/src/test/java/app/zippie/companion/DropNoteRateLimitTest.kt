package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class DropNoteRateLimitTest {

    @Test
    fun `repeated cellular-not-ready drops count every error but emit at most once per 30s`() {
        val errors = AtomicLong(0L)
        val logWarnings = AtomicInteger(0)
        val publishes = AtomicInteger(0)
        var lastError: String? = null

        val limiter = DropNoteRateLimiter(
            renoteMs = 30_000L,
            onErrorCounted = { errors.incrementAndGet() },
            onRecordLastError = { lastError = it },
            onEmit = {
                logWarnings.incrementAndGet()
                publishes.incrementAndGet()
            },
        )

        val message = "dropped upstream: cellular not ready"
        assertTrue(limiter.record(message, nowMs = 1_000L))
        for (i in 1..49) {
            assertFalse(limiter.record(message, nowMs = 1_000L + i * 500L))
        }

        assertEquals(50L, errors.get())
        assertEquals(message, lastError)
        assertEquals(1, logWarnings.get())
        assertEquals(1, publishes.get())

        // Once 30,000 ms has elapsed, the next drop emits once more.
        assertTrue(limiter.record(message, nowMs = 31_000L))
        assertEquals(51L, errors.get())
        assertEquals(2, logWarnings.get())
        assertEquals(2, publishes.get())
    }

    @Test
    fun `distinct socket error messages emit immediately and then throttle independently`() {
        val errors = AtomicLong(0L)
        val emits = AtomicInteger(0)
        var lastError: String? = null

        val limiter = DropNoteRateLimiter(
            renoteMs = 30_000L,
            onErrorCounted = { errors.incrementAndGet() },
            onRecordLastError = { lastError = it },
            onEmit = { emits.incrementAndGet() },
        )

        assertTrue(limiter.record("up: ENETUNREACH", nowMs = 10_000L))
        assertFalse(limiter.record("up: ENETUNREACH", nowMs = 10_500L))
        assertTrue(limiter.record("down: EPERM", nowMs = 11_000L))
        assertFalse(limiter.record("down: EPERM", nowMs = 11_500L))

        assertEquals(4L, errors.get())
        assertEquals("down: EPERM", lastError)
        assertEquals(2, emits.get())
    }

    @Test
    fun `relay service packet loops reuse DatagramPacket, rate-limit errors, and avoid PowerManager IPC`() {
        val service = File("src/main/java/app/zippie/companion/RelayService.kt").readText()
        val pumpSection = service.substringAfter("private fun pumpUp()")
            .substringBefore("private fun withinBudget()")

        assertFalse("packet loops must not call unthrottled note()", pumpSection.contains("note(\""))
        assertTrue(pumpSection.contains("noteRateLimited(\"upstream receive:"))
        assertTrue(pumpSection.contains("noteRateLimited(\"dropped upstream: cellular not ready\", FaultSource.CELL_SEND)"))
        assertTrue(pumpSection.contains("noteRateLimited(\"up:"))
        assertTrue(pumpSection.contains("noteRateLimited(\"downstream receive:"))
        assertTrue(pumpSection.contains("noteRateLimited(\"down:"))
        assertTrue(pumpSection.contains("rxPacket.setData(buffer, 0, buffer.size)"))
        assertTrue(pumpSection.contains("txPacket.socketAddress = home"))
        assertTrue(pumpSection.contains("txPacket.socketAddress = peer"))
        assertTrue(service.contains("ignoringBatteryOptimizations = batteryExemptionCache.cachedValue()"))
    }
}
