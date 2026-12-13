package app.zippie.companion

import java.io.File
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Source-wiring guards for cellular handover and teardown in [RelayService].
 *
 * Follows the same pattern as [LegSocketPinTest]: strips comments before
 * checking method bodies so warning prose never satisfies a wiring check.
 */
class CellularHandoverWiringTest {

    private val relativePath = "app/src/main/java/app/zippie/companion/RelayService.kt"

    private fun source(): String {
        var dir: File? = File("").absoluteFile
        while (dir != null) {
            val f = File(dir, relativePath)
            if (f.isFile) return f.readText()
            dir = dir.parentFile
        }
        throw AssertionError("cannot find $relativePath - if it moved, move this check with it")
    }

    private fun codeOnly(text: String): String =
        text.replace(Regex("""/\*.*?\*/""", RegexOption.DOT_MATCHES_ALL), "")
            .lineSequence()
            .joinToString("\n") { line -> line.substringBefore("//") }

    private fun body(source: String, signature: String): String {
        val start = source.indexOf(signature)
        assertTrue("$signature is missing from RelayService", start >= 0)
        val rest = source.substring(start + signature.length)
        val end = rest.indexOf("\n    private fun ")
        return if (end < 0) rest else rest.substring(0, end)
    }

    @Test
    fun requestCellularDelegatesOnAvailableAndOnLostWithNetworkToController() {
        val requestBody = codeOnly(body(source(), "private fun requestCellular("))

        assertTrue(
            "requestCellular must pass network from onAvailable to cellular controller",
            requestBody.contains("controller.onAvailable(network)"),
        )
        assertTrue(
            "requestCellular must pass network from onLost to cellular controller so stale " +
                "networks cannot close the active socket during handover",
            requestBody.contains("controller.onLost(network)"),
        )
    }

    @Test
    fun onDestroyStopsCellularControllerBeforeQuittingCallbackThread() {
        val destroyBody = codeOnly(body(source(), "override fun onDestroy("))
        val stopIdx = destroyBody.indexOf("cellularController?.stop()")
        val clearHandlerIdx = destroyBody.indexOf("callbackHandler?.removeCallbacksAndMessages(null)")
        val quitIdx = destroyBody.indexOf("callbackThread?.quitSafely()")

        assertTrue("onDestroy must stop cellularController", stopIdx >= 0)
        assertTrue("onDestroy must clear pending callbackHandler messages", clearHandlerIdx >= 0)
        assertTrue("onDestroy must quit callbackThread", quitIdx >= 0)
        assertTrue(
            "onDestroy must stop cellularController before quitting callbackThread",
            stopIdx < quitIdx,
        )
        assertTrue(
            "onDestroy must clear callbackHandler before quitting callbackThread",
            clearHandlerIdx < quitIdx,
        )
    }
}
