package app.zippie.companion

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ClientConfigurationTest {
    private val key = "0123456789abcdef".repeat(4)

    private fun setting(vararg changes: Pair<String, Any?>): String {
        val o = JSONObject()
            .put("client_id", 7).put("key_hex", key)
            .put("host", "home.example").put("port", 51920).put("address", "203.0.113.2")
            .put("dns", JSONArray(listOf("203.0.113.53")))
        for ((name, value) in changes) if (value == null) o.remove(name) else o.put(name, value)
        return o.toString()
    }

    @Test
    fun `a paired phone gets the identity to the datapath under the names it reads`() {
        val config = ClientConfiguration.parse(setting()).getOrThrow()
        val json = JSONObject(config.datapathJson())
        assertEquals(7, json.getLong("client_id"))
        assertEquals(key, json.getString("key_hex"))
        assertEquals(0, json.getInt("local_port"))
        assertEquals("home.example", config.homeHost)
        assertEquals(51920, config.homePort)
        assertEquals("203.0.113.2", config.tunnelAddress)
        assertEquals(listOf("203.0.113.53"), config.dnsServers)
    }

    @Test
    fun `a phone without a usable identity is refused`() {
        val bad = listOf(
            null, "", "  ", "not json", "[]",
            setting("client_id" to null), setting("client_id" to 0), setting("client_id" to 4294967296L),
            setting("key_hex" to null), setting("key_hex" to ""), setting("key_hex" to "ab".repeat(15)),
            setting("key_hex" to key + "a"), setting("key_hex" to "zz".repeat(32)),
            setting("host" to null), setting("host" to "home.example:1"), setting("host" to "a b"),
            setting("port" to null), setting("port" to 0), setting("port" to 65536),
            setting("address" to null), setting("address" to "203.0.113"), setting("address" to "203.0.113.256"),
            setting("dns" to null), setting("dns" to JSONArray()), setting("dns" to "203.0.113.53"),
            setting("dns" to JSONArray(listOf("203.0.113.53", "dns.example"))),
        )
        for (json in bad) assertTrue("taken: $json", ClientConfiguration.parse(json).isFailure)
    }

    @Test
    fun `neither a log line nor a refusal shows the key`() {
        assertFalse(ClientConfiguration.parse(setting()).getOrThrow().toString().contains(key))
        val refusal = ClientConfiguration.parse(setting("port" to 0)).exceptionOrNull()
        assertFalse(refusal.toString().contains(key))
        val broken = ClientConfiguration.parse("""{"key_hex": "$key" """).exceptionOrNull()
        assertFalse(broken.toString().contains(key))
    }
}
