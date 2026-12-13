package app.zippie.companion

import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import kotlin.concurrent.thread
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CellularSocketGateTest {

    @Test
    fun `awaitSocket blocks while unbound and wakes immediately when socket is set`() {
        val gate = CellularSocketGate<String>()
        val started = CountDownLatch(1)
        val finished = CountDownLatch(1)
        val received = AtomicReference<String?>(null)

        val waiter = thread(name = "test-cell-waiter") {
            started.countDown()
            received.set(gate.awaitSocket())
            finished.countDown()
        }

        assertTrue(started.await(2, TimeUnit.SECONDS))
        awaitWaitingState(waiter)
        assertEquals(Thread.State.WAITING, waiter.state)

        gate.set("cell-socket-1")

        assertTrue("waiter must wake promptly on set()", finished.await(2, TimeUnit.SECONDS))
        assertEquals("cell-socket-1", received.get())
    }

    @Test
    fun `awaitSocket wakes immediately and returns null when stopped`() {
        val gate = CellularSocketGate<String>()
        val started = CountDownLatch(1)
        val finished = CountDownLatch(1)
        val received = AtomicReference<String?>("sentinel")

        val waiter = thread(name = "test-cell-stop-waiter") {
            started.countDown()
            received.set(gate.awaitSocket())
            finished.countDown()
        }

        assertTrue(started.await(2, TimeUnit.SECONDS))
        awaitWaitingState(waiter)
        assertEquals(Thread.State.WAITING, waiter.state)

        gate.stop()

        assertTrue("waiter must wake promptly on stop()", finished.await(2, TimeUnit.SECONDS))
        assertNull(received.get())
    }

    @Test
    fun `awaitSocket returns immediately on fast path when socket is already bound`() {
        val gate = CellularSocketGate<String>()
        gate.set("bound-socket")

        assertEquals("bound-socket", gate.socket)
        assertEquals("bound-socket", gate.awaitSocket())
    }

    @Test
    fun `clearing socket blocks again until replacement binds`() {
        val gate = CellularSocketGate<String>()
        gate.set("old-socket")
        gate.set(null)
        assertNull(gate.socket)

        val finished = CountDownLatch(1)
        val received = AtomicReference<String?>(null)
        val waiter = thread(name = "test-cell-rebind-waiter") {
            received.set(gate.awaitSocket())
            finished.countDown()
        }

        awaitWaitingState(waiter)
        gate.set("new-socket")

        assertTrue(finished.await(2, TimeUnit.SECONDS))
        assertEquals("new-socket", received.get())
    }

    private fun awaitWaitingState(worker: Thread) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(2)
        while (worker.state != Thread.State.WAITING && System.nanoTime() < deadline) {
            Thread.sleep(5)
        }
    }
}
