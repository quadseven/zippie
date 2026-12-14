package app.zippie.companion

import java.io.Closeable
import java.io.IOException
import java.net.InetSocketAddress

/**
 * Owns cellular network identity, socket lifecycle, and bounded retry scheduling
 * for [RelayService].
 *
 * Pure Kotlin with no Android imports so make-before-break handovers, bind/DNS
 * failures, backoff retries, and shutdown races can be verified in plain JUnit 4.
 *
 * Blocking socket creation, binding, and DNS resolution run outside [lock] so
 * [stop] on the main thread never blocks waiting for a stalled DNS lookup. A
 * monotonic [generation] counter ensures any stale bind attempt that finishes
 * after a handover, loss, or stop closes its socket without touching state.
 *
 * THE STALL WATCHDOG (zippie#603). Every retry above hangs off a callback: a
 * bind is attempted when the system reports a network, and retried when that
 * attempt fails. If the system never reports one, nothing runs at all. That
 * was seen live: a phone on validated LTE, joined to the router's wifi,
 * announced itself for minutes while dropping every frame as "cellular not
 * ready", with no bind and no bind failure logged, until the app restarted.
 * Once [watch] has been called, the controller reports [Listener.onStalled]
 * whenever it has gone a stall delay without a bound socket, so the owner can
 * ask the system for the network again. It keeps reporting, at growing
 * intervals, until a socket binds or [stop] is called.
 */
