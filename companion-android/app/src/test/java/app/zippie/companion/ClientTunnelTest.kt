package app.zippie.companion

import java.io.File
import java.io.IOException
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The service must join its tunnel to the datapath and part them again. That
 * packets then pass is held by travel/datapath-go/mobile/tunnel_test.go, on a
 * real descriptor: this side cannot load the native library.
 */
class ClientTunnelTest {
    private val events = mutableListOf<String>()
    private var attachFails = false
    private var lookUpFails = false

    private val datapath = object : ClientDatapath {
        override fun start() { events += "start" }
        override fun attachTunnel(fd: Int) {
            if (attachFails) throw IOException("no tunnel")
            events += "attach $fd"
        }
        override fun addLeg(leg: ClientLeg, remote: String, pin: (Int) -> Unit) {
            pin(90 + leg.pathId)
            events += "add ${leg.label} $remote"
        }
        override fun removeLeg(leg: ClientLeg) { events += "remove ${leg.label}" }
        override fun probe() { events += "probe" }
        override fun stop() { events += "stop" }
    }

    private val descriptor = object : TunnelDescriptor {
        override val fd = 42
        override fun close() { events += "close" }
    }

    private val config = ClientConfiguration.parse(
        JSONObject().put("client_id", 7).put("key_hex", "ab".repeat(32))
            .put("host", "home.example").put("port", 51920).put("address", "203.0.113.2")
            .put("dns", JSONArray(listOf("203.0.113.53"))).toString(),
    ).getOrThrow()

    private val tunnel = ClientTunnel<String>(
        config, datapath, descriptor,
        lookUp = { network, host ->
            events += "look up $host on $network"
            if (lookUpFails) throw IOException("no answer")
            "192.0.2.1"
        },
        pin = { network, socket -> events += "pin $socket to $network" },
        log = { _, _ -> },
    )

    private fun eventsOf(act: () -> Unit): List<String> {
        events.clear()
        act()
        return events.toList()
    }

    @Test
    fun `the descriptor of the VPN goes to a datapath that runs`() {
        assertEquals(listOf("start", "attach 42"), eventsOf { tunnel.start() })
    }

    @Test
    fun `a tunnel that does not reach the datapath is taken down`() {
        attachFails = true
        assertThrows(IOException::class.java) { tunnel.start() }
        assertEquals(listOf("start", "stop", "close"), events)
    }

    @Test
    fun `stop ends the datapath before the descriptor and only once`() {
        tunnel.start()
        assertEquals(listOf("stop", "close"), eventsOf { tunnel.stop(); tunnel.stop() })
        assertEquals(
            emptyList<String>(),
            eventsOf { tunnel.probe(); tunnel.networkUp(ClientLeg.WIFI, "late"); tunnel.networkLost(ClientLeg.WIFI, "late") },
        )
    }

    @Test
    fun `each network gets a leg of its own, looked up and pinned on that network`() {
        tunnel.start()
        assertEquals(
            listOf("look up home.example on w1", "pin 91 to w1", "add wifi 192.0.2.1:51920"),
            eventsOf { tunnel.networkUp(ClientLeg.WIFI, "w1") },
        )
        assertEquals(
            listOf("look up home.example on c1", "pin 92 to c1", "add cellular 192.0.2.1:51920"),
            eventsOf { tunnel.networkUp(ClientLeg.CELLULAR, "c1") },
        )
        assertEquals(emptyList<String>(), eventsOf { tunnel.networkUp(ClientLeg.WIFI, "w1") })
        assertEquals(listOf("probe"), eventsOf { tunnel.probe() })
    }

    @Test
    fun `a new wifi replaces the leg and the late loss of the old one does not touch it`() {
        tunnel.start()
        tunnel.networkUp(ClientLeg.WIFI, "w1")
        val moved = eventsOf { tunnel.networkUp(ClientLeg.WIFI, "w2") }
        assertEquals("remove wifi", moved.first())
        assertEquals("add wifi 192.0.2.1:51920", moved.last())
        assertEquals(emptyList<String>(), eventsOf { tunnel.networkLost(ClientLeg.WIFI, "w1") })
        assertEquals(listOf("remove wifi"), eventsOf { tunnel.networkLost(ClientLeg.WIFI, "w2") })
    }

    @Test
    fun `a leg that did not come up is tried again, and not at every probe`() {
        tunnel.start()
        lookUpFails = true
        tunnel.networkUp(ClientLeg.CELLULAR, "c1")
        lookUpFails = false
        val quiet = eventsOf { repeat(ClientTunnel.RETRY_AFTER_PROBES - 1) { tunnel.probe() } }
        assertTrue(quiet.all { it == "probe" })
        assertTrue(eventsOf { tunnel.probe() }.contains("add cellular 192.0.2.1:51920"))
        assertEquals(listOf("probe"), eventsOf { tunnel.probe() })
    }

    /** The service itself needs a phone, so its joints are read from its source,
     *  as AnnounceTokenWiringTest does. */
    @Test
    fun `the service hands over its own descriptor and stops the tunnel with itself`() {
        val service = source("ZippieVpnService")
        val start = service.substringAfter("override fun onStartCommand").substringBefore("private fun refuse")
        for (step in listOf(
            "ClientConfiguration.parse(AndroidManagedConfig.clientMode(this))",
            "MobileClientDatapath(config.datapathJson())", "descriptorOf(vpn)",
            "started.start()", "watchNetworks(started, handler)", "probeForever(started, handler)",
        )) assertTrue("onStartCommand lost $step", start.contains(step))
        assertTrue(service.contains("override val fd: Int get() = vpn.fd"))
        assertTrue(service.substringAfter("override fun onDestroy").contains("running.stop()"))
        assertTrue("names must be looked up through the tunnel", service.contains("config.dnsServers.forEach { addDnsServer(it) }"))
        val pin = service.substringAfter("private fun pin(").substringBefore("private fun watchNetworks")
        assertTrue("a leg must stay out of its own tunnel", pin.contains("if (!protect(socket)) throw"))
        assertTrue("a leg must stay on its network", pin.contains("network.bindSocket("))
        assertTrue(source("MobileClientDatapath").contains("client.attachTunnel(fd.toLong())"))
    }

    @Test
    fun `the relay does not know client mode`() {
        for (file in listOf("RelayService", "RelayConfiguration")) {
            val text = source(file)
            for (name in listOf("ClientTunnel", "ClientConfiguration", "clientMode")) {
                assertFalse("$file names $name", text.contains(name))
            }
        }
        assertTrue(ManagedConfig.KEYS.contains(ManagedConfig.KEY_CLIENT_MODE))
        assertTrue(projectFile("app/src/main/res/xml/app_restrictions.xml").readText().contains("\"clientMode\""))
    }

    private fun source(name: String) = projectFile("app/src/main/java/app/zippie/companion/$name.kt").readText()

    private fun projectFile(path: String): File =
        generateSequence(File("").absoluteFile) { it.parentFile }.map { File(it, path) }.first { it.isFile }
}
