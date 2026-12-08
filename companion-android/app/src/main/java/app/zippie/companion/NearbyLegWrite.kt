package app.zippie.companion

import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * Sends one nearby leg edit to the router's console: the same
 * `PUT /api/legs/<name>` a manual edit sends, with the same body a manual
 * edit would produce (see [NearbyLeg.edit]).
 *
 * An interface so the choose path can be proven on the JVM - the test records
 * the edit and no socket is opened.
 */
fun interface LegEditWrite {
    /**
     * @throws IOException when the router could not be reached at all, which
     *   is a different fact from the router refusing the write.
     */
    fun put(consoleHost: String, token: String, edit: NearbyLegEdit): ConsoleReply
}

/**
 * [LegEditWrite] over HttpURLConnection, matching [HttpConsolePost]: one small
 * router, no client library.
 */
class HttpLegEdit(private val wifi: WifiRoute? = null) : LegEditWrite {

    override fun put(consoleHost: String, token: String, edit: NearbyLegEdit): ConsoleReply {
        val url = "http://${consoleHost.trim()}/api/legs/${edit.legName}"
        // OVER WIFI IN PRODUCTION, for the same reason the announce is: the
        // console is on the router's LAN, and on a cold boot that wifi is
        // unvalidated so the default network is cellular (#168).
        val opened = if (wifi != null) {
            wifi.open(url) ?: throw IOException("no wifi network, so $url cannot be reached")
        } else {
            URL(url).openConnection() as HttpURLConnection
        }
        val connection = opened.apply {
            requestMethod = "PUT"
            connectTimeout = TIMEOUT_MS
            readTimeout = TIMEOUT_MS
            useCaches = false
            doOutput = true
            setRequestProperty("Authorization", "Bearer $token")
            setRequestProperty("Content-Type", "application/json")
            setRequestProperty("Accept", "application/json")
        }
        try {
            connection.outputStream.use {
                it.write(JSONObject(edit.fields).toString().toByteArray(Charsets.UTF_8))
            }
            val code = connection.responseCode
            // The refusal body arrives on the ERROR stream and is the part
            // worth keeping: the router names the field it refused.
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            return ConsoleReply(code, stream?.bufferedReader()?.use { it.readText() }.orEmpty())
        } finally {
            connection.disconnect()
        }
    }

    companion object {
        const val TIMEOUT_MS = 4_000
    }
}

/**
 * Choosing a row in the Nearby list: the one path from a verified peer to a
 * leg write.
 *
 * Kept apart from the screen so the promise "choosing a peer adds the leg
 * through the leg-edit path" is a thing a test can fail, not just a claim in a
 * comment. [choose] builds exactly the edit a manual save would and hands it to
 * [LegEditWrite]; it never reports success the router did not send.
 */
class NearbyChooser(private val write: LegEditWrite) {

    /**
     * Three outcomes, not two. A router that is not there and a router that
     * said no send the reader to completely different places.
     */
    sealed class Outcome {
        data class Added(val legName: String) : Outcome()

        /** The router's own words, verbatim. */
        data class Refused(val reason: String) : Outcome()

        data class Unreachable(val reason: String) : Outcome()
    }

    fun choose(consoleHost: String, token: String, peer: VerifiedPeer): Outcome {
        val edit = NearbyLeg.edit(peer)
        if (consoleHost.isBlank()) {
            return Outcome.Refused("no router console address is configured")
        }
        if (!LegName.isValid(edit.legName)) {
            return Outcome.Refused("${edit.legName} is not a name the router accepts")
        }
        if (token.isBlank()) {
            return Outcome.Refused("no console write token is stored on this phone")
        }
        return try {
            val reply = write.put(consoleHost, token, edit)
            if (reply.code == 200) {
                Outcome.Added(edit.legName)
            } else {
                Outcome.Refused(reasonIn(reply.body) ?: "HTTP ${reply.code}")
            }
        } catch (e: IOException) {
            // The only failure this class understands: the router could not
            // be reached. Anything else is a bug and falls loud to the
            // caller rather than wearing a network fault's mask.
            Outcome.Unreachable(e.message ?: e.javaClass.simpleName)
        }
    }

    /** The router puts its reason in `{"error": ...}`; without one the
     *  status code is all there is. */
    private fun reasonIn(body: String): String? = try {
        JSONObject(body).optString("error").ifEmpty { null }
    } catch (e: JSONException) {
        null
    }
}
