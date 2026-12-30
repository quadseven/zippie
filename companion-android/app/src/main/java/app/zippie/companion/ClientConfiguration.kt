package app.zippie.companion

import org.json.JSONException
import org.json.JSONObject

/**
 * What client mode needs to carry this phone's own traffic home: who the phone
 * is, and where home is. It comes from managed configuration as one JSON object:
 *
 *     {"client_id": 7, "key_hex": "<64 hex digits>", "host": "home.example",
 *      "port": 51920, "address": "<this phone's address in the tunnel>",
 *      "dns": ["<a name server that home reaches>"]}
 *
 * Apart from [RelayConfiguration] on purpose: the relay forwards packets that
 * are already sealed and needs no identity, and nothing here may change it.
 */
class ClientConfiguration private constructor(
    private val clientId: Long,
    private val keyHex: String,
    val homeHost: String,
    val homePort: Int,
    val tunnelAddress: String,
    val dnsServers: List<String>,
) {
    /** The fields of the Go core's own configuration, by its names. Port 0 lets
     *  the system choose, so a start never meets the port of a client that is
     *  still closing. */
    fun datapathJson(): String =
        JSONObject().put("local_port", 0).put("client_id", clientId).put("key_hex", keyHex).toString()

    /** Without the key, so a log line cannot give it away. */
    override fun toString(): String = "ClientConfiguration(client $clientId)"

    companion object {
        private const val MIN_KEY_DIGITS = 32
        private val HEX = Regex("([0-9a-fA-F]{2})+")
        private val HOST = Regex("[A-Za-z0-9.-]+")

        /**
         * Fails instead of starting without an identity: unsealed packets would
         * cross foreign networks in the clear, and home would refuse them. No
         * message repeats a value, because one of them is the key.
         */
        fun parse(json: String?): Result<ClientConfiguration> {
            if (json.isNullOrBlank()) return refused("this phone is not paired for client mode")
            val o = try {
                JSONObject(json)
            } catch (_: JSONException) {
                return refused("the client mode setting is not a JSON object")
            }
            val id = o.optLong("client_id")
            val key = o.optString("key_hex")
            val host = o.optString("host")
            val port = o.optInt("port")
            val address = o.optString("address")
            val dns = o.optJSONArray("dns")?.let { a -> List(a.length()) { a.optString(it) } }.orEmpty()
            return when {
                id !in 1..0xFFFF_FFFFL -> refused("client_id is missing or out of range")
                key.length < MIN_KEY_DIGITS || !HEX.matches(key) -> refused("key_hex is missing or no key")
                !HOST.matches(host) -> refused("host is missing or no host name")
                port !in 1..65535 -> refused("port is missing or out of range")
                !isIpv4(address) -> refused("address is missing or no IPv4 address")
                // Without one Android asks the network the phone is on, outside
                // the tunnel, and that network reads every name.
                dns.isEmpty() || !dns.all(::isIpv4) -> refused("dns is missing or no list of IPv4 addresses")
                else -> Result.success(ClientConfiguration(id, key, host, port, address, dns))
            }
        }

        private fun refused(why: String) =
            Result.failure<ClientConfiguration>(IllegalArgumentException(why))

        private fun isIpv4(text: String): Boolean {
            val parts = text.split(".")
            return parts.size == 4 && parts.all { p -> p.toIntOrNull()?.let { it in 0..255 && "$it" == p } == true }
        }
    }
}
