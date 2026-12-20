package app.zippie.companion

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import kotlin.concurrent.thread

/**
 * THE COLD-BOOT DEADLOCK (#168).
 *
 * Observed live 2026-08-14. The router and the Pixel powered on together, the
 * Pixel joined the router's wifi, and the app reported:
 *
 *     failed to connect to /192.0.2.7 (port 8787) from /192.0.0.4 (port 51358)
 *
 * `192.0.0.4` is the RFC 7335 address Android's clatd puts on the 464XLAT
 * interface for an IPv6-only carrier. The phone dialled the router's LAN address
 * THROUGH CELLULAR, because the router had no uplink yet, so Android had left the
 * wifi unvalidated, so the default network was cellular.
 *
 * Every step was individually correct and the whole was a deadlock: no console,
 * so no announce, so no leg, so no uplink for the router, so the wifi never
 * validated.
 *
 * These tests pin the routing decision - WHICH network each request leaves by -
 * because that is the whole of the bug. They do not need a device: the decision
 * is made in `WifiRoute`, and a fake one records what was asked of it.
 */
class WifiPinnedConsoleTest {

    /** A WifiRoute that records what it was asked to open, and can be absent. */
    private class FakeWifi(
        private val body: String = """{"legs":[]}""",
        private val present: Boolean = true,
        private val beforeResponse: () -> Unit = {},
        private val onDisconnect: () -> Unit = {},
    ) : WifiRoute {
        val opened = mutableListOf<String>()

        override fun open(url: String): HttpURLConnection? {
            opened += url
            return if (present) {
                FakeConnection(
                    url,
                    body,
                    beforeResponse = beforeResponse,
                    onDisconnect = onDisconnect,
                )
            } else {
                null
            }
        }
    }

    private class FakeConnection(
        url: String,
        private val body: String,
        private val code: Int = 200,
        private val beforeResponse: () -> Unit = {},
        private val onDisconnect: () -> Unit = {},
    ) : HttpURLConnection(URL(url)) {
        val written = ByteArrayOutputStream()
        override fun connect() {}
        override fun disconnect() {
            onDisconnect()
        }
        override fun usingProxy() = false
        override fun getResponseCode(): Int {
            beforeResponse()
            return code
        }
        override fun getInputStream(): InputStream = body.byteInputStream()
        override fun getOutputStream(): OutputStream = written
    }

    private fun local(url: String) = ConsoleCandidate(url, isLocal = true)
    private fun remote(url: String) = ConsoleCandidate(url, isLocal = false)

    @Test
    fun `managed LAN endpoint reaches the status client over wifi`() = runBlocking {
        val wifi = FakeWifi()
        val config = ManagedConfig.merge(
            RelayConfiguration(),
            mapOf(ManagedConfig.KEY_CONSOLE_LAN_HOST to " 10.99.42.17:9443 "), // leak-guard-allow: synthetic private endpoint for LAN validation
        )
        val (result, proximity) = BondStatusClient.probe(config.consoleCandidates, wifi = wifi)
        assertEquals(listOf("https://10.99.42.17:9443/api/status"), wifi.opened) // leak-guard-allow: synthetic private endpoint for LAN validation
        assertTrue(result is ConsoleResult.Ok)
        assertEquals(RouterProximity.LOCAL, proximity)
    }

    @Test
    fun `fresh install reports missing configuration without opening wifi`() = runBlocking {
        val wifi = FakeWifi()
        val candidates = RelayConfiguration().consoleCandidates
        assertTrue(candidates.isEmpty())
        val (result, proximity) = BondStatusClient.probe(candidates, wifi = wifi)
        assertEquals(ConsoleResult.Failed("no console address configured"), result)
        assertEquals(RouterProximity.UNREACHABLE, proximity)
        assertTrue(wifi.opened.isEmpty())
    }

    // ------------------------------------------------------- the reported bug

    @Test
    fun `the LAN console is dialled over wifi, not the default network`() = runBlocking {
        val wifi = FakeWifi()
        val (result, proximity) = BondStatusClient.probe(
            listOf(local("https://192.0.2.7:8787/api/status")),
            wifi = wifi,
        )

        assertEquals(
            "the LAN console was not dialled over wifi, so on a cold boot it " +
                "would leave via clat and never arrive",
            listOf("https://192.0.2.7:8787/api/status"),
            wifi.opened,
        )
        assertTrue("the console should have answered", result is ConsoleResult.Ok)
        assertEquals(RouterProximity.LOCAL, proximity)
    }

    @Test
    fun `the tailnet console is NOT forced over wifi`() = runBlocking {
        val wifi = FakeWifi()
        BondStatusClient.probe(
            listOf(remote("https://travel-router.example.ts.net/api/status")),
            wifi = wifi,
        )

        assertTrue(
            "the tailnet address was pinned to wifi, which would break the one " +
                "path that is supposed to work over cellular from anywhere: ${wifi.opened}",
            wifi.opened.isEmpty(),
        )
    }

