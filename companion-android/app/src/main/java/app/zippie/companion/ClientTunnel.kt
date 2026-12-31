package app.zippie.companion

/** The two ways out that a phone has. The ids are the ones the iPhone uses. */
enum class ClientLeg(val pathId: Int, val label: String) {
    WIFI(1, "wifi"),
    CELLULAR(2, "cellular"),
}

/** The Go client as this app uses it. A seam, because its native library does
 *  not load in a JVM test. Every call may throw. */
interface ClientDatapath {
    fun start()
    fun attachTunnel(fd: Int)
    fun addLeg(leg: ClientLeg, remote: String, pin: (Int) -> Unit)
    fun removeLeg(leg: ClientLeg)
    fun probe()
    fun stop()
}

/** The descriptor of the VPN. */
interface TunnelDescriptor {
    val fd: Int
    fun close()
}

/**
 * Joins the VPN of this phone to the Go datapath, and keeps one leg on each
 * network the phone has. [N] is Android's `Network`; see [ZippieVpnService].
 *
 * Not safe for use from two threads. The service runs all of it on one worker,
 * because looking up home waits on the network.
 */
class ClientTunnel<N : Any>(
    private val config: ClientConfiguration,
    private val datapath: ClientDatapath,
    private val tunnel: TunnelDescriptor,
    private val lookUp: (network: N, host: String) -> String,
    private val pin: (network: N, socket: Int) -> Unit,
    private val log: (String, Throwable?) -> Unit,
) {
    private val networks = mutableMapOf<ClientLeg, N>()
    private val carrying = mutableMapOf<ClientLeg, N>()
    private val waits = mutableMapOf<ClientLeg, Int>()
    private var stopped = false

    /** Throws when the tunnel cannot reach the datapath. Both are closed then:
     *  a VPN that is up and drops every packet takes the phone off the net. */
    fun start() {
        try {
            datapath.start()
            datapath.attachTunnel(tunnel.fd)
        } catch (e: Exception) {
            stop()
            throw e
        }
    }

    fun networkUp(leg: ClientLeg, network: N) {
        if (stopped || networks[leg] == network) return
        networks[leg] = network
        attach(leg, network)
    }

    /** Ignores a network that a newer one has replaced already. */
    fun networkLost(leg: ClientLeg, network: N) {
        if (stopped || networks[leg] != network) return
        networks.remove(leg)
        waits.remove(leg)
        if (carrying.remove(leg) != null) datapath.removeLeg(leg)
        log("client leg ${leg.label} is gone", null)
    }

    /** Every [PROBE_EVERY_MS]. Home answers a probe, and that is how the
     *  datapath knows which legs carry. */
    fun probe() {
        if (stopped) return
        for ((leg, network) in networks) {
            if (carrying[leg] == network) continue
            val left = waits.getOrDefault(leg, 0) - 1
            if (left > 0) waits[leg] = left else attach(leg, network)
        }
        datapath.probe()
    }

    /** The datapath first: it must not read a descriptor whose number another
     *  file has got in the meantime. */
    fun stop() {
        if (stopped) return
        stopped = true
        try {
            datapath.stop()
        } finally {
            tunnel.close()
        }
    }

    private fun attach(leg: ClientLeg, network: N) {
        // The old leg is on a network that is no longer this one's.
        if (carrying.remove(leg) != null) datapath.removeLeg(leg)
        try {
            val home = lookUp(network, config.homeHost)
            datapath.addLeg(leg, "$home:${config.homePort}") { socket -> pin(network, socket) }
            carrying[leg] = network
            waits.remove(leg)
            log("client leg ${leg.label} is up", null)
        } catch (e: Exception) {
            // The other leg may carry, so one failure ends nothing. Not tried
            // again at once: a look-up that fails also holds up the probes.
            waits[leg] = RETRY_AFTER_PROBES
            log("client leg ${leg.label} did not come up", e)
        }
    }

    companion object {
        const val PROBE_EVERY_MS = 2_000L
        const val RETRY_AFTER_PROBES = 15
    }
}
