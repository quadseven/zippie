package app.zippie.companion

import java.io.File
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Where the ISP resolver's route comes from, pinned as text.
 *
 * The unit tests prove what the resolver does with a route. Only the wiring can
 * get it wrong in the ways that matter here: taking the route from the wifi
 * callback instead of the cellular one, binding the whole process instead of
 * one socket, or resolving the name inside the announce loop. The first two are
 * silent on a device (a name appears, from the wrong network, or the announce
 * goes out of the modem), so they are checked here.
 */
class IspWiringTest {

    private fun source(name: String): String {
        var directory: File? = File("").absoluteFile
        while (directory != null) {
            val file = File(directory, "app/src/main/java/app/zippie/companion/$name.kt")
            if (file.isFile) return file.readText()
            directory = directory.parentFile
        }
        error("source not found: $name")
    }

    @Test
    fun `the isp route is the cellular network and never the whole process`() {
        val relay = source("RelayService")
        val cellular =
            relay.substringAfter("private fun registerCellularCallbackLocked(")
                .substringBefore("private fun reRequestCellular(")
        // By way of the watch, once it is known that this network may be used.
        assertTrue(cellular.contains("roamingWatch.available(network)"))
        assertTrue(cellular.contains("onRoamingChanged()"))
        val changed =
            relay.substringAfter("private fun onRoamingChanged() {").substringBefore("\n    }")
        assertTrue(changed.contains("val network = roamingWatch.network"))
        assertTrue(
            "the cellular network is not handed to the resolver",
            changed.contains("CellularDnsRoute(network) else null"),
        )

        val request =
            relay.substringAfter("private fun buildCellularController(")
                .substringBefore("private fun pumpUp(")
        assertTrue(
            "a lost cellular network does not clear the resolver",
            request.contains("ispResolver.onRoute(null)"),
        )

        assertTrue(cellular.contains("controller.onAvailable(network)"))
        assertTrue(relay.contains("addTransportType(NetworkCapabilities.TRANSPORT_CELLULAR)"))
        val dns = source("IspResolver")
        assertTrue(dns.contains("network.bindSocket(socket)"))
        assertTrue(dns.contains("socket.soTimeout = TIMEOUT_MS"))
        assertTrue(CellularDnsRoute.TIMEOUT_MS in 1 until LegAnnouncer.RENEW_INTERVAL_MS)
        assertFalse(dns.contains("TRANSPORT_WIFI"))
        for (text in listOf(relay, source("IspResolver"))) {
            assertFalse(
                "the process is bound to a network somewhere",
                text.contains("bindProcessToNetwork("),
            )
        }
    }

    @Test
    fun `the heartbeat refreshes discovery and the announce only reads it`() {
        val relay = source("RelayService")
        val heartbeat =
            relay.substringAfter("private fun startHeartbeat()").substringBefore("private fun note(")
        assertTrue("discovery does not run from the heartbeat", heartbeat.contains("ispResolver.update(pace.idle)"))

        val announcing =
            relay.substringAfter("private fun startAnnouncing()")
                .substringBefore("internal fun recoverAnnounceIfUnlocked")
        assertTrue(
            "the announcer is not given the resolver's name",
            announcing.contains("ispName = { ispResolver.name() }"),
        )
        assertFalse(
            "the announce path resolves the name itself",
            announcing.contains("CellularDnsRoute"),
        )
    }
}
