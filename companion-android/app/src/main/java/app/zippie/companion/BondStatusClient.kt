package app.zippie.companion

import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineExceptionHandler
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * Reading the router's console.
 *
 * A hand-rolled HttpURLConnection rather than a client library: this app makes
 * exactly one kind of request, to one small router, and a dependency that
 * arrives with its own interceptor stack and a two-page changelog buys nothing
 * here.
 */
sealed class ConsoleResult {
    /**
     * @param rawPayload the console's response body, VERBATIM. Carried rather
     *   than re-encoded because [RelayBondFile] persists the router's own bytes
     *   for a widget to read in a process that never made this call - see that
     *   class's doc for why an encoder here would be a second definition of the
     *   console's shape. Defaulted rather than required so a test can build an
     *   answer without inventing a body; empty means "no payload available",
     *   which [RelayBondFile.publish] treats as nothing worth storing.
     */
    data class Ok(
        val status: BondStatus,
        val fromLocal: Boolean,
        val rawPayload: String = "",
    ) : ConsoleResult()

    /**
     * The message is shown to the operator verbatim. It is often the only clue
     * available - "Cleartext HTTP traffic to 10.20.0.1 not permitted" names a
     * network-security-config mistake that no generic "could not connect" ever
     * would.
     */
    data class Failed(val message: String) : ConsoleResult()
}

/** A console address, and whether reaching it proves we are ON the router's
 *  network. The flag is not decoration: it is the entire basis for choosing
 *  contribute over client mode, because the tailnet address answers from
 *  anywhere on earth. */
data class ConsoleCandidate(val url: String, val isLocal: Boolean)

object BondStatusClient {

    private const val TAG = "BondStatusClient"

    @Volatile
    internal var onBackgroundFailure: (String, Throwable) -> Unit = ::logWarning

    private val ioScope = CoroutineScope(
        SupervisorJob() + Dispatchers.IO + CoroutineExceptionHandler { _, throwable ->
            if (throwable is CancellationException) throw throwable
            onBackgroundFailure("background probe coroutine failed", throwable)
        }
    )

    private fun logWarning(message: String, error: Throwable) {
        try {
            Log.w(TAG, message, error)
        } catch (_: RuntimeException) {
            // android.util.Log is stubbed in plain JVM unit tests.
            System.err.println("$TAG: $message: $error")
        }
    }

    /**
     * @param wifi non-null for a LOCAL candidate, and null for a remote one.
     *   A LAN address must be dialled over wifi even when wifi is unvalidated and
     *   cellular is therefore the default network (#168); a tailnet address must
     *   NOT be, because reaching it over cellular from anywhere is the point of it.
     */
    suspend fun fetch(
        url: String,
        timeoutMs: Int,
        wifi: WifiRoute? = null,
    ): ConsoleResult = suspendCancellableCoroutine { cont ->
        if (!cont.isActive) return@suspendCancellableCoroutine
        val activeConnection = AtomicReference<HttpURLConnection?>(null)
        val cancelled = AtomicBoolean(false)
        val workJob = ioScope.launch {
            try {
                val result = fetchBlocking(url, timeoutMs, wifi, activeConnection, cancelled)
                if (cont.isActive) cont.resume(result)
            } catch (e: CancellationException) {
                if (cont.isActive) cont.cancel(e)
            } catch (t: Throwable) {
                if (cont.isActive) cont.resumeWithException(t)
            }
        }
        cont.invokeOnCancellation {
            cancelled.set(true)
            workJob.cancel()
            activeConnection.getAndSet(null)?.let(::disconnectAsync)
        }
    }

    private fun fetchBlocking(
        url: String,
        timeoutMs: Int,
        wifi: WifiRoute?,
        activeConnection: AtomicReference<HttpURLConnection?>,
        cancelled: AtomicBoolean,
    ): ConsoleResult {
        try {
            if (cancelled.get()) throw CancellationException("probe cancelled")
            val opened = if (wifi != null) {
                wifi.open(url) ?: return ConsoleResult.Failed(
                    // Named exactly, because it sends the operator somewhere
                    // different from a router that did not answer.
                    "no wifi network, so $url cannot be reached"
                )
            } else {
                URL(url).openConnection() as HttpURLConnection
            }
            opened.apply {
                requestMethod = "GET"
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                useCaches = false
                setRequestProperty("Accept", "application/json")
            }
            activeConnection.set(opened)
            if (cancelled.get()) throw CancellationException("probe cancelled")
            val code = opened.responseCode
            if (code != 200) return ConsoleResult.Failed("HTTP $code from $url")
            val body = opened.inputStream.bufferedReader().use { it.readText() }
            return ConsoleResult.Ok(BondStatus.decode(body), fromLocal = false, rawPayload = body)
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            if (cancelled.get()) throw CancellationException("probe cancelled", e)
            return ConsoleResult.Failed(e.message ?: e.javaClass.simpleName)
        } catch (e: RuntimeException) {
            // Covers JSONException (a body that is not the console's) and the
            // SecurityException Android raises for blocked cleartext. Both are
            // reported rather than swallowed: a silent empty screen would look
            // exactly like a router that is switched off.
            return ConsoleResult.Failed(e.message ?: e.javaClass.simpleName)
        } finally {
            activeConnection.getAndSet(null)?.disconnect()
        }
    }

