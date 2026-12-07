package app.zippie.companion

import android.net.Network
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.security.SecureRandom

/**
 * One DNS exchange over ONE route, as the resolver needs it: names in, answer
 * values out.
 *
 * An interface rather than a direct `Network` call so the resolution rules
 * (which query comes first, what is cached, when a name is cleared) are provable
 * on the JVM with a fake, with no Android framework and no radio. The real route
 * is [CellularDnsRoute].
 */
fun interface IspRoute {
    /** The answer values to one query, or an empty list when nothing answered. */
    fun query(name: String, qtype: Int): List<String>
}

/**
 * DNS over the given Android [Network], for the cellular uplink.
 *
 * PER SOCKET, NEVER PER PROCESS. `Network.bindSocket` pins this one datagram
 * socket to the cellular network, exactly as the relay pins its own sockets
 * (RelayService.requestCellular). Binding the whole process would send the
 * announcer's LAN console request, and the leg socket's replies, out of the
 * modem as well, which is the cold-boot deadlock #168 describes.
 *
 * A FRESH SOCKET PER QUERY, closed in a finally. A resolver query is rare (a
 * handful per refresh, minutes apart), and a long-lived socket would have to be
 * closed and rebuilt whenever the network changed anyway.
 *
 * THE RESOLVER IS A NUMBER, so this needs no Android DNS stack: the query goes
 * to the OpenDNS address the router side uses, and `myip.opendns.com` answered
 * by it is this phone's public address as the carrier presents it.
 */
class CellularDnsRoute(private val network: Network) : IspRoute {
    override fun query(name: String, qtype: Int): List<String> {
        val id = RANDOM.nextInt(0x10000)
        val request = IspDns.query(id, name, qtype)
        val socket = DatagramSocket()
        return try {
            network.bindSocket(socket)
            socket.soTimeout = TIMEOUT_MS
            val resolver = InetAddress.getByName(ISP_DNS_SERVER)
            socket.send(DatagramPacket(request, request.size, InetSocketAddress(resolver, DNS_PORT)))
            val buffer = ByteArray(MAX_REPLY)
            val reply = DatagramPacket(buffer, buffer.size)
            socket.receive(reply)
            // Anything on the path can answer a UDP query. A reply that did
            // not come from the resolver we asked is not an answer.
            if (reply.address != resolver || reply.port != DNS_PORT) {
                emptyList()
            } else {
                IspDns.answers(buffer.copyOfRange(0, reply.length), id, name, qtype)
            }
        } catch (e: Exception) {
            // A timeout, a dead radio or a refused bind all mean the same
            // thing here: no name this round. The caller clears the stale one.
            emptyList()
        } finally {
            socket.close()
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

/**
 * Names the provider behind the cellular uplink, off the announce path.
 *
 * WHY IT IS ASYNCHRONOUS. The announce renewal is a 15 second lease clock
 * (LegAnnouncer.RENEW_INTERVAL_MS); DNS can take a second or more, or fail
 * slowly. [name] is read by the announce loop and never blocks, and every
 * lookup runs on a thread from [threadFactory]. A slow resolver therefore costs
 * at most a stale name, never a missed renewal.
 *
 * INDEPENDENT OF RENEWAL. Refreshes are scheduled by [onRoute] (the radio came
 * up) and [update] (the service's heartbeat), not by the announce loop, so a
 * failed renewal cannot stop discovery and a failed lookup cannot delay one.
 *
 * CACHED BY PUBLIC IP, AND CLEARED WHEN THAT IS NO LONGER TRUE. The provider
 * behind an address does not change, so one lookup per public IP is enough. A
 * changed public IP, a lost route or a failed lookup clears the displayed name
 * at once rather than showing yesterday's provider on today's uplink.
 */
class IspResolver(
    private val clock: () -> Long = System::currentTimeMillis,
    private val refreshIntervalMs: Long = REFRESH_INTERVAL_MS,
    private val threadFactory: (Runnable) -> Thread = { runnable ->
        Thread(runnable, "zippie-isp-name").apply { isDaemon = true }
    },
) {
    @Volatile private var route: IspRoute? = null
    @Volatile private var name: String? = null
    @Volatile private var seenPublicIp: String? = null

    private val cache = mutableMapOf<String, String>()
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
     * announce loop on purpose.
     */
    fun update(): String? {
        synchronized(lock) {
            if (route != null && (pending || clock() - lastRefreshMs >= refreshIntervalMs)) {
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
                pending = true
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
    }
}
