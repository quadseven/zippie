package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * What the resolver asks, in what order, and what it keeps.
 *
 * The route is a fake, so the lookup runs on the JVM with no radio and no
 * Android. The thread factory captures the work instead of running it, which is
 * how "the caller never waits for DNS" is proven rather than assumed.
 */
class IspResolverTest {

    private class FakeRoute : IspRoute {
        var publicIp: String? = "198.51.100.17"
        var ptr = listOf("customer.provider.test")
        var originTxt = listOf("64500 | 198.51.100.0/24 | ZZ | test | 2020-01-01")
        var asnTxt = listOf("64500 | ZZ | test | 2020-01-04 | Example Broadband")
        var slowMs = 0L
        val calls = mutableListOf<Pair<String, Int>>()

        override fun query(name: String, qtype: Int): List<String> {
            calls += name to qtype
            if (slowMs > 0) Thread.sleep(slowMs)
            return when {
                name == IspResolver.PUBLIC_IP_NAME && qtype == IspDns.TYPE_A ->
                    listOfNotNull(publicIp)
                name.endsWith(".in-addr.arpa") && qtype == IspDns.TYPE_PTR -> ptr
                name.endsWith(".origin.asn.cymru.com") && qtype == IspDns.TYPE_TXT -> originTxt
                name.endsWith(".asn.cymru.com") && qtype == IspDns.TYPE_TXT -> asnTxt
                else -> emptyList()
            }
        }
    }

    private val queued = mutableListOf<Runnable>()

    private fun resolver(clock: () -> Long = { 0L }) = IspResolver(
        clock = clock,
        refreshIntervalMs = 300_000,
        threadFactory = { runnable ->
            queued += runnable
            Thread()
        },
    )

    private fun runQueued() {
        while (queued.isNotEmpty()) queued.removeAt(0).run()
    }

    @Test
    fun `reverse dns is used before the cymru fallback`() {
        val route = FakeRoute()
        val resolver = resolver()
        resolver.onRoute(route)
        runQueued()
        assertEquals("Provider", resolver.name())
        assertEquals(listOf(IspDns.TYPE_A, IspDns.TYPE_PTR), route.calls.map { it.second })
    }

    @Test
    fun `cymru supplies the name when reverse dns has none`() {
        val route = FakeRoute().apply { ptr = emptyList() }
        val resolver = resolver()
        resolver.onRoute(route)
        runQueued()
        assertEquals("Example Broadband", resolver.name())
        assertEquals(
            listOf(IspDns.TYPE_A, IspDns.TYPE_PTR, IspDns.TYPE_TXT, IspDns.TYPE_TXT),
            route.calls.map { it.second },
        )
        assertEquals("17.100.51.198.origin.asn.cymru.com", route.calls[2].first)
        assertEquals("AS64500.asn.cymru.com", route.calls[3].first)
    }

    @Test
    fun `names are cached by public ip`() {
        val route = FakeRoute()
        val resolver = resolver()
        resolver.onRoute(route)
        runQueued()
        val afterFirst = route.calls.size

        // The interval has not elapsed, so nothing new is asked at all.
        resolver.update()
        assertTrue("a refresh ran inside the interval", queued.isEmpty())
        assertEquals(afterFirst, route.calls.size)
        assertEquals("Provider", resolver.name())
    }

    @Test
    fun `a changed public ip drops the old name`() {
        var now = 0L
        val route = FakeRoute()
        val resolver = resolver(clock = { now })
        resolver.onRoute(route)
        runQueued()
        assertEquals("Provider", resolver.name())

        now += 300_000
        route.publicIp = "198.51.100.18"
        route.ptr = emptyList()
        route.originTxt = emptyList()
        resolver.update()
        runQueued()
        assertNull(resolver.name())
    }

    @Test
    fun `a failed lookup clears the name`() {
        var now = 0L
        val route = FakeRoute()
        val resolver = resolver(clock = { now })
        resolver.onRoute(route)
        runQueued()
        assertEquals("Provider", resolver.name())

        now += 300_000
        route.publicIp = null
        resolver.update()
        runQueued()
        assertNull(resolver.name())
    }

    @Test
    fun `a lost route clears the name`() {
        val route = FakeRoute()
        val resolver = resolver()
        resolver.onRoute(route)
        runQueued()
        assertEquals("Provider", resolver.name())

        resolver.onRoute(null)
        assertNull(resolver.name())
    }

    @Test
    fun `a slow route never runs on the caller thread`() {
        val route = FakeRoute().apply { slowMs = 10 }
        val resolver = resolver()
        resolver.onRoute(route) // returns at once, nothing queried yet
        assertTrue("the lookup ran on the caller's thread", route.calls.isEmpty())
        assertNull("a name appeared before any lookup", resolver.name())

        runQueued()
        assertEquals("Provider", resolver.name())
    }

    @Test
    fun `no route means no lookup`() {
        val resolver = resolver()
        resolver.onRoute(null)
        resolver.update()
        assertTrue(queued.isEmpty())
    }

    @Test
    fun `an old query cannot repopulate the name after a handover`() {
        val resolver = resolver()
        resolver.onRoute(FakeRoute())
        resolver.onRoute(FakeRoute().apply { ptr = listOf("edge.next.test") })
        queued.removeAt(0).run()
        assertNull(resolver.name())
        runQueued()
        assertEquals("Next", resolver.name())
    }

    @Test
    fun `a cached address only needs a public ip probe on refresh`() {
        var now = 0L
        val route = FakeRoute()
        val resolver = resolver(clock = { now })
        resolver.onRoute(route)
        runQueued()
        route.calls.clear()
        now += 300_000
        resolver.update()
        runQueued()
        assertEquals(listOf(IspResolver.PUBLIC_IP_NAME to IspDns.TYPE_A), route.calls)
        assertEquals("Provider", resolver.name())
    }
}
