package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL

/**
 * The roster read: the console's path, the wifi pin for a LAN address, the
 * bearer token, and a cache that does not turn a failed read into "nobody is
 * paired".
 */
class DiscoveryRosterTest {

    private class FakeWifi(private val present: Boolean = true) : WifiRoute {
        val opened = mutableListOf<String>()
        var last: FakeConnection? = null
        override fun open(url: String): HttpURLConnection? {
            opened += url
            if (!present) return null
            return FakeConnection(url, ROSTER).also { last = it }
        }
    }

    private class FakeConnection(
        url: String,
        private val body: String,
        private val code: Int = 200,
    ) : HttpURLConnection(URL(url)) {
        val headers = mutableMapOf<String, String>()
        override fun connect() {}
        override fun disconnect() {}
        override fun usingProxy() = false
        override fun getResponseCode() = code
        override fun getInputStream(): InputStream = body.byteInputStream()
        override fun setRequestProperty(key: String, value: String) {
            headers[key] = value
        }
    }

    private fun local(url: String) = ConsoleCandidate(url, isLocal = true)
    private fun remote(url: String) = ConsoleCandidate(url, isLocal = false)

    @Test
    fun `the roster URL keeps the console's scheme and authority`() {
        assertEquals(
            "http://192.0.2.1:8787/api/discovery/roster",
            DiscoveryRoster.urlFor("http://192.0.2.1:8787/api/status"),
        )
        assertEquals(
            "https://console.example.com/api/discovery/roster",
            DiscoveryRoster.urlFor("https://console.example.com/api/status"),
        )
    }

    @Test
    fun `a URL with no authority is refused rather than guessed at`() {
        assertNull(DiscoveryRoster.urlFor("/api/status"))
    }

    @Test
    fun `a local roster read is pinned to wifi and carries the token`() {
        val wifi = FakeWifi()
        val roster = DiscoveryRoster(wifi, now = { 0 })

        val json = roster.json(listOf(local("http://192.0.2.1:8787/api/status")), "tok")

        assertEquals(ROSTER, json)
        assertEquals(listOf("http://192.0.2.1:8787/api/discovery/roster"), wifi.opened)
        assertEquals("Bearer tok", wifi.last?.headers?.get("Authorization"))
    }

    @Test
    fun `a remote roster read is not pinned to wifi`() {
        val wifi = FakeWifi()
        val opened = mutableListOf<String>()
        val roster = DiscoveryRoster(wifi, openRemote = { url ->
            opened += url
            FakeConnection(url, ROSTER)
        }, now = { 0 })

        roster.json(listOf(remote("https://console.example.com/api/status")), "tok")

        assertTrue("the remote read was pinned to wifi: ${wifi.opened}", wifi.opened.isEmpty())
        assertEquals(listOf("https://console.example.com/api/discovery/roster"), opened)
    }

    @Test
    fun `a successful roster is cached until it expires`() {
        val wifi = FakeWifi()
        var now = 0L
        val roster = DiscoveryRoster(wifi, now = { now })
        val candidates = listOf(local("http://192.0.2.1:8787/api/status"))

        roster.json(candidates, "tok")
        now += DiscoveryRoster.CACHE_MS - 1
        roster.json(candidates, "tok")
        assertEquals(1, wifi.opened.size)

        now += 2
        roster.json(candidates, "tok")
        assertEquals(2, wifi.opened.size)
    }

    @Test
    fun `an unreachable console yields the empty roster and is retried next time`() {
        val wifi = FakeWifi(present = false)
        val roster = DiscoveryRoster(wifi, now = { 0 })
        val candidates = listOf(local("http://192.0.2.1:8787/api/status"))

        assertEquals(DiscoveryRoster.EMPTY, roster.json(candidates, "tok"))
        roster.json(candidates, "tok")

        // Nothing was cached from the failure: both calls tried.
        assertEquals(2, wifi.opened.size)
    }

    companion object {
        const val ROSTER = """[{"client_id":1,"key_hex":"1010"}]"""
    }
}
