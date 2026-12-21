package app.zippie.companion

import java.io.Closeable
import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.UnknownHostException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

private data class FakeNetwork(val id: String)

private class FakeSocket(val id: String) : Closeable {
    var closed = false
    var closeCount = 0

    override fun close() {
        closed = true
        closeCount += 1
    }
}

private class ScheduledRetry(
    val delayMs: Long,
    val action: () -> Unit,
) {
    var cancelled = false
    var executed = false
}

private class FakeRetryScheduler : CellularBindingController.RetryScheduler {
    val tasks = mutableListOf<ScheduledRetry>()

    val scheduledDelays: List<Long>
        get() = tasks.map { it.delayMs }

    fun activeTaskCount(): Int = tasks.count { !it.cancelled && !it.executed }

    override fun schedule(
        delayMs: Long,
        action: () -> Unit,
    ): CellularBindingController.Cancellable {
        val task = ScheduledRetry(delayMs, action)
        tasks.add(task)
        return CellularBindingController.Cancellable { task.cancelled = true }
    }

    fun runNext(): Boolean {
        val next = tasks.firstOrNull { !it.cancelled && !it.executed } ?: return false
        next.executed = true
        next.action()
        return true
    }
}

private class RecordingListener : CellularBindingController.Listener<FakeSocket> {
    var cellularReady = false
    var activeSocket: FakeSocket? = null
    var homeAddress: InetSocketAddress? = null
    var lastError: String? = null
    var bindFailureCount = 0
    var lostCount = 0
    var stoppedCount = 0
    var closeErrorCount = 0
    val reportedRetryDelays = mutableListOf<Long>()

    override fun onBound(socket: FakeSocket, homeAddress: InetSocketAddress) {
        this.activeSocket = socket
        this.homeAddress = homeAddress
        this.cellularReady = true
        this.lastError = null
    }

    override fun onBindFailed(error: IOException, nextRetryDelayMs: Long) {
        this.activeSocket = null
        this.homeAddress = null
        this.cellularReady = false
        this.lastError = error.message
        this.bindFailureCount += 1
        this.reportedRetryDelays.add(nextRetryDelayMs)
    }

    override fun onLost() {
        this.activeSocket = null
        this.homeAddress = null
        this.cellularReady = false
        this.lostCount += 1
    }

    override fun onStopped() {
        this.activeSocket = null
        this.homeAddress = null
        this.cellularReady = false
        this.stoppedCount += 1
    }

    override fun onCloseError(error: IOException) {
        this.closeErrorCount += 1
    }

    val stalledAfterMs = mutableListOf<Long>()

    override fun onStalled(waitedMs: Long) {
        this.stalledAfterMs.add(waitedMs)
    }
}

private class ControllerHarness(
    var bindAction: (FakeNetwork, FakeSocket) -> InetSocketAddress = { _, _ ->
        InetSocketAddress(InetAddress.getByName("198.51.100.10"), 51820)
    },
) {
    val scheduler = FakeRetryScheduler()
    val listener = RecordingListener()
    val createdSockets = mutableListOf<FakeSocket>()
    private var nextSocketId = 1

    val controller = CellularBindingController<FakeNetwork, FakeSocket>(
        openSocket = {
            val socket = FakeSocket("sock-${nextSocketId++}")
            createdSockets.add(socket)
            socket
        },
        bindAndResolve = { network, socket -> bindAction(network, socket) },
        scheduler = scheduler,
        listener = listener,
    )
}

class CellularBindingControllerTest {

    @Test
    fun makeBeforeBreakHandoverKeepsNewSocketOpenOnOldNetworkLoss() {
        val harness = ControllerHarness()
        val netA = FakeNetwork("cell-A")
        val netB = FakeNetwork("cell-B")

        harness.controller.onAvailable(netA)
        val socketA = harness.createdSockets[0]

        harness.controller.onAvailable(netB)
        val socketB = harness.createdSockets[1]

        harness.controller.onLost(netA)

        assertTrue(socketA.closed)
        assertFalse(socketB.closed)
        assertSame(socketB, harness.listener.activeSocket)
        assertSame(socketB, harness.controller.currentSocket)
        assertTrue(harness.listener.cellularReady)
        assertEquals(0, harness.listener.lostCount)
    }