internal class CellularBindingController<N : Any, S : Closeable>(
    private val openSocket: () -> S,
    private val bindAndResolve: (N, S) -> InetSocketAddress,
    private val scheduler: RetryScheduler,
    private val listener: Listener<S>,
    private val backoffDelaysMs: List<Long> = DEFAULT_BACKOFF_DELAYS_MS,
    private val stallDelaysMs: List<Long> = DEFAULT_STALL_DELAYS_MS,
) {
    fun interface Cancellable {
        fun cancel()
    }

    fun interface RetryScheduler {
        fun schedule(delayMs: Long, action: () -> Unit): Cancellable
    }

    interface Listener<S : Closeable> {
        fun onBound(socket: S, homeAddress: InetSocketAddress)
        fun onBindFailed(error: IOException, nextRetryDelayMs: Long)
        fun onLost()
        fun onStopped()
        fun onCloseError(error: IOException)

        /** No socket has bound for [waitedMs]. The owner should ask the system
         *  for the cellular network again, because the request it made may
         *  never be answered. Called outside the controller's lock. */
        fun onStalled(waitedMs: Long)
    }

    companion object {
        val DEFAULT_BACKOFF_DELAYS_MS: List<Long> = listOf(
            1_000L,
            2_000L,
            4_000L,
            8_000L,
            15_000L,
            30_000L,
        )

        /** The first delay is longer than the bind backoff's first five steps
         *  together, so a bind that is failing and retrying gets those retries
         *  before the network is requested again. */
        val DEFAULT_STALL_DELAYS_MS: List<Long> = listOf(
            45_000L,
            90_000L,
            180_000L,
            300_000L,
        )
    }

    private val lock = Any()
    private var activeNetwork: N? = null
    private var activeSocket: S? = null
    private var pendingRetry: Cancellable? = null
    private var retryAttempt = 0
    private var generation = 0L
    private var stopped = false
    private var watching = false
    private var watchdog: Cancellable? = null
    private var stallCount = 0

    init {
        require(backoffDelaysMs.isNotEmpty()) { "backoffDelaysMs must not be empty" }
        require(stallDelaysMs.isNotEmpty()) { "stallDelaysMs must not be empty" }
    }

    /**
     * Start the stall watchdog. Called once the owner has asked the system for
     * the network. Until then no watchdog runs, so a controller used without
     * one behaves exactly as before.
     */
    fun watch() {
        synchronized(lock) {
            if (stopped) return
            watching = true
            if (activeSocket == null) armWatchdogLocked()
        }
    }

    val currentNetwork: N?
        get() = synchronized(lock) { activeNetwork }

    val currentSocket: S?
        get() = synchronized(lock) { activeSocket }

    fun onAvailable(network: N) {
        val attemptGen = synchronized(lock) {
            if (stopped) return
            if (network == activeNetwork && activeSocket != null) return
            cancelRetryLocked()
            activeNetwork = network
            retryAttempt = 0
            generation += 1L
            generation
        }
        attemptBind(network, attemptGen)
    }

    fun onLost(network: N) {
        val previous = synchronized(lock) {
            if (stopped || network != activeNetwork) return
            activeNetwork = null
            retryAttempt = 0
            generation += 1L
            cancelRetryLocked()
            val old = activeSocket
            activeSocket = null
            listener.onLost()
            if (watching) armWatchdogLocked()
            old
        }
        closeQuietly(previous)
    }

    fun stop() {
        val previous = synchronized(lock) {
            if (stopped) return
            stopped = true
            activeNetwork = null
            retryAttempt = 0
            generation += 1L
            cancelRetryLocked()
            cancelWatchdogLocked()
            val old = activeSocket
            activeSocket = null
            listener.onStopped()
            old
        }
        closeQuietly(previous)
    }

    private fun attemptBind(network: N, attemptGen: Long) {
        val socket = try {
            openSocket()
        } catch (e: IOException) {
            handleBindFailure(network, attemptGen, e)
            return
        }
        val address = try {
            bindAndResolve(network, socket)
        } catch (e: IOException) {
            closeQuietly(socket)
            handleBindFailure(network, attemptGen, e)
            return
        }
        handleBindSuccess(network, attemptGen, socket, address)
    }

    private fun handleBindSuccess(
        network: N,
        attemptGen: Long,
        socket: S,
        address: InetSocketAddress,
    ) {
        val socketToClose = synchronized(lock) {
            if (isStaleLocked(network, attemptGen)) {
                socket
            } else {
                val previous = activeSocket
                activeSocket = socket
                retryAttempt = 0
                cancelWatchdogLocked()
                stallCount = 0
                listener.onBound(socket, address)
                previous
            }
        }
        closeQuietly(socketToClose)
    }

    private fun handleBindFailure(network: N, attemptGen: Long, error: IOException) {
        val previous = synchronized(lock) {
            if (isStaleLocked(network, attemptGen)) return
            val old = activeSocket
            activeSocket = null
            val delayMs = nextBackoffDelayMs()
            retryAttempt += 1
            scheduleRetryLocked(network, attemptGen, delayMs)
            if (watching) armWatchdogLocked()
            listener.onBindFailed(error, delayMs)
            old
        }
        closeQuietly(previous)
    }

    private fun scheduleRetryLocked(network: N, attemptGen: Long, delayMs: Long) {
        cancelRetryLocked()
        pendingRetry = scheduler.schedule(delayMs) {
            runScheduledRetry(network, attemptGen)
        }
    }

    private fun runScheduledRetry(network: N, attemptGen: Long) {
        val shouldRun = synchronized(lock) {
            if (isStaleLocked(network, attemptGen)) {
                false
            } else {
                pendingRetry = null
                true
            }
        }
        if (shouldRun) {
            attemptBind(network, attemptGen)
        }
    }

    private fun isStaleLocked(network: N, attemptGen: Long): Boolean =
        stopped || generation != attemptGen || activeNetwork != network

    private fun nextBackoffDelayMs(): Long =
        backoffDelaysMs[retryAttempt.coerceAtMost(backoffDelaysMs.lastIndex)]

    /** Arms the watchdog unless one is already pending. Re-arming would push
     *  the deadline out on every failure, and a bind that failed forever would
     *  then never be reported as stalled. */
    private fun armWatchdogLocked() {
        if (watchdog != null) return
        val delayMs = stallDelaysMs[stallCount.coerceAtMost(stallDelaysMs.lastIndex)]
        watchdog = scheduler.schedule(delayMs) { onWatchdog(delayMs) }
    }

    private fun onWatchdog(waitedMs: Long) {
        val stalled = synchronized(lock) {
            watchdog = null
            if (stopped || activeSocket != null) {
                false
            } else {
                stallCount += 1
                armWatchdogLocked()
                true
            }
        }
        if (stalled) listener.onStalled(waitedMs)
    }

    private fun cancelWatchdogLocked() {
        watchdog?.cancel()
        watchdog = null
    }

    private fun cancelRetryLocked() {
        pendingRetry?.cancel()
        pendingRetry = null
    }

    private fun closeQuietly(socket: S?) {
        if (socket == null) return
        try {
            socket.close()
        } catch (e: IOException) {
            listener.onCloseError(e)
        }
    }
}
