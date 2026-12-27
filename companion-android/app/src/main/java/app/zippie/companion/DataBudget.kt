package app.zippie.companion

import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.util.concurrent.atomic.AtomicLong

/**
 * A hard ceiling on how much cellular the relay may spend.
 *
 * WHY THIS EXISTS. The relay holds a cellular socket open in a foreground
 * service, so it keeps forwarding with the screen off and the phone in a
 * pocket. Nobody is watching, and the person paying for the plan is often not
 * the person who started it - two Pixels are going into this bond and one of
 * them is not the operator's.
 *
 * A BUDGET THAT ONLY WARNS IS NOT A BUDGET. Exceeding it stops the bytes. The
 * alternative - carry on and show a badge - is the behaviour that produces a
 * surprise bill.
 */
data class DataBudget(
    /** Bytes per calendar day. Zero means unlimited, which is the correct
     *  default for a feature nobody has configured: inventing a cap would
     *  silently throttle a working relay. */
    val dailyBytes: Long = 0,
    /** Bytes per calendar month. Zero means unlimited. */
    val monthlyBytes: Long = 0,
) {
    val isConfigured: Boolean get() = dailyBytes > 0 || monthlyBytes > 0

    companion object {
        val unlimited = DataBudget()
    }
}

/** What the relay is allowed to do right now. */
sealed class BudgetVerdict {
    object Allowed : BudgetVerdict()
    data class DailyExhausted(val used: Long, val limit: Long) : BudgetVerdict()
    data class MonthlyExhausted(val used: Long, val limit: Long) : BudgetVerdict()

    val isAllowed: Boolean get() = this is Allowed

    /** Said in plain words, because "relay stopped" with no reason is
     *  indistinguishable from a crash. */
    val reason: String?
        get() = when (this) {
            is Allowed -> null
            is DailyExhausted ->
                "Daily data cap reached (${mb(used)} of ${mb(limit)}). Relaying resumes tomorrow."
            is MonthlyExhausted ->
                "Monthly data cap reached (${mb(used)} of ${mb(limit)}). Relaying resumes next month."
        }

    private fun mb(b: Long): String = "${b / 1_048_576} MB"
}

/**
 * Counts relayed bytes against the budget and rolls the counters over.
 *
 * Counts BOTH directions. A relay that only counted upstream would leave the
 * download half of a bonded session unmetered, which on a phone is the larger
 * half - the carrier bills for it either way.
 *
 * Synchronised because the two forwarding threads (up and down) both record
 * into it, and a lost increment is a byte that was spent and not counted.
 */
