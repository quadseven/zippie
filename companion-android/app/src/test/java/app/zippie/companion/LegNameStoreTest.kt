package app.zippie.companion

import android.content.Context
import android.content.ContextWrapper
import android.content.SharedPreferences
import java.io.File
import java.lang.reflect.Proxy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The screens read the leg name from the store the service mints it in
 * (zippie#702).
 *
 * THE DEFECT. The service minted into device-protected storage and the screen
 * read the storage that follows the lock state. On an unlocked phone those are
 * two stores, so a phone that was announcing itself said it had no name.
 */
class LegNameStoreTest {

    /** A store that remembers strings, and counts the writes. */
    private class Store {
        val values = mutableMapOf<String, String?>()
        var writes = 0

        val prefs: SharedPreferences = Proxy.newProxyInstance(
            SharedPreferences::class.java.classLoader, arrayOf(SharedPreferences::class.java),
        ) { _, method, args ->
            when (method.name) {
                "getString" -> values[args[0] as String] ?: args[1]
                "edit" -> editor()
                else -> error("unexpected ${method.name}")
            }
        } as SharedPreferences

        private fun editor(): SharedPreferences.Editor {
            lateinit var self: SharedPreferences.Editor
            self = Proxy.newProxyInstance(
                SharedPreferences::class.java.classLoader, arrayOf(SharedPreferences.Editor::class.java),
            ) { _, method, args ->
                when (method.name) {
                    "putString" -> { values[args[0] as String] = args[1] as String?; writes++; self }
                    "apply" -> null
                    else -> error("unexpected ${method.name}")
                }
            } as SharedPreferences.Editor
            return self
        }
    }

    /** An unlocked phone: both storages are readable and they are different. */
    private class Phone : ContextWrapper(null) {
        val credential = Store()
        val deviceProtected = Store()

        private inner class Protected : ContextWrapper(null) {
            override fun getSharedPreferences(name: String, mode: Int) = deviceProtected.prefs
        }

        override fun getApplicationContext(): Context = this
        override fun createDeviceProtectedStorageContext(): Context = Protected()
        override fun getSharedPreferences(name: String, mode: Int) = credential.prefs
    }

    @Test
    fun `the screen reads the name the service minted`() {
        val phone = Phone()
        val minted = LegNameStore.resolve(phone, "Phone 8")
        assertTrue("minted $minted", Regex("^phone-8-[0-9a-f]{4}$").matches(minted))
        assertEquals(minted, LegNameStore.read(phone))
    }

    @Test
    fun `a name left in the other store is not this phone's name`() {
        val phone = Phone()
        phone.credential.values["legName"] = "phone-8-0ld1"
        assertNull(LegNameStore.read(phone))
    }

    @Test
    fun `reading never mints a name`() {
        val phone = Phone()
        assertNull(LegNameStore.read(phone))
        assertEquals(0, phone.deviceProtected.writes)
        assertEquals(0, phone.credential.writes)
    }

    /** The service replaces a name the router would refuse, so showing it would
     *  show a name that is never announced. */
    @Test
    fun `a stored name the router would refuse is not shown`() {
        val phone = Phone()
        phone.deviceProtected.values["legName"] = "Not A Leg Name"
        assertNull(LegNameStore.read(phone))
    }

    private fun code(name: String): String =
        File("src/main/java/app/zippie/companion/$name").readText()
            .replace(Regex("""/\*.*?\*/""", RegexOption.DOT_MATCHES_ALL), "")
            .lineSequence().joinToString("\n") { it.substringBefore("//") }

    /** The reader and the writer meet in one function, and nobody goes round it. */
    @Test
    fun `the service and both screens go through the one store`() {
        assertTrue(code("RelayService.kt").contains("LegNameStore.resolve(this, Build.MODEL)"))
        assertTrue(code("BondViewModel.kt").contains("LegNameStore.read(context)"))

        val measurer = code("DiagnosticsMeasurer.kt")
        assertTrue(measurer.contains("val legName = LegNameStore.read(context)"))
        val built = Regex("""\bDiagnostics\(\s*""").findAll(measurer).toList()
        assertTrue("the measurer builds no Diagnostics", built.isNotEmpty())
        for (at in built) {
            assertTrue(
                "every Diagnostics it returns must carry the name",
                measurer.substring(at.range.last + 1).startsWith("legName = legName,"),
            )
        }

        val direct = Regex("""LegName\.(KEY|resolve|stored)\b""")
        for (file in File("src/main/java/app/zippie/companion").listFiles { f -> f.extension == "kt" }!!) {
            if (file.name == "LegName.kt") continue
            assertFalse("${file.name} must use LegNameStore", direct.containsMatchIn(code(file.name)))
        }
    }
}
