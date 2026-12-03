package app.zippie.companion

import org.json.JSONObject

/**
 * The Go core's peer functions, reached through the gomobile binding:
 *   - PeerTXT(credentialJSON, endpoint) -> (txtJSON, error)
 *   - VerifyPeer(rosterJSON, txtJSON) -> (verifiedPeerJSON, error)
 * where verifiedPeerJSON is {"client_id": N, "endpoint": "host:port"}.
 */
interface GoPeerCrypto {

    /**
     * The TXT record this device should advertise, as JSON with "id" and
     * "proof", or null when the core cannot produce one.
     */
    fun peerTxt(credentialJson: String, endpoint: String): String?

    /**
     * Verifies a discovered peer's TXT record (JSON with "id" and "proof")
     * against the roster of discovery keys.
     */
    fun verifyPeer(rosterJson: String, txtJson: String): VerificationResult
}

/**
 * The two gomobile calls, as the binding exports them. Each answers with a
 * JSON string or throws; a throw from verifyPeer is a refusal. A seam so the
 * mapping in [GoPeerCryptoImpl] runs as a plain JVM test, where the binding's
 * native library cannot load.
 */
interface GoCore {
    fun peerTxt(credentialJson: String, endpoint: String): String
    fun verifyPeer(rosterJson: String, txtJson: String): String
}

/** The real Go core: `mobile.Mobile`, from app/libs/zippie.aar. */
object MobileGoCore : GoCore {
    override fun peerTxt(credentialJson: String, endpoint: String): String =
        mobile.Mobile.peerTXT(credentialJson, endpoint)

    override fun verifyPeer(rosterJson: String, txtJson: String): String =
        mobile.Mobile.verifyPeer(rosterJson, txtJson)
}

/**
 * Production implementation over the Go core. The roster is the console's
 * `/api/discovery/roster` answer: each paired device's own discovery key and
 * stored client id (#470), so a peer verifies only with its
 * own key. Any failure, including a core that will not load, refuses the
 * peer; nothing here can turn a refusal into a verified peer.
 */
class GoPeerCryptoImpl(private val core: GoCore = MobileGoCore) : GoPeerCrypto {

    override fun peerTxt(credentialJson: String, endpoint: String): String? =
        try {
            core.peerTxt(credentialJson, endpoint)
        } catch (e: Exception) {
            null
        } catch (e: LinkageError) {
            null
        }

    override fun verifyPeer(rosterJson: String, txtJson: String): VerificationResult {
        val answer = try {
            core.verifyPeer(rosterJson, txtJson)
        } catch (e: Exception) {
            return VerificationResult.Refused(refusalReason(e.message))
        } catch (e: LinkageError) {
            return VerificationResult.Refused(REASON_CORE_UNAVAILABLE)
        }
        return try {
            val obj = JSONObject(answer)
            val endpoint = obj.getString("endpoint")
            val clientId = obj.getLong("client_id")
            if (endpoint.isEmpty() || clientId < 0) {
                VerificationResult.Refused(REASON_BAD_ANSWER)
            } else {
                VerificationResult.Verified(VerifiedPeer(clientId, endpoint))
            }
        } catch (e: Exception) {
            VerificationResult.Refused(REASON_BAD_ANSWER)
        }
    }

    companion object {
        const val REASON_CORE_UNAVAILABLE = "go_core_unavailable"
        const val REASON_BAD_ANSWER = "bad_core_answer"
        const val REASON_REFUSED = "refused"

        /**
         * The Go core's typed refusals (zippie.ErrPeer* and the roster
         * parse), matched on their fixed text since gomobile carries only the
         * message. Anything unrecognised is still a refusal.
         */
        private val REASONS = listOf(
            "bad roster" to "bad_roster",
            "peer advertisement is missing a field" to "missing_field",
            "peer advertisement is malformed" to "malformed",
            "peer claims a client that is not paired" to "unknown_client",
            "peer proof is from another client" to "wrong_id",
            "peer proof failed authentication" to "bad_signature",
            "peer proof is outside its validity window" to "stale",
        )

        fun refusalReason(message: String?): String =
            REASONS.firstOrNull { (text, _) -> message?.contains(text) == true }?.second
                ?: REASON_REFUSED
    }
}

/**
 * Turns a resolved service's TXT attributes into the JSON VerifyPeer reads.
 * Returns null when "id" or "proof" is missing or empty, so a record that
 * cannot be a zippie peer is refused before the Go core is called.
 */
fun txtRecordJson(txt: Map<String, ByteArray?>): String? {
    val id = txt["id"]?.toString(Charsets.UTF_8)
    val proof = txt["proof"]?.toString(Charsets.UTF_8)
    if (id.isNullOrEmpty() || proof.isNullOrEmpty()) return null
    return JSONObject().put("id", id).put("proof", proof).toString()
}