    @Test
    fun `with both candidates only the local one is pinned`() = runBlocking {
        val wifi = FakeWifi()
        BondStatusClient.probe(
            listOf(
                local("https://192.0.2.7:8787/api/status"),
                remote("https://travel-router.example.ts.net/api/status"),
            ),
            wifi = wifi,
        )

        assertEquals(
            listOf("https://192.0.2.7:8787/api/status"),
            wifi.opened,
        )
    }

    @Test
    fun `no wifi network is reported, not quietly sent over cellular`() = runBlocking {
        val wifi = FakeWifi(present = false)
        val (result, proximity) = BondStatusClient.probe(
            listOf(local("https://192.0.2.7:8787/api/status")),
            wifi = wifi,
        )

        val failed = result as? ConsoleResult.Failed
        assertTrue("expected a failure, got $result", failed != null)
        assertTrue(
            "the message must name the missing wifi - it sends an operator " +
                "somewhere different from a router that did not answer: ${failed?.message}",
            failed!!.message.contains("no wifi network"),
        )
        assertEquals(RouterProximity.UNREACHABLE, proximity)
    }

    // ------------------------------------- the announce, which breaks the loop

    @Test
    fun `the announce is posted over wifi`() {
        val wifi = FakeWifi(body = """{"lease_s":45}""")
        val outcome = LegAnnouncer(HttpConsolePost(wifi)).announce(
            LegAnnouncer.Config(
                consoleHost = "192.0.2.7:8787",
                token = "tok",
                name = "pixel-6a-17d0",
                label = "Pixel 6a (Google Fi)",
                listenPort = 51999,
            ),
            "10.99.0.174",
        )

        assertEquals(
            "the announce did not go over wifi - this is the request that puts " +
                "the phone in the bond and gives the router its uplink",
            1,
            wifi.opened.size,
        )
        assertTrue(
            "announced to the wrong place: ${wifi.opened.first()}",
            wifi.opened.first().startsWith("https://192.0.2.7:8787"),
        )
        assertTrue("expected the announce to be accepted, got $outcome",
            outcome is LegAnnouncer.Outcome.Announced)
    }

    @Test
    fun `an announce with no wifi is unreachable rather than sent over cellular`() {
        val wifi = FakeWifi(present = false)
        val outcome = LegAnnouncer(HttpConsolePost(wifi)).announce(
            LegAnnouncer.Config(
                consoleHost = "192.0.2.7:8787",
                token = "tok",
                name = "pixel-6a-17d0",
                label = "Pixel 6a (Google Fi)",
                listenPort = 51999,
            ),
            "10.99.0.174",
        )

        val unreachable = outcome as? LegAnnouncer.Outcome.Unreachable
        assertTrue("expected Unreachable, got $outcome", unreachable != null)
        assertTrue(
            "the reason must name the missing wifi: ${unreachable?.reason}",
            unreachable!!.reason.contains("no wifi network"),
        )
    }

    @Test
    fun `an unpinned post still uses the default network, so the seam is real`() {
        // Guards the test doubles themselves: if HttpConsolePost ignored its
        // WifiRoute entirely, every assertion above would pass vacuously.
        val wifi = FakeWifi()
        HttpConsolePost(wifi).post("https://192.0.2.7:8787/api/legs", "tok", "{}", 500)
        assertFalse("the route was never consulted", wifi.opened.isEmpty())
    }

    // ----------------------------- cancelling stalled remote on local success

    private fun startSingleResponseServer(statusLine: String, body: String): Pair<ServerSocket, Thread> {
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val worker = thread(isDaemon = true) {
            try {
                server.accept().use { client ->
                    val reader = client.getInputStream().bufferedReader()
                    while (true) {
                        val line = reader.readLine()
                        if (line.isNullOrEmpty()) break
                    }
                    val payload = body.toByteArray()
                    val response = "$statusLine\r\n" +
                        "Content-Type: application/json\r\n" +
                        "Content-Length: ${payload.size}\r\n" +
                        "Connection: close\r\n\r\n"
                    client.getOutputStream().apply {
                        write(response.toByteArray())
                        write(payload)
                        flush()
                    }
                }
            } catch (_: java.io.IOException) {
                // Server socket closed during test teardown.
            }
        }
        return server to worker
    }

