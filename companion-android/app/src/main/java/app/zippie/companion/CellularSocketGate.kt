package app.zippie.companion

import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Condition-signaled holder for the active cellular socket.
 *
 * Replaces `Thread.sleep(200)` polling in [RelayService.pumpDown] so a phone
 * waiting for cellular coverage performs zero CPU wakeups while offline and
 * wakes immediately when a socket binds or the relay stops.
 *
 * The hot path ([socket] and [awaitSocket] while bound) reads a `@Volatile`
 * reference without acquiring [lock], so active packet forwarding has no lock
 * contention.
 */
internal class CellularSocketGate<T : Any> {
    private val lock = ReentrantLock()
    private val ready = lock.newCondition()

    @Volatile private var current: T? = null
    @Volatile private var stopped: Boolean = false

    val socket: T?
        get() = current

    /**
     * Returns the current socket immediately when bound, blocks until a socket
     * is set when unbound, or returns null if stopped or interrupted.
     */
    fun awaitSocket(): T? {
        if (stopped) return null
        current?.let { return it }
        lock.withLock {
            while (!stopped && current == null) {
                try {
                    ready.await()
                } catch (e: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return null
                }
            }
            return if (stopped) null else current
        }
    }

    /** Updates the bound socket and wakes any thread waiting in [awaitSocket]. */
    fun set(socket: T?) {
        lock.withLock {
            current = socket
            if (socket != null) {
                ready.signalAll()
            }
        }
    }

    /** Marks the gate stopped, clears the socket, and wakes any waiter. */
    fun stop() {
        lock.withLock {
            stopped = true
            current = null
            ready.signalAll()
        }
    }

    /** Resets the gate for a fresh relay lifecycle. */
    fun reset() {
        lock.withLock {
            stopped = false
            current = null
        }
    }
}