class BudgetLedger private constructor(
    @Volatile var budget: DataBudget,
    dayUsed: Long,
    monthUsed: Long,
    dayStamp: Int,
    monthStamp: Int,
    dayStartMs: Long,
    nextDayBoundaryMs: Long,
    monthStartMs: Long,
    nextMonthBoundaryMs: Long,
    cachedZone: ZoneId?,
) {
    private val dayUsedAtomic = AtomicLong(dayUsed)
    private val monthUsedAtomic = AtomicLong(monthUsed)

    val dayUsed: Long
        get() = dayUsedAtomic.get()

    val monthUsed: Long
        get() = monthUsedAtomic.get()

    /**
     * Which day and month the counters belong to, as a comparable stamp rather
     * than a timer. A timer would have to survive the process being killed,
     * which on a phone it will not; a date comparison survives anything.
     */
    @Volatile
    var dayStamp: Int = dayStamp
        private set

    @Volatile
    var monthStamp: Int = monthStamp
        private set

    @Volatile
    private var dayStartMs: Long = dayStartMs

    @Volatile
    private var nextDayBoundaryMs: Long = nextDayBoundaryMs

    @Volatile
    private var monthStartMs: Long = monthStartMs

    @Volatile
    private var nextMonthBoundaryMs: Long = nextMonthBoundaryMs

    @Volatile
    private var cachedZone: ZoneId? = cachedZone

    constructor(budget: DataBudget = DataBudget.unlimited, today: LocalDate = LocalDate.now()) :
        this(
            budget = budget,
            dayUsed = 0L,
            monthUsed = 0L,
            dayStamp = dayIndex(today),
            monthStamp = monthIndex(today),
            dayStartMs = dayStartMillis(today, ZoneId.systemDefault()),
            nextDayBoundaryMs = dayStartMillis(today.plusDays(1), ZoneId.systemDefault()),
            monthStartMs = dayStartMillis(today.withDayOfMonth(1), ZoneId.systemDefault()),
            nextMonthBoundaryMs = dayStartMillis(today.withDayOfMonth(1).plusMonths(1), ZoneId.systemDefault()),
            cachedZone = ZoneId.systemDefault(),
        )

    private fun isWithinCachedBounds(nowMs: Long, zone: ZoneId): Boolean =
        cachedZone == zone &&
            nowMs >= dayStartMs && nowMs < nextDayBoundaryMs &&
            nowMs >= monthStartMs && nowMs < nextMonthBoundaryMs

    @Synchronized
    private fun rolloverAtLocked(nowMs: Long, zone: ZoneId) {
        if (isWithinCachedBounds(nowMs, zone)) return
        val today = Instant.ofEpochMilli(nowMs).atZone(zone).toLocalDate()
        applyRolloverLocked(today, zone)
    }

    private fun applyRolloverLocked(today: LocalDate, zone: ZoneId) {
        val d = dayIndex(today)
        val m = monthIndex(today)
        // A clock nobody has set yet, right after a start, says nothing.
        if (d < CLOCK_IS_SET_FROM) return
        // Only a later day or month starts at zero. A step back, by a journey
        // west or a corrected clock, keeps what was used: the stamp follows,
        // so the next midnight counts again.
        if (d > dayStamp) dayUsedAtomic.set(0L)
        if (m > monthStamp) monthUsedAtomic.set(0L)
        dayStamp = d
        monthStamp = m
        dayStartMs = dayStartMillis(today, zone)
        nextDayBoundaryMs = dayStartMillis(today.plusDays(1), zone)
        monthStartMs = dayStartMillis(today.withDayOfMonth(1), zone)
        nextMonthBoundaryMs = dayStartMillis(today.withDayOfMonth(1).plusMonths(1), zone)
        cachedZone = zone
    }

    /** Rolls the day and month counters if the calendar has moved on.
     *  Lock-free when within the cached day/month epoch-ms window. */
    fun rollover() {
        val nowMs = System.currentTimeMillis()
        val zone = ZoneId.systemDefault()
        if (!isWithinCachedBounds(nowMs, zone)) {
            rolloverAtLocked(nowMs, zone)
        }
    }

    /** Explicit-date rollover overload for deterministic tests and callers. */
    @Synchronized
    fun rollover(today: LocalDate) {
        applyRolloverLocked(today, ZoneId.systemDefault())
    }

    fun record(bytes: Long) {
        recordAt(bytes, System.currentTimeMillis(), ZoneId.systemDefault())
    }

    internal fun recordAt(bytes: Long, nowMs: Long, zone: ZoneId = ZoneId.systemDefault()) {
        if (bytes <= 0L) return
        if (!isWithinCachedBounds(nowMs, zone)) {
            rolloverAtLocked(nowMs, zone)
        }
        saturatingAddAtomic(dayUsedAtomic, bytes)
        saturatingAddAtomic(monthUsedAtomic, bytes)
    }

    @Synchronized
    fun record(bytes: Long, today: LocalDate) {
        if (bytes <= 0L) return
        applyRolloverLocked(today, ZoneId.systemDefault())
        saturatingAddAtomic(dayUsedAtomic, bytes)
        saturatingAddAtomic(monthUsedAtomic, bytes)
    }

    fun verdict(): BudgetVerdict {
        val currentBudget = budget
        if (!currentBudget.isConfigured) return BudgetVerdict.Allowed
        return verdictAt(System.currentTimeMillis(), ZoneId.systemDefault())
    }

    internal fun verdictAt(nowMs: Long, zone: ZoneId = ZoneId.systemDefault()): BudgetVerdict {
        val currentBudget = budget
        if (!currentBudget.isConfigured) return BudgetVerdict.Allowed
        if (!isWithinCachedBounds(nowMs, zone)) {
            rolloverAtLocked(nowMs, zone)
        }
        return evaluateCounters(currentBudget)
    }

    @Synchronized
    fun verdict(today: LocalDate): BudgetVerdict {
        val currentBudget = budget
        if (!currentBudget.isConfigured) return BudgetVerdict.Allowed
        applyRolloverLocked(today, ZoneId.systemDefault())
        return evaluateCounters(currentBudget)
    }

    private fun evaluateCounters(currentBudget: DataBudget): BudgetVerdict {
        val currentMonth = monthUsedAtomic.get()
        if (currentBudget.monthlyBytes > 0L && currentMonth >= currentBudget.monthlyBytes) {
            return BudgetVerdict.MonthlyExhausted(currentMonth, currentBudget.monthlyBytes)
        }
        val currentDay = dayUsedAtomic.get()
        if (currentBudget.dailyBytes > 0L && currentDay >= currentBudget.dailyBytes) {
            return BudgetVerdict.DailyExhausted(currentDay, currentBudget.dailyBytes)
        }
        return BudgetVerdict.Allowed
    }

    companion object {
        /** Restores counters that outlived the process. Separate from the public
         *  constructor so a restore can never be mistaken for a fresh start:
         *  starting fresh is exactly how a cap gets silently reset. */
        fun restore(
            budget: DataBudget,
            dayUsed: Long,
            monthUsed: Long,
            dayStamp: Int,
            monthStamp: Int,
        ) = BudgetLedger(
            budget = budget,
            dayUsed = dayUsed,
            monthUsed = monthUsed,
            dayStamp = dayStamp,
            monthStamp = monthStamp,
            dayStartMs = 0L,
            nextDayBoundaryMs = 0L,
            monthStartMs = 0L,
            nextMonthBoundaryMs = 0L,
            cachedZone = null,
        )

        fun dayIndex(d: LocalDate): Int = d.toEpochDay().toInt()

        /** No phone ran this app before that day, so an earlier one is a clock
         *  that is not set. */
        private val CLOCK_IS_SET_FROM = dayIndex(LocalDate.of(2026, 1, 1))

        fun monthIndex(d: LocalDate): Int = d.year * 12 + d.monthValue

        private fun dayStartMillis(d: LocalDate, zone: ZoneId): Long =
            d.atStartOfDay(zone).toInstant().toEpochMilli()

        /**
         * Saturating rather than wrapping. Wrapping past Long.MAX_VALUE would
         * hand back a small - or negative - "used" figure, and that is the one
         * arithmetic outcome that silently disables the cap.
         */
        private fun saturatingAdd(a: Long, b: Long): Long {
            val sum = a + b
            return if (sum < a) Long.MAX_VALUE else sum
        }

        private fun saturatingAddAtomic(target: AtomicLong, delta: Long): Long {
            while (true) {
                val current = target.get()
                val next = saturatingAdd(current, delta)
                if (target.compareAndSet(current, next)) return next
            }
        }
    }
}

