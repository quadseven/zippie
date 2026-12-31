package app.zippie.companion

import android.net.Network
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.security.SecureRandom

/** Query one record type through a specific uplink. */
fun interface IspRoute {
    /** An empty list represents an absent answer, including a socket timeout. */
    fun query(name: String, qtype: Int): List<String>
}

/** Pin DNS per socket so console posts can still use the local wireless network. */
class CellularDnsRoute(private val network: Network) : IspRoute {
    override fun query(name: String, qtype: Int): List<String> {
        val id = RANDOM.nextInt(0x10000)
        val request = IspDns.query(id, name, qtype)
        return try {
            DatagramSocket().use { socket ->
                network.bindSocket(socket)
                socket.soTimeout = TIMEOUT_MS
                val resolver = InetAddress.getByName(ISP_DNS_SERVER)
                // A connected datagram socket only receives from this peer.
                socket.connect(resolver, DNS_PORT)
                socket.send(DatagramPacket(request, request.size))
                val buffer = ByteArray(MAX_REPLY)
                val reply = DatagramPacket(buffer, buffer.size)
                socket.receive(reply)
                IspDns.answers(buffer.copyOfRange(0, reply.length), id, name, qtype)
            }
        } catch (_: IOException) {
            // The active cellular network may disappear between queries.
            emptyList()
        } catch (_: IllegalArgumentException) {
            // A malformed DNS packet cannot supply a display label.
            emptyList()
        } catch (_: SecurityException) {
            // Network access may have been revoked.
            emptyList()
        }
    }

    companion object {
        const val ISP_DNS_SERVER = "208.67.222.222"
        const val DNS_PORT = 53
        const val TIMEOUT_MS = 1_000
        private const val MAX_REPLY = 4096
        private val RANDOM = SecureRandom()
    }
}

/** A single lookup runs at a time. A handover queues the newest route and
 * invalidates any late reply. Announcements only read the volatile name. */
class IspResolver(
    private val clock: () -> Long = android.os.SystemClock::elapsedRealtime,
    private val refreshIntervalMs: Long = REFRESH_INTERVAL_MS,
    private val idleRefreshIntervalMs: Long = IDLE_REFRESH_INTERVAL_MS,
    private val threadFactory: (Runnable) -> Thread = { runnable ->
        Thread(runnable, "zippie-isp-name").apply { isDaemon = true }
    },
) {
    private var route: IspRoute? = null
    @Volatile private var name: String? = null
    private var seenPublicIp: String? = null

    private val cache = object : LinkedHashMap<String, String>() {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, String>?) = size > 32
    }
    private val lock = Any()
    private var running = false
    private var pending = false

    // Counted from construction, so the first interval arithmetic cannot
    // overflow on a sentinel value.
    private var lastRefreshMs = clock()

    /** The last resolved provider name, or null. Never does DNS itself. */
    fun name(): String? = name

    /**
     * The cellular route came up, changed or went away (null). Never blocks.
     *
     * A new network means a new public address, so the old name is dropped
     * before anything is looked up.
     */
    fun onRoute(route: IspRoute?) {
        synchronized(lock) {
            if (this.route === route) return
            this.route = route
            name = null
            seenPublicIp = null
            pending = route != null
        }
        start()
    }

    /**
     * Ask for a refresh when one is due. Returns at once with the current name.
     *
     * Called from the service heartbeat, which is a different thread from the
     * announce loop on purpose. An [idle] leg asks less often (zippie#911). A
     * new route is looked up at once either way, and as long as there is no
     * name the ordinary interval holds.
     */
    fun update(idle: Boolean = false): String? {
        val interval = if (idle && name != null) idleRefreshIntervalMs else refreshIntervalMs
        synchronized(lock) {
            if (route != null && (pending || clock() - lastRefreshMs >= interval)) {
                pending = true
            }
        }
        start()
        return name
    }

    private fun start() {
        var runnable: Runnable? = null
        synchronized(lock) {
            if (!running && pending) {
                val active = route
                if (active != null) {
                    running = true
                    pending = false
                    lastRefreshMs = clock()
                    runnable = Runnable { refresh(active) }
                }
            }
        }
        val work = runnable ?: return
        try {
            threadFactory(work).start()
        } catch (e: RuntimeException) {
            // No thread is no name this round, but the next update retries.
            synchronized(lock) {
                running = false
                pending = route != null
                name = null
            }
        }
    }

    private fun refresh(route: IspRoute) {
        try {
            val publicIp = IspDns.firstIpv4(route.query(PUBLIC_IP_NAME, IspDns.TYPE_A))
            if (publicIp == null) {
                clear(route)
                return
            }
            synchronized(lock) {
                if (this.route !== route) return
                if (publicIp != seenPublicIp) {
                    seenPublicIp = publicIp
                    name = null
                }
                val cached = cache[publicIp]
                if (cached != null) {
                    name = cached
                    return
                }
            }
            val resolved = reverseDns(route, publicIp) ?: teamCymru(route, publicIp)
            synchronized(lock) {
                if (this.route !== route) return
                if (resolved != null) {
                    cache[publicIp] = resolved
                    name = resolved
                } else {
                    name = null
                }
            }
        } finally {
            synchronized(lock) { running = false }
            // A route that changed while this ran wants its own lookup.
            start()
        }
    }

    private fun clear(route: IspRoute) {
        synchronized(lock) {
            if (this.route !== route) return
            name = null
            seenPublicIp = null
        }
    }

    /** PTR first: it costs one query and usually carries the brand already. */
    private fun reverseDns(route: IspRoute, publicIp: String): String? {
        val reverse = publicIp.split(".").reversed().joinToString(".") + ".in-addr.arpa"
        return route.query(reverse, IspDns.TYPE_PTR).firstNotNullOfOrNull { IspDns.providerFromPtr(it) }
    }

    /**
     * The Team Cymru fallback: the origin record names the ASN for this
     * address, and the ASN record names its holder. Both records are validated
     * against the address and ASN asked for, so a resolver that answers with
     * somebody else's data yields no name.
     */
    private fun teamCymru(route: IspRoute, publicIp: String): String? {
        val origin = publicIp.split(".").reversed().joinToString(".") + ".origin.asn.cymru.com"
        val queried = mutableSetOf<String>()
        for (answer in route.query(origin, IspDns.TYPE_TXT)) {
            if (queried.size >= 3) break
            val asn = IspDns.originAsn(answer, publicIp) ?: continue
            if (!queried.add(asn)) continue
            for (asnAnswer in route.query("AS$asn.asn.cymru.com", IspDns.TYPE_TXT)) {
                IspDns.providerFromCymru(asnAnswer, asn)?.let { return it }
            }
        }
        return null
    }

    companion object {
        const val PUBLIC_IP_NAME = "myip.opendns.com"

        /** Five minutes: an ISP name is display-only and changes rarely. */
        const val REFRESH_INTERVAL_MS = 300_000L
        const val IDLE_REFRESH_INTERVAL_MS = 900_000L
    }
}