    @Test
    fun `local success cancels a stalled remote probe without waiting for remoteTimeoutMs`() = runBlocking {
        val remoteTimeoutMs = 4_000
        val accepted = CountDownLatch(1)
        var acceptedSocket: Socket? = null
        ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { stalledServer ->
            val acceptor = thread(isDaemon = true) {
                try {
                    acceptedSocket = stalledServer.accept()
                    accepted.countDown()
                } catch (_: java.io.IOException) {
                    // Server socket closed during test teardown.
                }
            }
            try {
                val wifi = FakeWifi(beforeResponse = {
                    accepted.await(500, TimeUnit.MILLISECONDS)
                })
                val startNs = System.nanoTime()
                val (result, proximity) = BondStatusClient.probe(
                    listOf(
                        local("http://192.0.2.1:8787/api/status"),
                        remote("http://127.0.0.1:${stalledServer.localPort}/api/status"),
                    ),
                    localTimeoutMs = 1_500,
                    remoteTimeoutMs = remoteTimeoutMs,
                    wifi = wifi,
                )
                val elapsedMs = (System.nanoTime() - startNs) / 1_000_000

                assertTrue("expected local Ok, got $result", result is ConsoleResult.Ok)
                assertTrue("expected fromLocal = true", (result as ConsoleResult.Ok).fromLocal)
                assertEquals(RouterProximity.LOCAL, proximity)
                val maxElapsedMs = remoteTimeoutMs.toLong() / 2
                assertTrue(
                    "probe waited ${elapsedMs}ms for stalled remote (expected < ${maxElapsedMs}ms, remoteTimeoutMs=$remoteTimeoutMs)",
                    elapsedMs < maxElapsedMs,
                )
            } finally {
                acceptedSocket?.close()
                stalledServer.close()
                acceptor.join(1_000)
            }
        }
    }

    @Test
    fun `remote fallback returns REMOTE when local fails`() = runBlocking {
        val (server, worker) = startSingleResponseServer("HTTP/1.1 200 OK", """{"legs":[]}""")
        try {
            val wifi = FakeWifi(present = false)
            val (result, proximity) = BondStatusClient.probe(
                listOf(
                    local("http://192.0.2.1:8787/api/status"),
                    remote("http://127.0.0.1:${server.localPort}/api/status"),
                ),
                localTimeoutMs = 1_500,
                remoteTimeoutMs = 4_000,
                wifi = wifi,
            )

            assertTrue("expected remote Ok, got $result", result is ConsoleResult.Ok)
            assertFalse("expected fromLocal = false", (result as ConsoleResult.Ok).fromLocal)
            assertEquals(RouterProximity.REMOTE, proximity)
        } finally {
            server.close()
            worker.join(1_000)
        }
    }

    @Test
    fun `local failure is reported first when both local and remote fail`() = runBlocking {
        val (server, worker) = startSingleResponseServer("HTTP/1.1 503 Service Unavailable", "")
        try {
            val wifi = FakeWifi(present = false)
            val (result, proximity) = BondStatusClient.probe(
                listOf(
                    local("http://192.0.2.1:8787/api/status"),
                    remote("http://127.0.0.1:${server.localPort}/api/status"),
                ),
                localTimeoutMs = 1_500,
                remoteTimeoutMs = 4_000,
                wifi = wifi,
            )

            val failed = result as? ConsoleResult.Failed
            assertTrue("expected failure, got $result", failed != null)
            assertEquals(RouterProximity.UNREACHABLE, proximity)
            assertTrue(
                "expected local wifi failure to take precedence over remote HTTP 503, got: ${failed?.message}",
                failed!!.message.contains("no wifi network"),
            )
        } finally {
            server.close()
            worker.join(1_000)
        }
    }

    @Test
    fun `disconnect failure during probe cancellation is surfaced without stalling or crashing`() = runBlocking {
        val timeoutMs = 4_000
        val inFlight = CountDownLatch(1)
        val release = CountDownLatch(1)
        val failureLogged = CountDownLatch(1)
        val captured = AtomicReference<Pair<String, Throwable>?>(null)
        val previousHandler = BondStatusClient.onBackgroundFailure
        BondStatusClient.onBackgroundFailure = { message, error ->
            captured.set(message to error)
            failureLogged.countDown()
        }
        try {
            val wifi = FakeWifi(
                beforeResponse = {
                    inFlight.countDown()
                    release.await(5_000, TimeUnit.MILLISECONDS)
                },
                onDisconnect = {
                    release.countDown()
                    throw SecurityException("disconnect denied")
                },
            )
            val fetchJob = launch(Dispatchers.Default) {
                BondStatusClient.fetch(
                    url = "http://192.0.2.1:8787/api/status",
                    timeoutMs = timeoutMs,
                    wifi = wifi,
                )
            }
            assertTrue("fetch did not reach getResponseCode", inFlight.await(1_000, TimeUnit.MILLISECONDS))

            val startNs = System.nanoTime()
            fetchJob.cancelAndJoin()
            val elapsedMs = (System.nanoTime() - startNs) / 1_000_000

            val maxElapsedMs = timeoutMs.toLong() / 2
            assertTrue("expected fetchJob to be cancelled", fetchJob.isCancelled)
            assertTrue(
                "cancellation waited ${elapsedMs}ms (expected < ${maxElapsedMs}ms)",
                elapsedMs < maxElapsedMs,
            )
            assertTrue(
                "expected disconnect failure to be surfaced via onBackgroundFailure",
                failureLogged.await(1_000, TimeUnit.MILLISECONDS),
            )
            val (message, error) = captured.get()!!
            assertTrue("expected disconnect context in message, got: $message", message.contains("disconnect"))
            assertTrue("expected SecurityException, got: $error", error is SecurityException)
            assertEquals("disconnect denied", error.message)
        } finally {
            release.countDown()
            BondStatusClient.onBackgroundFailure = previousHandler
        }
    }
}
