package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.Assert.assertThrows
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * The Nearby list, driven through the real NsdPeerDiscovery and a fake NSD
 * source: only verified peers appear, refused ones never do, a vanished one
 * leaves in the same browse cycle, and choosing one yields a manual-edit leg.
 */
class NearbyListTest {

    private lateinit var source: FakeNsdSource
    private lateinit var crypto: FakeGoPeerCrypto
    private lateinit var discovery: NsdPeerDiscovery
    private val nearby = NearbyList()

    private val peerOne = VerifiedPeer(1, "192.0.2.10:51820")
    private val peerTwo = VerifiedPeer(2, "192.0.2.11:51820")
    private val goodTxt = mapOf("id" to "1", "proof" to "good")

    @Before
    fun setUp() {
        source = FakeNsdSource()
        crypto = FakeGoPeerCrypto()
        crypto.accepted["1:good"] = peerOne
        crypto.accepted["2:good"] = peerTwo
        discovery = NsdPeerDiscovery(source, crypto)
        discovery.start(
            NsdPeerDiscoveryTest.ROSTER,
            onVerified = nearby::onVerified,
            onRefused = { _, _ -> },
            onLost = nearby::onLost,
        )
    }

    @Test
    fun `only verified peers appear in the nearby list`() {
        crypto.refused["3"] = "unknown_client"
        source.announce("peer-1", goodTxt)
        source.announce("peer-2", mapOf("id" to "2", "proof" to "good"))
        source.announce("peer-3", mapOf("id" to "3", "proof" to "forged"))

        assertEquals(listOf(peerOne, peerTwo), nearby.peers)
    }

    @Test
    fun `a refused peer never appears in the nearby list`() {
        crypto.refused["9"] = "unknown_client"
        source.announce("peer-9", mapOf("id" to "9", "proof" to "forged"))

        assertTrue(nearby.peers.isEmpty())
    }

    @Test
    fun `a vanished peer leaves the nearby list in the same browse cycle`() {
        source.announce("peer-1", goodTxt)
        assertEquals(listOf(peerOne), nearby.peers)

        source.lost("peer-1")

        assertTrue(nearby.peers.isEmpty())
    }

    @Test
    fun `choosing a nearby peer yields the leg a manual edit would`() {
        source.announce("peer-1", goodTxt)
        val chosen = nearby.peers.single()

        val manual = NearbyLegEdit(
            legName = "peer-1",
            fields = mapOf("label" to "Nearby peer 1", "enabled" to true),
        )
        assertEquals(manual, NearbyLeg.edit(chosen))
        assertTrue(LegName.isValid(NearbyLeg.edit(chosen).legName))
    }

    private class Connection(url: String, val reply: String) : HttpURLConnection(URL(url)) {
        val sent = ByteArrayOutputStream()
        override fun connect() {}
        override fun disconnect() {}
        override fun usingProxy() = false
        override fun getResponseCode() = 200
        override fun getOutputStream() = sent
        override fun getInputStream() = reply.byteInputStream()
    }

    @Test
    fun `choosing a verified row sends the authenticated leg edit over wifi`() {
        val requests = mutableListOf<Connection>()
        val wifi = WifiRoute { url ->
            val reply = if (requests.isEmpty()) "[]" else
                """{"leg":"peer-1","applied":{"label":"Nearby peer 1","enabled":true}}"""
            Connection(url, reply).also { requests.add(it) }
        }
        val console = NearbyConsole(wifi, "router.invalid:8787", "test-token")
        assertEquals("[]", console.roster())
        source.announce("peer-1", goodTxt)
        assertEquals("Added peer-1.", console.choose(nearby.peers.single()))

        assertEquals(2, requests.size)
        val (read, write) = requests
        assertEquals("GET", read.requestMethod)
        assertEquals("https://router.invalid:8787/api/discovery/roster", read.url.toString())
        assertEquals("PUT", write.requestMethod)
        assertEquals("https://router.invalid:8787/api/legs/peer-1", write.url.toString())
        requests.forEach { assertEquals("Bearer test-token", it.getRequestProperty("Authorization")) }
        val body = JSONObject(write.sent.toString("UTF-8"))
        assertEquals(2, body.length())
        assertEquals("Nearby peer 1", body.get("label"))
        assertEquals(true, body.get("enabled"))
    }

    @Test
    fun `an incomplete receipt cannot confirm a leg`() {
        val wifi = WifiRoute { Connection(it, """{"leg":"peer-1","applied":{"enabled":true}}""") }
        val console = NearbyConsole(wifi, "router.invalid", "test-token")
        assertThrows(IOException::class.java) { console.choose(peerOne) }
    }

    @Test
    fun `one peer advertised twice remains until both services disappear`() {
        source.announce("first", goodTxt)
        source.announce("second", goodTxt)
        assertEquals(listOf(peerOne), nearby.peers)
        source.lost("first")
        assertEquals(listOf(peerOne), nearby.peers)
        source.lost("second")
        assertTrue(nearby.peers.isEmpty())
    }

    @Test
    fun `status row calls the tested console action`() {
        val dir = File("src/main/java/app/zippie/companion")
        val screen = File(dir, "StatusScreen.kt").readText()
        assertTrue(screen.contains("state.nearbyPeers.forEach"))
        assertTrue(screen.contains("onClick = { onAddNearby(peer) }"))
        assertTrue(File(dir, "MainActivity.kt").readText().contains("onAddNearby = model::chooseNearby"))
        assertTrue(File(dir, "BondViewModel.kt").readText().contains("current.choose(peer)"))
    }
}
