package app.zippie.companion

import org.json.JSONException
import org.json.JSONObject
import java.io.IOException

/** Blocking calls to the same LAN console for verification and selection. */
class NearbyConsole(
    wifi: WifiRoute,
    private val host: String,
    private val token: String,
    private val pin: String = "",
) {
    private val wifi = ConsoleTlsPin.route(wifi) { pin }

    fun matches(config: RelayConfiguration) =
        host == config.consoleLanHost && token == config.announceToken && pin == config.consoleSpkiSha256

    @Throws(IOException::class)
    fun roster(): String = request("/api/discovery/roster")

    @Throws(IOException::class)
    fun choose(peer: VerifiedPeer): String {
        val edit = NearbyLeg.edit(peer)
        val body = request("/api/legs/${edit.legName}", JSONObject(edit.fields))
        try {
            val receipt = JSONObject(body)
            val applied = receipt.optJSONObject("applied")
            if (receipt.optString("leg") == edit.legName &&
                edit.fields.all { (key, value) -> applied?.opt(key) == value }
            ) return "Added ${edit.legName}."
        } catch (e: JSONException) {
            throw IOException("The router sent an unreadable leg receipt.", e)
        }
        throw IOException("The router did not confirm the edit for ${edit.legName}.")
    }

    private fun request(path: String, edit: JSONObject? = null): String {
        val connection = wifi.open("https://${host.trim()}$path")
            ?: throw IOException("Connect to the router’s Wi-Fi to use Nearby.")
        try {
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            connection.connectTimeout = 4000
            connection.readTimeout = 4000
            connection.setRequestProperty("Authorization", "Bearer $token")
            if (edit != null) {
                connection.requestMethod = "PUT"
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(edit.toString().toByteArray()) }
            }
            val status = connection.responseCode
            if (status == 404 && edit != null) {
                throw IOException("The router has no leg named ${path.substringAfterLast('/')}.")
            }
            if (status != 200) throw IOException("The router returned HTTP $status.")
            return connection.inputStream.bufferedReader().use { it.readText() }
        } finally {
            connection.disconnect()
        }
    }
}