/**
 * The ledger as a single string, for SharedPreferences.
 *
 * Counters must outlive the process or the cap resets every time Android
 * reclaims the app, which turns a monthly budget into a per-launch one. The
 * leading version field exists so that a future format change is REJECTED
 * rather than parsed as counters - a misread field here reads as "nothing spent
 * yet", the failure that costs money.
 */
object BudgetLedgerCodec {
    private const val VERSION = 1

    fun encode(ledger: BudgetLedger): String =
        listOf(VERSION, ledger.dayUsed, ledger.monthUsed, ledger.dayStamp, ledger.monthStamp)
            .joinToString("|")

    /** Null when the string is absent, truncated, from another version, or not
     *  numeric. The caller starts a fresh ledger, which is the only honest
     *  answer when the record cannot be read. */
    fun decode(raw: String?, budget: DataBudget): BudgetLedger? {
        if (raw.isNullOrBlank()) return null
        val parts = raw.split("|")
        if (parts.size != 5) return null
        if (parts[0].toIntOrNull() != VERSION) return null
        val dayUsed = parts[1].toLongOrNull() ?: return null
        val monthUsed = parts[2].toLongOrNull() ?: return null
        val dayStamp = parts[3].toIntOrNull() ?: return null
        val monthStamp = parts[4].toIntOrNull() ?: return null
        if (dayUsed < 0 || monthUsed < 0) return null
        return BudgetLedger.restore(budget, dayUsed, monthUsed, dayStamp, monthStamp)
    }
}

/**
 * The fields of [BudgetLedger] whose changes require persisting to storage.
 */
internal data class LedgerSnapshot(
    val dayUsed: Long,
    val monthUsed: Long,
    val budgetExhausted: Boolean,
)

/**
 * Dirty-check gate for [RelayService.saveLedger] so idle 30-second ticks skip
 * redundant `SharedPreferences.apply()` writes when counters and exhaustion
 * state have not changed.
 */
internal class LedgerSaveGate {
    private var lastPersisted: LedgerSnapshot? = null

    @Synchronized
    fun seed(snapshot: LedgerSnapshot) {
        lastPersisted = snapshot
    }

    @Synchronized
    fun shouldPersist(current: LedgerSnapshot): Boolean =
        current != lastPersisted

    @Synchronized
    fun markPersisted(snapshot: LedgerSnapshot) {
        lastPersisted = snapshot
    }

    @Synchronized
    fun reset() {
        lastPersisted = null
    }
}

