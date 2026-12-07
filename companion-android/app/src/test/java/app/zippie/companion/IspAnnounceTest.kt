package app.zippie.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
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
        consoleHost = "10.99.0.1:8787",
        token = "tok",
        name = "pixel-8-3f9a",
        label = "Pixel 8",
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
        LegAnnouncer(http).announce(config(), "10.99.0.151", "Example Broadband")
        assertEquals("Example Broadband", http.sent!!.getString("isp_name"))
    }

    @Test
    fun `an announce without a name omits the field`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config(), "10.99.0.151")
        assertFalse("isp_name was sent with no name", http.sent!!.has("isp_name"))
    }

    @Test
    fun `a blank name is not announced as an empty string`() {
        val http = Recorder()
        LegAnnouncer(http).announce(config(), "10.99.0.151", "  ")
        assertFalse("a blank isp_name was sent", http.sent!!.has("isp_name"))
    }

    @Test
    fun `each renewal reads the provider again`() {
        val sent = java.util.Collections.synchronizedList(mutableListOf<String?>())
        val http = ConsolePost { _, _, body, _ ->
            val json = JSONObject(body)
            sent += if (json.has("isp_name")) json.getString("isp_name") else null
            ConsoleReply(200, """{"lease_s":45}""")
        }
        var provider: String? = "First"
        val announcer = LegAnnouncer(http, renewIntervalMs = 1)
        announcer.start(config(), address = { "10.99.0.151" }, ispName = { provider }) {
            if (sent.isNotEmpty()) provider = "Second"
        }
        val deadline = System.currentTimeMillis() + 2_000
        while (sent.size < 2 && System.currentTimeMillis() < deadline) Thread.sleep(10)
        announcer.stop()

        assertTrue("renewed only ${sent.size} time(s)", sent.size >= 2)
        assertEquals("First", sent[0])
        assertEquals("the renewal did not re-read the provider", "Second", sent[1])
    }
}