    private fun disconnectAsync(connection: HttpURLConnection) {
        ioScope.launch {
            runCatching { connection.disconnect() }.onFailure { error ->
                if (error is CancellationException) throw error
                onBackgroundFailure("disconnect failed after probe cancellation", error)
            }
        }
    }

    /**
     * Ask every candidate at once, but let only the LOCAL answer decide where
     * we are.
     *
     * Started concurrently so the LAN attempt's timeout does not delay the
     * tailnet one on every network that is not the router's - which is most of
     * them.
     *
     * NOT first-past-the-post, though. Taking whichever reply landed first would
     * let a fast tailnet response, received while sitting on the router's own
     * wifi, report REMOTE and drop the phone out of contributor mode on the one
     * network where it should be contributing.
     *
     * The local timeout is short because a router on this LAN answers in
     * milliseconds. If it has not replied by then it is not here, and waiting
     * longer only delays an answer that is already known.
     */
    suspend fun probe(
        candidates: List<ConsoleCandidate>,
        localTimeoutMs: Int = 1_500,
        remoteTimeoutMs: Int = 4_000,
        wifi: WifiRoute? = null,
    ): Pair<ConsoleResult, RouterProximity> = coroutineScope {
        if (candidates.isEmpty()) {
            return@coroutineScope ConsoleResult.Failed("no console address configured") to
                RouterProximity.UNREACHABLE
        }
        val local = candidates.filter { it.isLocal }
        val remote = candidates.filterNot { it.isLocal }

        // THE WIFI ROUTE GOES TO THE LOCAL LEG ONLY. Handing it to the remote leg
        // too would break the tailnet read on cellular, which is the one path that
        // is supposed to work when the phone is nowhere near the router.
        val localJob = async { first(local, localTimeoutMs, fromLocal = true, wifi = wifi) }
        val remoteJob = async { first(remote, remoteTimeoutMs, fromLocal = false, wifi = null) }

        val localResult = localJob.await()
        if (localResult is ConsoleResult.Ok) {
            remoteJob.cancel()
            return@coroutineScope localResult to RouterProximity.LOCAL
        }
        val remoteResult = remoteJob.await()
        if (remoteResult is ConsoleResult.Ok) {
            return@coroutineScope remoteResult to RouterProximity.REMOTE
        }
        // Every address failed. Report the local failure when there was a local
        // candidate at all, because on the router's network that is the one the
        // operator can act on.
        val reported = if (local.isNotEmpty()) localResult else remoteResult
        reported to RouterProximity.UNREACHABLE
    }

    /**
     * Why every candidate failed (#154): no tailnet route, or a route and no
     * answer. Off the router's LAN the tailnet console is the only path, and a
     * phone without Tailscale times out exactly like a router that is down.
     * Read from this device's own addresses, the same evidence the diagnostics
     * screen uses, because no API answers "is Tailscale running".
     */
    fun unreachableReason(
        candidates: List<ConsoleCandidate>,
        ownAddresses: List<String> = ownAddresses(),
    ): UnreachableReason = UnreachableReason.decide(
        hasRemoteCandidate = candidates.any { !it.isLocal },
        ownAddresses = ownAddresses,
    )

    /** Every IPv4/IPv6 address on an up, non-loopback interface. Empty on any
     *  failure, which reads as "no tailnet route": the safer claim, because it
     *  points at a fix the operator can check. */
    private fun ownAddresses(): List<String> = try {
        java.net.NetworkInterface.getNetworkInterfaces()?.toList().orEmpty()
            .filter { it.isUp && !it.isLoopback }
            .flatMap { it.inetAddresses.toList() }
            .mapNotNull { it.hostAddress }
    } catch (_: Exception) {
        emptyList()
    }

    private suspend fun first(
        candidates: List<ConsoleCandidate>,
        timeoutMs: Int,
        fromLocal: Boolean,
        wifi: WifiRoute?,
    ): ConsoleResult {
        var last: ConsoleResult = ConsoleResult.Failed("no address tried")
        for (c in candidates) {
            currentCoroutineContext().ensureActive()
            when (val r = fetch(c.url, timeoutMs, wifi)) {
                is ConsoleResult.Ok -> return r.copy(fromLocal = fromLocal)
                is ConsoleResult.Failed -> last = r
            }
        }
        return last
    }
}
