package app.zippie.companion

import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.VpnService
import android.os.Handler
import android.os.HandlerThread
import android.os.ParcelFileDescriptor
import android.util.Log
import java.io.IOException
import java.net.Inet4Address
import java.net.UnknownHostException

/**
 * CLIENT mode: capture THIS phone's traffic and bond its own wifi + cellular
 * back to the home lab. The iOS twin is ClientTunnel.swift, an
 * NEPacketTunnelProvider configured to capture (ADR 0022) - the opposite of
 * the inert contributor tunnel.
 *
 * This class holds only what needs Android. The order of things is in
 * [ClientTunnel], and the packets are the Go core's.
 *
 * Notes that are decisions, not placeholders:
 *
 *  - NO BYPASS/SPLIT-TUNNEL LIST. Zippie exits on the home lab's RESIDENTIAL
 *    address, so services do not flag it as a VPN the way they flag exits
 *    that land in a datacenter. addDisallowedApplication stays available if
 *    one service ever proves the exception.
 *  - setMetered(false): the bond is the phone's primary path in this mode, and
 *    marking it metered makes Android throttle background sync against a link
 *    that may be sitting on unmetered wifi.
 *  - Address space must not collide with the tailnet (100.64.0.0/10) OR with
 *    carrier CGNAT, which lives in the same range. See ADR 0022.
 */
class ZippieVpnService : VpnService() {

    private companion object {
        const val TAG = "ZippieVpn"
    }

    /** Set while the tunnel is up. Everything of [ClientTunnel] runs on it. */
    private var worker: Handler? = null
    private var tunnel: ClientTunnel<Network>? = null
    private val callbacks = mutableListOf<ConnectivityManager.NetworkCallback>()

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (tunnel != null) return START_STICKY
        val config = ClientConfiguration.parse(AndroidManagedConfig.clientMode(this)).getOrElse {
            return refuse("client mode is not set up: ${it.message}")
        }
        val datapath = try {
            MobileClientDatapath(config.datapathJson())
        } catch (e: Exception) {
            return refuse("the datapath did not take the configuration", e)
        } catch (e: LinkageError) {
            return refuse("the datapath did not load", e)
        }
        val vpn = establish(config)
        if (vpn == null) {
            datapath.stop()
            return refuse("VpnService.establish returned null; consent may be missing")
        }
        val started = ClientTunnel<Network>(
            config, datapath, descriptorOf(vpn),
            lookUp = { network, host ->
                network.getAllByName(host).firstOrNull { it is Inet4Address }?.hostAddress
                    ?: throw UnknownHostException("home has no IPv4 address")
            },
            pin = ::pin,
            log = { what, e -> Log.w(TAG, what, e) },
        )
        try {
            started.start()
        } catch (e: Exception) {
            return refuse("the tunnel did not reach the datapath", e)
        }
        tunnel = started
        val thread = HandlerThread("zippie-client").apply { start() }
        val handler = Handler(thread.looper)
        worker = handler
        watchNetworks(started, handler)
        probeForever(started, handler)
        Log.i(TAG, "tunnel up and joined to the datapath")
        return START_STICKY
    }

    private fun refuse(why: String, e: Throwable? = null): Int {
        Log.e(TAG, "refusing to start: $why", e)
        stopSelf()
        return START_NOT_STICKY
    }

    private fun establish(config: ClientConfiguration): ParcelFileDescriptor? =
        Builder()
            .setSession("Zippie")
            .addAddress(config.tunnelAddress, 32)
            // Capture everything. This is what makes it CLIENT mode.
            .addRoute("0.0.0.0", 0)
            // The tailnet and the home site bands must resolve through home,
            // which is what lets a phone reach tailnet nodes while zippie holds
            // Android's (and iOS's) single tunnel slot - see #2252.
            .addRoute("100.64.0.0", 10)
            .apply { config.dnsServers.forEach { addDnsServer(it) } }
            .setMtu(1280 - 29)   // smallest leg MTU minus the v3 header
            .setBlocking(false)
            .setMetered(false)
            .establish()

    private fun descriptorOf(vpn: ParcelFileDescriptor) = object : TunnelDescriptor {
        override val fd: Int get() = vpn.fd
        override fun close() = vpn.close()
    }

    /**
     * Keeps a leg's socket out of the tunnel it feeds, then ties it to the
     * network of the leg. Without the first the datapath would carry its own
     * packets in a circle; without the second both legs would take one way out.
     */
    private fun pin(network: Network, socket: Int) {
        if (!protect(socket)) throw IOException("Android did not exempt the socket from the VPN")
        ParcelFileDescriptor.fromFd(socket).use { network.bindSocket(it.fileDescriptor) }
    }

    /**
     * Wifi is only observed, and only once Android has found the internet behind
     * it: a login page answers every look-up with its own address. Cellular is
     * asked for, because Android turns it off while wifi is there.
     */
    private fun watchNetworks(tunnel: ClientTunnel<Network>, handler: Handler) {
        val cm = getSystemService(ConnectivityManager::class.java)
        val wifi = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .addCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
            .build()
        val cellular = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_CELLULAR)
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        cm.registerNetworkCallback(wifi, watch(tunnel, ClientLeg.WIFI), handler)
        cm.requestNetwork(cellular, watch(tunnel, ClientLeg.CELLULAR), handler)
    }

    private fun watch(tunnel: ClientTunnel<Network>, leg: ClientLeg) =
        object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = tunnel.networkUp(leg, network)
            override fun onLost(network: Network) = tunnel.networkLost(leg, network)
        }.also { callbacks += it }

    private fun probeForever(tunnel: ClientTunnel<Network>, handler: Handler) {
        handler.post(object : Runnable {
            override fun run() {
                tunnel.probe()
                handler.postDelayed(this, ClientTunnel.PROBE_EVERY_MS)
            }
        })
    }

    override fun onDestroy() {
        val cm = getSystemService(ConnectivityManager::class.java)
        callbacks.forEach { cm.unregisterNetworkCallback(it) }
        callbacks.clear()
        val running = tunnel
        val handler = worker
        tunnel = null
        worker = null
        if (running != null && handler != null) {
            // On the worker, after whatever it is doing, and never waited for
            // here: a look-up may hold it for seconds, and this is the main thread.
            handler.removeCallbacksAndMessages(null)
            handler.post {
                running.stop()
                handler.looper.quitSafely()
            }
        }
        super.onDestroy()
    }
}
