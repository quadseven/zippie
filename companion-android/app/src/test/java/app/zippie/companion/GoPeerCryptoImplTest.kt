package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * The mapping from the Go core's answers to [VerificationResult], driven
 * through a fake [GoCore] because the binding's native library does not load
 * in a JVM test. The core itself is tested in travel/datapath-go/mobile.
 */
class GoPeerCryptoImplTest {

    private val roster = """[{"client_id":7,"key_hex":"00"}]"""
    private val txt = """{"id":"7","proof":"p"}"""

    private class ScriptedCore(
        private val verify: () -> String,
        private val txt: () -> String = { error("not scripted") },
    ) : GoCore {
        val verifyArgs = mutableListOf<Pair<String, String>>()
        override fun peerTxt(credentialJson: String, endpoint: String): String = txt()
        override fun verifyPeer(rosterJson: String, txtJson: String): String {
            verifyArgs.add(rosterJson to txtJson)
            return verify()
        }
    }

    @Test
    fun aVerifiedAnswerBecomesTheVerifiedPeer() {
        val core = ScriptedCore({ """{"client_id":7,"endpoint":"192.0.2.10:51820"}""" })
        val result = GoPeerCryptoImpl(core).verifyPeer(roster, txt)
        assertEquals(VerificationResult.Verified(VerifiedPeer(7, "192.0.2.10:51820")), result)
        assertEquals(listOf(roster to txt), core.verifyArgs)
    }

    @Test
    fun eachTypedRefusalKeepsItsReason() {
        val cases = mapOf(
            "peer advertisement is missing a field: proof" to "missing_field",
            "peer advertisement is malformed: TXT record is 2048 bytes" to "malformed",
            "peer claims a client that is not paired" to "unknown_client",
            "peer proof is from another client" to "wrong_id",
            "peer proof failed authentication" to "bad_signature",
            "peer proof is outside its validity window" to "stale",
            "bad roster: client 7 is listed twice" to "bad_roster",
            "bad roster entry 7: key_hex: odd length" to "bad_roster",
            "something new" to "refused",
        )
        for ((message, reason) in cases) {
            val core = ScriptedCore({ throw Exception(message) })
            assertEquals(message, VerificationResult.Refused(reason), GoPeerCryptoImpl(core).verifyPeer(roster, txt))
        }
    }

    @Test
    fun aCoreThatWillNotLoadRefusesEveryPeer() {
        val core = ScriptedCore({ throw UnsatisfiedLinkError("no gojni") })
        assertEquals(
            VerificationResult.Refused(GoPeerCryptoImpl.REASON_CORE_UNAVAILABLE),
            GoPeerCryptoImpl(core).verifyPeer(roster, txt),
        )
    }

    @Test
    fun anAnswerThatIsNotAPeerIsRefusedNotTrusted() {
        for (answer in listOf("", "{}", """{"client_id":7}""", """{"client_id":7,"endpoint":""}""", """{"client_id":-1,"endpoint":"h:1"}""", "[]")) {
            val core = ScriptedCore({ answer })
            assertEquals(
                answer,
                VerificationResult.Refused(GoPeerCryptoImpl.REASON_BAD_ANSWER),
                GoPeerCryptoImpl(core).verifyPeer(roster, txt),
            )
        }
    }

    @Test
    fun peerTxtPassesTheCoreAnswerThroughAndAFailureIsNull() {
        val ok = ScriptedCore({ "" }, { """{"id":"7","proof":"p"}""" })
        assertEquals("""{"id":"7","proof":"p"}""", GoPeerCryptoImpl(ok).peerTxt("{}", "h:1"))
        val bad = ScriptedCore({ "" }, { throw Exception("bad credential") })
        assertNull(GoPeerCryptoImpl(bad).peerTxt("{}", "h:1"))
    }
}
