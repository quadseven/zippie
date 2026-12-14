package app.zippie.companion

import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Unit tests for in-app endpoint validation, locked-boot mirroring, token
 * preservation, MDM precedence, and XML/source wiring on the Android Relay tab.
 */
class BondViewModelEndpointConfigTest {

    @Test
    fun `validateEndpointSettings rejects blank homeHost`() {
        val result = validateEndpointSettings(
            homeHost = "   ",
            homePortRaw = "51902",
            consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
        )
        assertTrue(result is EndpointValidation.Invalid)
        assertEquals("Home host cannot be empty.", (result as EndpointValidation.Invalid).message)
    }

    @Test
    fun `validateEndpointSettings rejects out of range and non-numeric homePort`() {
        for (badPort in listOf("", "0", "-1", "65536", "70000", "abc")) {
            val result = validateEndpointSettings(
                homeHost = "home.example",
                homePortRaw = badPort,
                consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
            )
            assertTrue("expected invalid for port $badPort", result is EndpointValidation.Invalid)
            assertEquals(
                "Home port must be between 1 and 65535.",
                (result as EndpointValidation.Invalid).message,
            )
        }
    }

    @Test
    fun `validateEndpointSettings rejects public IPs hostnames and invalid ports in consoleLanHost`() {
        for (badConsole in listOf(
            "",
            "8.8.8.8:8787",
            "203.0.113.5:8787",
            "router.example.com:8787",
            "192.169.0.1:8787",
            "172.32.0.1:8787",
            "192.168.8.1", // leak-guard-allow: standard GL-MT3000 LAN test literal
            "192.168.8.1:0", // leak-guard-allow: standard GL-MT3000 LAN test literal
            "192.168.8.1:65536", // leak-guard-allow: standard GL-MT3000 LAN test literal
        )) {
            val result = validateEndpointSettings(
                homeHost = "home.example",
                homePortRaw = "51902",
                consoleLanHost = badConsole,
            )
            assertTrue("expected invalid for console $badConsole", result is EndpointValidation.Invalid)
        }
    }

    @Test
    fun `validateEndpointSettings accepts standard travel router LAN addresses`() {
        val mt3000 = validateEndpointSettings(
            homeHost = " home.example ",
            homePortRaw = " 51902 ",
            consoleLanHost = " 192.168.8.1:8787 ", // leak-guard-allow: standard GL-MT3000 LAN test literal
        )
        assertEquals(
            EndpointValidation.Valid(
                homeHost = "home.example",
                homePort = 51902,
                consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
            ),
            mt3000,
        )

        val openwrt = validateEndpointSettings(
            homeHost = "home.example",
            homePortRaw = "51903",
            consoleLanHost = "192.168.1.1:8787", // leak-guard-allow: standard OpenWrt LAN test literal
        )
        assertEquals(
            EndpointValidation.Valid(
                homeHost = "home.example",
                homePort = 51903,
                consoleLanHost = "192.168.1.1:8787", // leak-guard-allow: standard OpenWrt LAN test literal
            ),
            openwrt,
        )
    }

    @Test
    fun `saveValidatedEndpoints preserves announceToken mirrors for locked boot and refreshes`() {
        val existing = RelayConfiguration(
            listenPort = 51999,
            homeHost = "",
            homePort = 51902,
            consoleLanHost = "",
            consoleUrl = "https://console.example/api/status",
            dailyBudgetBytes = 1_000_000L,
            monthlyBudgetBytes = 5_000_000L,
            announceToken = "existing-secret-token",
        )
        val valid = validateEndpointSettings(
            homeHost = "home.example",
            homePortRaw = "51904",
            consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
        ) as EndpointValidation.Valid

        var saved: RelayConfiguration? = null
        val events = mutableListOf<String>()

        val result = saveValidatedEndpoints(
            valid = valid,
            loadStored = { existing },
            saveConfig = { cfg ->
                saved = cfg
                events.add("save")
            },
            mirrorForLockedBoot = { events.add("mirror") },
            triggerRefresh = { events.add("refresh") },
        )

        val expected = RelayConfiguration(
            listenPort = 51999,
            homeHost = "home.example",
            homePort = 51904,
            consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
            consoleUrl = "https://console.example/api/status",
            dailyBudgetBytes = 1_000_000L,
            monthlyBudgetBytes = 5_000_000L,
            announceToken = "existing-secret-token",
        )
        assertEquals(expected, result)
        assertEquals(expected, saved)
        assertEquals(listOf("save", "mirror", "refresh"), events)
        assertTrue("validated config must pass RelayService validation", result.validated().isSuccess)
    }

    @Test
    fun `MDM precedence still overrides locally saved endpoint settings`() {
        val local = RelayConfiguration(
            homeHost = "local.example",
            homePort = 51902,
            consoleLanHost = "192.168.8.1:8787", // leak-guard-allow: standard GL-MT3000 LAN test literal
            announceToken = "local-token",
        )
        val merged = ManagedConfig.merge(
            local,
            mapOf(
                ManagedConfig.KEY_HOME_HOST to "managed.example",
                ManagedConfig.KEY_CONSOLE_LAN_HOST to "192.168.1.1:8787", // leak-guard-allow: standard OpenWrt LAN test literal
            ),
        )
        assertEquals("managed.example", merged.homeHost)
        assertEquals("192.168.1.1:8787", merged.consoleLanHost) // leak-guard-allow: standard OpenWrt LAN test literal
        assertEquals(51902, merged.homePort)
        assertEquals("local-token", merged.announceToken)
    }

    @Test
    fun `network security config permits standard travel router LAN hosts without global cleartext`() {
        val xml = projectFile("app/src/main/res/xml/network_security_config.xml").readText()
        assertTrue(xml.contains("""<base-config cleartextTrafficPermitted="false" />"""))
        assertFalse(xml.contains("""<base-config cleartextTrafficPermitted="true""""))
        assertTrue(xml.contains(">10.20.0.1<")) // leak-guard-allow: standard default LAN test literal
        assertTrue(xml.contains(">192.168.8.1<")) // leak-guard-allow: standard GL-MT3000 LAN test literal
        assertTrue(xml.contains(">192.168.1.1<")) // leak-guard-allow: standard OpenWrt LAN test literal
        assertTrue(xml.contains(">localhost<"))
        assertTrue(xml.contains(">127.0.0.1<"))
    }

    @Test
    fun `RelayScreen uses state_dir console_token path and wires endpoint inputs`() {
        val screen = projectFile("app/src/main/java/app/zippie/companion/RelayScreen.kt").readText()
        assertFalse(screen.contains("/var/lib/zippie/console_token"))
        assertTrue(screen.contains("<state_dir>/console_token"))
        assertTrue(screen.contains("/etc/zippie/state/console_token"))
        assertTrue(screen.contains("EndpointSettings("))
        assertTrue(screen.contains("Controlled by MDM"))
    }

    private fun projectFile(relativePath: String): File {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val candidate = File(dir, relativePath)
            if (candidate.isFile) return candidate
            dir = dir.parentFile
        }
        error("file not found: $relativePath")
    }
}
