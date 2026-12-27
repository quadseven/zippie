package app.zippie.companion

import java.io.File
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Source-text assertions that every entry point consults the opt-out BEFORE it does
 * work (zippie#522). The decision itself is unit-tested in OptOutTest. These guard
 * against a new entry point, or a reordering, quietly skipping the check.
 *
 * Source-text because the app target has no instrumented test target (#48), the
 * same reason ConfigSourceWiringTest reads source.
 */
class OptOutWiringTest {

    private val main = "companion-android/app/src/main/java/app/zippie/companion/"

    private fun source(relative: String): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, relative)
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        error("cannot find $relative from ${File("").absolutePath}")
    }

    private fun assertBefore(text: String, first: String, second: String, why: String) {
        val a = text.indexOf(first)
        val b = text.indexOf(second)
        assertTrue("$why: '$first' is missing", a >= 0)
        assertTrue("$why: '$second' is missing", b >= 0)
        assertTrue("$why: '$first' must come before '$second'", a < b)
    }

    @Test
    fun `the wake door checks the opt-out before any work`() {
        val wake = source(main + "WakeReceiver.kt")
        assertBefore(wake, "AndroidManagedConfig.optOut(app)", "BootConfigStore.sync(app)",
            "a muster wake must not refresh config on an opted-out phone")
        assertTrue(wake.contains("optedOut = AndroidManagedConfig.optOut(app)"))
    }

    @Test
    fun `boot checks the opt-out first and cancels the retry chain`() {
        val boot = source(main + "BootReceiver.kt")
        assertBefore(boot, "AndroidManagedConfig.optOut(context)", "BootConfigStore.sync(context)",
            "boot must not sync or probe on an opted-out phone")
        assertTrue(boot.contains("fun cancelRetry(context: Context)"))
        assertTrue(boot.contains("FLAG_NO_CREATE"))
    }

    @Test
    fun `the relay service refuses to run and stops when opted out`() {
        val svc = source(main + "RelayService.kt")
        assertBefore(svc, "AndroidManagedConfig.optOut(this)", "if (running) {",
            "a service start must be refused before the running check and the network")
        assertTrue(svc.contains("BootReceiver.cancelRetry(this)"))
        // A muster change mid-run stops the service, and an unrelated change does not.
        assertTrue(svc.contains("if (AndroidManagedConfig.optOut(this) != null) {"))
    }

    @Test
    fun `the activity refuses to start, and the switch cancels retries before it stops`() {
        val act = source(main + "MainActivity.kt")
        assertBefore(act, "AndroidManagedConfig.optOut(this)?.let", "private fun startRelayService",
            "the start path must check the opt-out first")
        assertBefore(act, "BootReceiver.cancelRetry(this)", "stopContributing()\n    }",
            "switching off must cancel the retry chain, then stop")
        assertTrue(act.contains("optedOut = AndroidManagedConfig.optOut(context)"))
    }

    @Test
    fun `the switch persists, defaults on, and the screen shows who holds it`() {
        val conf = source(main + "RelayConfiguration.kt")
        assertTrue(conf.contains("getBoolean(KEY_CONTRIBUTE, true)"))
        assertTrue(
            "the owner switch must persist in device-protected storage for locked boot",
            conf.substringAfter("fun setContributeSwitch(").substringBefore("}")
                .contains("stablePrefs(context)"),
        )
        assertTrue(
            "locked-boot mirroring must migrate legacy KEY_CONTRIBUTE values",
            conf.substringAfter("fun mirrorForLockedBoot(").substringBefore("fun load(")
                .contains("KEY_CONTRIBUTE"),
        )
        val screen = source(main + "RelayScreen.kt")
        assertTrue(screen.contains("ContributeSwitch(onContributeChanged)"))
        assertTrue(screen.contains("optOut = AndroidManagedConfig.optOut(LocalContext.current)"))
        assertTrue(screen.contains("Set by muster."))
    }

    @Test
    fun `the widget reads the opt-out and never draws an off phone as a fault`() {
        val widget = source(main + "RelayWidget.kt")
        assertTrue(widget.contains("optOut = AndroidManagedConfig.optOut(context)"))
        val content = source(main + "WidgetContent.kt")
        assertTrue(content.contains("is RelayVerdict.OffByChoice -> Tone.IDLE"))
    }

    /** #779. Off cancels the check, and only the receiver's own pass armed it, so
     *  a relay switched on again had nothing to bring it back. */
    @Test
    fun `a relay that starts arms its own check, and an opted-out one does not`() {
        val svc = source(main + "RelayService.kt")
        val command = svc.substringAfter("override fun onStartCommand(").substringBefore("// ---- announcing")
        val arm = command.indexOf("BootReceiver.superviseRunningRelay(this)")
        assertTrue("the start does not arm the check", arm > command.indexOf("running = true"))
        assertTrue("the opt-out must be answered first", arm > command.indexOf("AndroidManagedConfig.optOut(this)"))
        assertTrue("a stop must not arm it", arm > command.indexOf("ACTION_STOP"))
        val boot = source(main + "BootReceiver.kt")
        assertTrue(boot.substringAfter("fun superviseRunningRelay(").substringBefore("}")
            .contains("SUPERVISION_ATTEMPT"))
    }
}