    @Test
    fun duplicateOnAvailablePreservesHealthySocket() {
        val harness = ControllerHarness()
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)
        harness.controller.onAvailable(netA)

        assertEquals(1, harness.createdSockets.size)
        assertFalse(harness.createdSockets[0].closed)
        assertSame(harness.createdSockets[0], harness.listener.activeSocket)
        assertTrue(harness.listener.cellularReady)
    }

    @Test
    fun realCellularLossClosesActiveSocketAndClearsState() {
        val harness = ControllerHarness()
        val netB = FakeNetwork("cell-B")

        harness.controller.onAvailable(netB)
        val socketB = harness.createdSockets[0]

        harness.controller.onLost(netB)

        assertTrue(socketB.closed)
        assertNull(harness.listener.activeSocket)
        assertNull(harness.controller.currentSocket)
        assertNull(harness.listener.homeAddress)
        assertFalse(harness.listener.cellularReady)
        assertEquals(1, harness.listener.lostCount)
    }

    @Test
    fun dnsFailureClosesTemporarySocketAndSchedulesBoundedBackoff() {
        val harness = ControllerHarness { _, _ ->
            throw UnknownHostException("home.example.com")
        }
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)
        repeat(6) {
            assertTrue(harness.scheduler.runNext())
        }

        assertEquals(7, harness.createdSockets.size)
        assertTrue(harness.createdSockets.all { it.closed })
        assertFalse(harness.listener.cellularReady)
        assertNull(harness.listener.activeSocket)
        assertEquals(
            listOf(1_000L, 2_000L, 4_000L, 8_000L, 15_000L, 30_000L, 30_000L),
            harness.scheduler.scheduledDelays,
        )
    }

    @Test
    fun bindIoFailureClosesTemporarySocketAndSchedulesRetry() {
        val harness = ControllerHarness { _, _ ->
            throw IOException("bindSocket failed")
        }
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)

        assertEquals(1, harness.createdSockets.size)
        assertTrue(harness.createdSockets[0].closed)
        assertFalse(harness.listener.cellularReady)
        assertNull(harness.listener.activeSocket)
        assertEquals(1, harness.listener.bindFailureCount)
        assertEquals(listOf(1_000L), harness.scheduler.scheduledDelays)
    }

    @Test
    fun retryRecoveryBindsSocketAndResetsBackoffOnNextFailure() {
        var remainingFailures = 2
        val homeAddr = InetSocketAddress(InetAddress.getByName("203.0.113.20"), 51820)
        val harness = ControllerHarness { _, _ ->
            if (remainingFailures > 0) {
                remainingFailures -= 1
                throw UnknownHostException("transient dns")
            }
            homeAddr
        }
        val netA = FakeNetwork("cell-A")
        val netB = FakeNetwork("cell-B")

        harness.controller.onAvailable(netA)
        assertTrue(harness.scheduler.runNext())
        assertTrue(harness.scheduler.runNext())

        assertTrue(harness.listener.cellularReady)
        assertSame(harness.createdSockets[2], harness.listener.activeSocket)
        assertEquals(homeAddr, harness.listener.homeAddress)
        assertFalse(harness.createdSockets[2].closed)

        remainingFailures = 1
        harness.controller.onAvailable(netB)

        assertEquals(listOf(1_000L, 2_000L, 1_000L), harness.scheduler.scheduledDelays)
    }

    @Test
    fun onLostCancelsPendingRetry() {
        val harness = ControllerHarness { _, _ ->
            throw UnknownHostException("dns down")
        }
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)
        val scheduledTask = harness.scheduler.tasks.single()
        harness.controller.onLost(netA)

        assertTrue(scheduledTask.cancelled)
        assertEquals(0, harness.scheduler.activeTaskCount())
        scheduledTask.action()
        assertEquals(1, harness.createdSockets.size)
    }

    @Test
    fun handoverCancelsOldNetworkPendingRetry() {
        val netA = FakeNetwork("cell-A")
        val netB = FakeNetwork("cell-B")
        val homeAddr = InetSocketAddress(InetAddress.getByName("198.51.100.11"), 51820)
        val harness = ControllerHarness { network, _ ->
            if (network == netA) throw UnknownHostException("netA dns failed")
            homeAddr
        }

        harness.controller.onAvailable(netA)
        val retryForA = harness.scheduler.tasks.single()
        harness.controller.onAvailable(netB)

        assertTrue(retryForA.cancelled)
        assertEquals(0, harness.scheduler.activeTaskCount())
        assertTrue(harness.listener.cellularReady)
        assertSame(harness.createdSockets[1], harness.listener.activeSocket)
        assertFalse(harness.createdSockets[1].closed)
    }

    @Test
    fun failedHandoverBindReplacesTargetAndIgnoresLateOldNetworkLoss() {
        val netA = FakeNetwork("cell-A")
        val netB = FakeNetwork("cell-B")
        val homeAddr = InetSocketAddress(InetAddress.getByName("198.51.100.12"), 51820)
        var failNetB = true
        val harness = ControllerHarness { network, _ ->
            if (network == netB && failNetB) throw IOException("netB bind failed")
            homeAddr
        }

        harness.controller.onAvailable(netA)
        val socketA = harness.createdSockets[0]

        harness.controller.onAvailable(netB)
        val failedSocketB = harness.createdSockets[1]

        harness.controller.onLost(netA)

        assertTrue(socketA.closed)
        assertTrue(failedSocketB.closed)
        assertEquals(netB, harness.controller.currentNetwork)
        assertEquals(0, harness.listener.lostCount)
        assertEquals(1, harness.scheduler.activeTaskCount())

        failNetB = false
        assertTrue(harness.scheduler.runNext())

        val recoveredSocketB = harness.createdSockets[2]
        assertFalse(recoveredSocketB.closed)
        assertSame(recoveredSocketB, harness.listener.activeSocket)
        assertTrue(harness.listener.cellularReady)
    }

    @Test
    fun stopClosesSocketAndIgnoresLateCallbacks() {
        val harness = ControllerHarness()
        val netA = FakeNetwork("cell-A")
        val netB = FakeNetwork("cell-B")

        harness.controller.onAvailable(netA)
        val socketA = harness.createdSockets[0]

        harness.controller.stop()
        harness.controller.onAvailable(netB)
        harness.controller.onLost(netA)

        assertTrue(socketA.closed)
        assertNull(harness.listener.activeSocket)
        assertFalse(harness.listener.cellularReady)
        assertEquals(1, harness.listener.stoppedCount)
        assertEquals(0, harness.listener.lostCount)
        assertEquals(1, harness.createdSockets.size)
    }

    @Test
    fun stopCancelsPendingRetryAndIgnoresLateRetryExecution() {
        val harness = ControllerHarness { _, _ ->
            throw IOException("transient failure")
        }
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)
        val scheduledTask = harness.scheduler.tasks.single()

        harness.controller.stop()
        scheduledTask.action()

        assertTrue(scheduledTask.cancelled)
        assertEquals(0, harness.scheduler.activeTaskCount())
        assertEquals(1, harness.listener.stoppedCount)
        assertEquals(1, harness.createdSockets.size)
        assertFalse(harness.listener.cellularReady)
    }

    // ---- stall watchdog (zippie#603) ------------------------------------

    private val stall = CellularBindingController.DEFAULT_STALL_DELAYS_MS

    /** Runs the pending task scheduled with [delayMs], so a test can fire the
     *  watchdog without first draining bind retries scheduled beside it. */
    private fun FakeRetryScheduler.runPending(delayMs: Long) {
        val task = tasks.first { it.delayMs == delayMs && !it.cancelled && !it.executed }
        task.executed = true
        task.action()
    }

    @Test
    fun aRequestTheSystemNeverAnswersIsReportedAsStalledAndKeepsBeingReported() {
        val harness = ControllerHarness()

        harness.controller.watch()
        assertEquals(listOf(stall[0]), harness.scheduler.scheduledDelays)

        harness.scheduler.runPending(stall[0])
        harness.scheduler.runPending(stall[1])

        assertEquals(listOf(stall[0], stall[1]), harness.listener.stalledAfterMs)
        assertEquals(listOf(stall[0], stall[1], stall[2]), harness.scheduler.scheduledDelays)
        assertEquals(0, harness.createdSockets.size)
    }

    @Test
    fun withoutWatchNoWatchdogIsEverScheduled() {
        val harness = ControllerHarness()
        val netA = FakeNetwork("cell-A")

        harness.controller.onAvailable(netA)
        harness.controller.onLost(netA)

        assertEquals(0, harness.scheduler.activeTaskCount())
        assertTrue(harness.listener.stalledAfterMs.isEmpty())
    }

    @Test
    fun aBindCancelsTheWatchdog() {
        val harness = ControllerHarness()

        harness.controller.watch()
        harness.controller.onAvailable(FakeNetwork("cell-A"))

        assertTrue(harness.listener.cellularReady)
        assertEquals(0, harness.scheduler.activeTaskCount())
        assertTrue(harness.listener.stalledAfterMs.isEmpty())
    }

    @Test
    fun losingTheNetworkAfterABindArmsTheWatchdogAgainFromTheFirstDelay() {
        val harness = ControllerHarness()
        val netA = FakeNetwork("cell-A")

        harness.controller.watch()
        harness.scheduler.runPending(stall[0])
        harness.controller.onAvailable(netA)
        harness.controller.onLost(netA)
        harness.scheduler.runPending(stall[0])

        assertEquals(listOf(stall[0], stall[0]), harness.listener.stalledAfterMs)
    }

    @Test
    fun aBindThatFailsForeverIsStillReportedOnTheOriginalDeadline() {
        val harness = ControllerHarness { _, _ -> throw UnknownHostException("home.example.com") }

        harness.controller.watch()
        harness.controller.onAvailable(FakeNetwork("cell-A"))
        // Each failure must not push the stall deadline out.
        repeat(4) { harness.scheduler.runPending(harness.scheduler.tasks.last { !it.executed && it.delayMs < stall[0] }.delayMs) }

        assertEquals(1, harness.scheduler.tasks.count { it.delayMs == stall[0] })
        harness.scheduler.runPending(stall[0])
        assertEquals(listOf(stall[0]), harness.listener.stalledAfterMs)
    }

    @Test
    fun stopCancelsThePendingWatchdog() {
        val harness = ControllerHarness()

        harness.controller.watch()
        val watchdog = harness.scheduler.tasks.single()
        harness.controller.stop()
        watchdog.action()

        assertTrue(watchdog.cancelled)
        assertTrue(harness.listener.stalledAfterMs.isEmpty())
    }

    /**
     * The field case (zippie#603): an IPv6-only carrier with 464XLAT, where the
     * system never answers the first cellular request. On a build without the
     * watchdog the relay then sat in "cellular not ready" for hours. Here the
     * watchdog reports the stall, the owner re-requests (as RelayService does in
     * reRequestCellular), the system answers the new request, and the home host
     * resolves only to a NAT64-synthesised IPv6 address, so the relay binds.
     */
    @Test
    fun unansweredRequestOnIpv6OnlyNetworkIsReRequestedAndBindsToNat64Address() {
        // 192.0.2.10 under the well-known NAT64 prefix (documentation address).
        val nat64Home = InetAddress.getByName("64:ff9b::c000:20a")
        val harness = ControllerHarness(
            bindAction = { _, _ -> InetSocketAddress(nat64Home, 51820) },
        )
        val cellular = FakeNetwork("cell-ipv6-only")

        // The system has been asked and stays silent: nothing binds.
        harness.controller.watch()
        assertFalse(harness.listener.cellularReady)
        assertEquals(0, harness.createdSockets.size)

        // The watchdog fires; the owner makes the request again.
        harness.scheduler.runPending(stall[0])
        assertEquals(listOf(stall[0]), harness.listener.stalledAfterMs)
        assertFalse(harness.listener.cellularReady)

        // The fresh request is answered. The relay binds and can send.
        harness.controller.onAvailable(cellular)

        assertTrue(harness.listener.cellularReady)
        assertSame(harness.createdSockets.single(), harness.listener.activeSocket)
        assertEquals(InetSocketAddress(nat64Home, 51820), harness.listener.homeAddress)
        assertTrue(harness.listener.homeAddress!!.address is java.net.Inet6Address)
        // No watchdog is left pending once bound.
        assertEquals(0, harness.scheduler.activeTaskCount())
    }
}
