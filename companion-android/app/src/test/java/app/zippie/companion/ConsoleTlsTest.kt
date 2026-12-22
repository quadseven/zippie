package app.zippie.companion

import java.io.IOException
import java.io.File
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.SocketException
import java.net.URL
import java.security.KeyFactory
import java.security.KeyStore
import java.security.cert.CertificateFactory
import java.security.spec.PKCS8EncodedKeySpec
import java.util.Base64
import java.util.concurrent.atomic.AtomicInteger
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLException
import javax.net.ssl.SSLSocket
import kotlin.concurrent.thread
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ConsoleTlsTest {
    // The same loopback certificate and public test key as test_console_https.py.
    private fun serverContext(): SSLContext {
        val fixtures = generateSequence(File("").absoluteFile) { it.parentFile }
            .map { it.resolve("travel/bond-agent/tests/fixtures") }
            .first { it.resolve("console-test.crt").isFile }
        val cert = fixtures.resolve("console-test.crt").inputStream().use {
            CertificateFactory.getInstance("X.509").generateCertificate(it)
        }
        val pem = fixtures.resolve("console-test.key").readLines()
            .filterNot { it.startsWith("---") }.joinToString("")
        val key = KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(Base64.getDecoder().decode(pem)))
        val password = CharArray(0)
        val store = KeyStore.getInstance("PKCS12").apply {
            load(null, null)
            setKeyEntry("console", key, password, arrayOf(cert))
        }
        val keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm())
        keys.init(store, password)
        return SSLContext.getInstance("TLS").apply { init(keys.keyManagers, null, null) }
    }

    @Test
    fun `only the managed console key permits a self signed LAN status request`() = runBlocking {
        val server = serverContext().serverSocketFactory.createServerSocket(
            0, 4, InetAddress.getByName("127.0.0.1"),
        )
        server.soTimeout = 15000
        val requests = AtomicInteger()
        val listener = thread(isDaemon = true) {
            while (!server.isClosed) {
                val client = try {
                    server.accept()
                } catch (e: IOException) {
                    if (server.isClosed) break
                    throw e
                }
                client.use {
                    it.soTimeout = 5000
                    // A rejected pin may send a TLS alert or close the TCP
                    // connection while the server is still writing the handshake.
                    try {
                        (client as SSLSocket).startHandshake()
                    } catch (_: SSLException) {
                        return@use
                    } catch (_: SocketException) {
                        return@use
                    }
                    val reader = it.getInputStream().bufferedReader()
                    val first = reader.readLine() ?: return@use
                    requests.incrementAndGet()
                    if (!first.startsWith("GET /api/status ")) return@use
                    while (!reader.readLine().isNullOrEmpty()) { /* consume request headers */ }
                    val body = """{"legs":[]}"""
                    val reply = "HTTP/1.1 200 OK\r\nContent-Length: ${body.length}\r\nConnection: close\r\n\r\n$body"
                    it.getOutputStream().write(reply.toByteArray())
                }
            }
        }
        try {
            suspend fun probe(pin: String): ConsoleResult {
                val config = ManagedConfig.merge(
                    RelayConfiguration(),
                    mapOf("consoleLanHost" to "127.0.0.1:${server.localPort}", "consoleSpkiSha256" to pin),
                )
                val route = WifiRoute { URL(it).openConnection() as HttpURLConnection }
                return BondStatusClient.probe(
                    config.consoleCandidates, localTimeoutMs = 5000,
                    wifi = ConsoleTlsPin.route(route) { config.consoleSpkiSha256 },
                ).first
            }
            assertTrue(probe("bad pin") is ConsoleResult.Failed)
            assertTrue(probe("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=") is ConsoleResult.Failed)
            assertEquals(0, requests.get())
            val result = probe("ZgYDZHo+HCK4pCvxqbdMIijYbtJf3AiUyxL/keWQ/Wg=")
            assertTrue(result.toString(), result is ConsoleResult.Ok && result.fromLocal)
            assertEquals(1, requests.get())
        } finally {
            server.close()
            listener.join(6000)
            assertTrue("TLS listener stopped", !listener.isAlive)
        }
    }
}
