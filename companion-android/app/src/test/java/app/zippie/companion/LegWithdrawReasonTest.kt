package app.zippie.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

/**
 * The goodbye says why a phone left, and only when it has a reason (zippie#522). An
 * off-by-choice leg is withdrawn as a choice, not reported as a failure by the router.
 */
class LegWithdrawReasonTest {

    private class Capturing : ConsolePost {
        var sent: JSONObject? = null
        override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
            sent = JSONObject(body)
            return ConsoleReply(200, """{"withdrawn":true}""")
        }
    }

    private fun config() = LegAnnouncer.Config(
        consoleHost = "203.0.113.10:8787",
        token = "tok",
        name = "pixel-8-3f9a",
        label = "Pixel 8",
        listenPort = 51999,
    )

    @Test
    fun `an off-by-choice goodbye says why`() {
        val http = Capturing()
        LegAnnouncer(http).withdraw(config(), reason = LegAnnouncer.WITHDRAW_OFF_BY_CHOICE)
        assertEquals("off_by_choice", http.sent!!.getString("reason"))
        assertEquals("pixel-8-3f9a", http.sent!!.getString("name"))
    }

    @Test
    fun `a plain goodbye sends no reason, as it always has`() {
        val http = Capturing()
        LegAnnouncer(http).withdraw(config())
        assertFalse(http.sent!!.has("reason"))
    }
}
