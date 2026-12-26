package app.zippie.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

/**
 * The ISP name as it reaches the router's announce contract.
 *
 * The field is optional there (zippie#172): absent when unknown, a bounded
 * printable string when known. And it is re-read on every renewal, because it
 * is resolved asynchronously and may arrive after the first announce.
 */
class IspAnnounceTest {

    private fun config() = LegAnnouncer.Config(
        consoleHost = "192.0.2.1:8787",
        token = "tok",
        name = "test-android",
        label = "Example phone",
        listenPort = 51999,
    )

    private class Recorder : ConsolePost {
        var sent: JSONObject? = null
        override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
            sent = JSONObject(body)
            return ConsoleReply(200, """{"lease_s":45}""")
        }
    }

    @Test
    fun `an announce carries the resolved isp name`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config(), "192.0.2.151", "Example Broadband")
        assertEquals("Example Broadband", http.sent!!.getString("isp_name"))
    }

    @Test
    fun `an announce without a name omits the field`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config(), "192.0.2.151")
        assertFalse("isp_name was sent with no name", http.sent!!.has("isp_name"))
    }

    @Test
    fun `a blank name is not announced as an empty string`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config(), "192.0.2.151", "  ")
        assertFalse("a blank isp_name was sent", http.sent!!.has("isp_name"))
    }

    @Test
    fun `pending and failed discovery allow renewals`() {
        // Keep discovery stalled past two renewals. The router still needs a lease.
        val pending = mutableListOf<Runnable>()
        val resolver = IspResolver(clock = { 0L }, threadFactory = {
            pending += it
            Thread()
        })
        resolver.onRoute { _, _ -> emptyList() }
        val bodies = java.util.concurrent.LinkedBlockingQueue<JSONObject>()
        val http = ConsolePost { _, _, body, _ ->
            bodies.add(JSONObject(body))
            ConsoleReply(200, """{"lease_s":45}""")
        }
        val announcer = LegAnnouncer(http, renewIntervalMs = 60_000)
        fun nextBody() = requireNotNull(bodies.poll(3, java.util.concurrent.TimeUnit.SECONDS))
        try {
            var provider: String? = "First"
            announcer.start(config(), address = { "192.0.2.151" }, ispName = { provider ?: resolver.name() }) {
                provider = null
            }
            val first = nextBody()
            assertEquals("First", first.getString("isp_name"))
            assertEquals("test-android", first.getString("name"))
            assertEquals("Example phone", first.getString("label"))
            assertEquals(51999, first.getInt("port"))
            assertEquals(45, first.getInt("lease_s"))
            announcer.wake()
            assertFalse(nextBody().has("isp_name"))
            announcer.wake()
            assertFalse(nextBody().has("isp_name"))
            pending.single().run() // public address lookup timed out
            announcer.wake()
            assertFalse(nextBody().has("isp_name"))
        } finally {
            announcer.stop()
        }
    }
}
