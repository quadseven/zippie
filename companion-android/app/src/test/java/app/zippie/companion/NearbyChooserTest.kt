package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Choosing a Nearby row: the peer's manual edit is what goes to the console,
 * through the leg-edit call, and the outcome is the router's answer.
 */
class NearbyChooserTest {

    private val peer = VerifiedPeer(1, "192.0.2.10:51820")

    /** Records every edit the choose path sends, and answers as told. */
    private class RecordingWrite(private val reply: ConsoleReply = ConsoleReply(200, """{"leg":"peer-1"}""")) :
        LegEditWrite {
        val edits = mutableListOf<NearbyLegEdit>()
        val hosts = mutableListOf<String>()

        override fun put(consoleHost: String, token: String, edit: NearbyLegEdit): ConsoleReply {
            hosts += consoleHost
            edits += edit
            return reply
        }
    }

    @Test
    fun `choosing a row sends the manual edit to the leg-edit path`() {
        val write = RecordingWrite()

        val outcome = NearbyChooser(write).choose("192.0.2.1:8787", "tok", peer)

        // The assertion that fails if choosing stops adding the leg: nothing
        // is recorded when the write is not made.
        assertEquals(listOf(NearbyLeg.edit(peer)), write.edits)
        assertEquals(listOf("192.0.2.1:8787"), write.hosts)
        assertEquals(NearbyChooser.Outcome.Added("peer-1"), outcome)
    }

    @Test
    fun `a refused write is reported in the router's words`() {
        val write = RecordingWrite(ConsoleReply(400, """{"error":"unknown field: colour"}"""))

        val outcome = NearbyChooser(write).choose("192.0.2.1:8787", "tok", peer)

        assertEquals(NearbyChooser.Outcome.Refused("unknown field: colour"), outcome)
    }

    @Test
    fun `a router that is not there is not reported as a refusal`() {
        val write = LegEditWrite { _, _, _ -> throw java.io.IOException("connect timed out") }

        val outcome = NearbyChooser(write).choose("192.0.2.1:8787", "tok", peer)

        assertTrue("expected Unreachable, got $outcome", outcome is NearbyChooser.Outcome.Unreachable)
    }

    @Test
    fun `no write token means nothing is sent`() {
        val write = RecordingWrite()

        val outcome = NearbyChooser(write).choose("192.0.2.1:8787", "", peer)

        assertTrue(write.edits.isEmpty())
        assertTrue("expected Refused, got $outcome", outcome is NearbyChooser.Outcome.Refused)
    }
}
