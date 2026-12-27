package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDate
import java.time.ZoneOffset
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

/**
 * The cap has to REFUSE, not warn. Every test here fails if the enforcement is
 * softened into a display value.
 */
class DataBudgetTest {

    private val day = LocalDate.of(2026, 8, 5)

    @Test
    fun `an unconfigured budget never blocks`() {
        val ledger = BudgetLedger(DataBudget.unlimited, day)
        ledger.record(50L * 1024 * 1024 * 1024, day)
        assertTrue(ledger.verdict(day).isAllowed)
        assertFalse(DataBudget.unlimited.isConfigured)
    }

    @Test
    fun `spending up to the daily cap exhausts it`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 10 * MB), day)
        ledger.record(9 * MB, day)
        assertTrue(ledger.verdict(day).isAllowed)
        ledger.record(1 * MB, day)
        val verdict = ledger.verdict(day)
        assertFalse("at the cap is spent, not nearly spent", verdict.isAllowed)
        assertTrue(verdict is BudgetVerdict.DailyExhausted)
        assertNotNull(verdict.reason)
        assertTrue(verdict.reason!!.contains("10 MB of 10 MB"))
    }

    @Test
    fun `the monthly cap outranks the daily one`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 100 * MB, monthlyBytes = 5 * MB), day)
        ledger.record(6 * MB, day)
        assertTrue(ledger.verdict(day) is BudgetVerdict.MonthlyExhausted)
    }

    @Test
    fun `a new day reopens the daily cap but not the monthly one`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 10 * MB, monthlyBytes = 15 * MB), day)
        ledger.record(10 * MB, day)
        assertFalse(ledger.verdict(day).isAllowed)

        val tomorrow = day.plusDays(1)
        assertTrue("the day rolled over", ledger.verdict(tomorrow).isAllowed)
        assertEquals(0L, ledger.dayUsed)
        assertEquals("the month must not roll with the day", 10 * MB, ledger.monthUsed)

        ledger.record(5 * MB, tomorrow)
        assertTrue(ledger.verdict(tomorrow) is BudgetVerdict.MonthlyExhausted)
    }

    @Test
    fun `a new month clears both counters`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 10 * MB, monthlyBytes = 15 * MB), day)
        ledger.record(15 * MB, day)
        val nextMonth = LocalDate.of(2026, 9, 1)
        assertTrue(ledger.verdict(nextMonth).isAllowed)
        assertEquals(0L, ledger.dayUsed)
        assertEquals(0L, ledger.monthUsed)
    }

    /**
     * Wrapping past Long.MAX_VALUE would hand back a small "used" figure, which
     * is the one arithmetic outcome that silently switches the cap off.
     */
    @Test
    fun `counters saturate rather than wrap`() {
        val ledger = BudgetLedger(DataBudget(monthlyBytes = 1 * MB), day)
        ledger.record(Long.MAX_VALUE - 1, day)
        ledger.record(Long.MAX_VALUE - 1, day)
        assertEquals(Long.MAX_VALUE, ledger.monthUsed)
        assertFalse(ledger.verdict(day).isAllowed)
    }

    @Test
    fun `nothing is counted for an empty or negative datagram`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 1 * MB), day)
        ledger.record(0, day)
        ledger.record(-5, day)
        assertEquals(0L, ledger.dayUsed)
    }

    @Test
    fun `counters survive a restart through the codec`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 10 * MB), day)
        ledger.record(3 * MB, day)
        val restored = BudgetLedgerCodec.decode(
            BudgetLedgerCodec.encode(ledger),
            DataBudget(dailyBytes = 10 * MB),
        )
        assertNotNull(restored)
        assertEquals(3 * MB, restored!!.dayUsed)
        assertEquals(3 * MB, restored.monthUsed)
        assertEquals(BudgetLedger.dayIndex(day), restored.dayStamp)
        assertEquals(BudgetLedger.monthIndex(day), restored.monthStamp)
    }

    /**
     * An unreadable record must not decode into "nothing spent yet" - that is
     * the failure that costs money.
     */
    @Test
    fun `an unreadable record is rejected instead of read as zero`() {
        val budget = DataBudget(dailyBytes = 1 * MB)
        assertNull(BudgetLedgerCodec.decode(null, budget))
        assertNull(BudgetLedgerCodec.decode("", budget))
        assertNull(BudgetLedgerCodec.decode("1|2|3", budget))
        assertNull("a future format is not this format",
            BudgetLedgerCodec.decode("2|1|1|1|1", budget))
        assertNull(BudgetLedgerCodec.decode("1|x|1|1|1", budget))
        assertNull(BudgetLedgerCodec.decode("1|-1|1|1|1", budget))
    }

    @Test
    fun `concurrent pumpUp and pumpDown record and verdict calls lose zero bytes`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 50_000_000L, monthlyBytes = 100_000_000L))
        val ready = CountDownLatch(2)
        val start = CountDownLatch(1)
        val done = CountDownLatch(2)

        val up = thread(name = "test-pump-up") {
            ready.countDown()
            start.await(5, TimeUnit.SECONDS)
            for (i in 0 until 10_000) {
                assertTrue(ledger.verdict().isAllowed)
                ledger.record(1_200L)
            }
            done.countDown()
        }
        val down = thread(name = "test-pump-down") {
            ready.countDown()
            start.await(5, TimeUnit.SECONDS)
            for (i in 0 until 10_000) {
                ledger.record(1_200L)
            }
            done.countDown()
        }

        assertTrue(ready.await(5, TimeUnit.SECONDS))
        start.countDown()
        assertTrue(done.await(15, TimeUnit.SECONDS))
        up.join(5_000)
        down.join(5_000)

        assertEquals(24_000_000L, ledger.dayUsed)
        assertEquals(24_000_000L, ledger.monthUsed)
        assertTrue(ledger.verdict().isAllowed)
    }

    @Test
    fun `unlimited budget short-circuits verdict without blocking`() {
        val ledger = BudgetLedger(DataBudget.unlimited)
        ledger.record(10_000_000_000L)
        assertEquals(BudgetVerdict.Allowed, ledger.verdict())
        assertEquals(BudgetVerdict.Allowed, ledger.verdict(day.plusMonths(3)))
    }

    @Test
    fun `cached epoch-millisecond boundaries roll over cleanly at midnight and month end`() {
        val utc = ZoneOffset.UTC
        val aug31NoonMs = LocalDate.of(2026, 8, 31).atTime(12, 0).toInstant(utc).toEpochMilli()
        val aug31LateMs = LocalDate.of(2026, 8, 31).atTime(23, 59, 59).toInstant(utc).toEpochMilli()
        val sep1MidnightMs = LocalDate.of(2026, 9, 1).atStartOfDay(utc).toInstant().toEpochMilli()
        val sep2MidnightMs = LocalDate.of(2026, 9, 2).atStartOfDay(utc).toInstant().toEpochMilli()

        val ledger = BudgetLedger(
            DataBudget(dailyBytes = 2_000L, monthlyBytes = 3_000L),
            LocalDate.of(2026, 8, 31),
        )
        ledger.recordAt(1_000L, aug31NoonMs, utc)
        ledger.recordAt(1_000L, aug31LateMs, utc)
        assertEquals(2_000L, ledger.dayUsed)
        assertEquals(2_000L, ledger.monthUsed)
        assertTrue(ledger.verdictAt(aug31LateMs, utc) is BudgetVerdict.DailyExhausted)

        // Crossing into September 1 rolls over both day and month counters.
        assertEquals(BudgetVerdict.Allowed, ledger.verdictAt(sep1MidnightMs, utc))
        assertEquals(0L, ledger.dayUsed)
        assertEquals(0L, ledger.monthUsed)

        // Crossing from September 1 to September 2 rolls over day only, keeping month usage.
        ledger.recordAt(2_000L, sep1MidnightMs + 1_000L, utc)
        assertTrue(ledger.verdictAt(sep1MidnightMs + 2_000L, utc) is BudgetVerdict.DailyExhausted)
        assertEquals(BudgetVerdict.Allowed, ledger.verdictAt(sep2MidnightMs, utc))
        assertEquals(0L, ledger.dayUsed)
        assertEquals(2_000L, ledger.monthUsed)
    }

    @Test
    fun `a clock that is not set yet does not hand back a used limit`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 1 * MB, monthlyBytes = 5 * MB), day)
        ledger.record(5 * MB, day)

        assertFalse(ledger.verdict(LocalDate.of(1970, 1, 1)).isAllowed)
        assertFalse(ledger.verdict(day).isAllowed)
        assertEquals(5 * MB, ledger.dayUsed)
        assertEquals(5 * MB, ledger.monthUsed)
    }

    @Test
    fun `a step back keeps what was used and the next day counts again`() {
        val ledger = BudgetLedger(DataBudget(dailyBytes = 1 * MB), day)
        ledger.record(1 * MB, day)

        assertFalse(ledger.verdict(day.minusDays(1)).isAllowed)
        assertTrue(ledger.verdict(day).isAllowed)
    }

    @Test
    fun `a clock that ran years ahead does not keep a limit used up`() {
        val ahead = LocalDate.of(2099, 1, 1)
        val ledger = BudgetLedger(DataBudget(dailyBytes = 1 * MB, monthlyBytes = 1 * MB), ahead)
        ledger.record(1 * MB, ahead)

        assertFalse(ledger.verdict(day).isAllowed)
        assertTrue(ledger.verdict(day.plusMonths(1)).isAllowed)
    }

    companion object {
        private const val MB = 1_048_576L
    }
}
