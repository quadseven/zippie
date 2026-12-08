package app.zippie.companion

import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * The paired-device discovery roster, as the Nearby verifier needs it.
 *
 * The roster is the console's `/api/discovery/roster` answer: each paired
 * device's own discovery key under its stored client id (#470). It changes
 * only when a device pairs, so it is cached for a few minutes; a pairing made
 * while the app is open is picked up on the next cache miss rather than
 * needing a restart.
 *
 * Read on the platform's NSD callback thread (from `rosterJson`), never on the
 * main thread: this class does blocking network I/O.
 *
 * A CONSOLE THAT CANNOT BE READ YIELDS THE EMPTY ROSTER, not an error. An empty
 * roster verifies nobody, which is the safe direction - the alternative, some
 * fallback key, would trust a stranger.
 */
class DiscoveryRoster(
    private val wifi: WifiRoute?,
    /** The default-network opener, injected so a test never dials. */
    private val openRemote: (String) -> HttpURLConnection = {
        URL(it).openConnection() as HttpURLConnection
    },
    private val now: () -> Long = System::currentTimeMillis,
    /** Where a failed read leaves its trace. Silent by default so the class
     *  stays a plain JVM test; the app wires it to the log. */
    private val warn: (String, Throwable?) -> Unit = { _, _ -> },
) {

    @Volatile private var cached: String? = null
    @Volatile private var cachedAt: Long = 0

    /**
     * The roster JSON, fetched from the first console address that answers,
     * or [EMPTY] when none does. Cached on success only: a failed read is
     * retried on the next call rather than remembered as "nobody is paired".
     *
     * @param token the console write token; the roster endpoint refuses an
     *   anonymous read with 401.
     */
    fun json(candidates: List<ConsoleCandidate>, token: String): String {
        val hit = cached
        if (hit != null && now() - cachedAt < CACHE_MS) return hit
        for (candidate in candidates) {
            val url = urlFor(candidate.url) ?: continue
            // Same rule as every other console request: a LAN address must be
            // dialled over wifi even when the wifi is unvalidated, and a
            // tailnet address must not be.
            val body = fetch(url, token, pinned = candidate.isLocal) ?: continue
            cached = body
            cachedAt = now()
            return body
        }
        return EMPTY
    }

    private fun fetch(url: String, token: String, pinned: Boolean): String? {
        var connection: HttpURLConnection? = null
        try {
            val opened = if (pinned) {
                // Null when there is no wifi: falling back to the default
                // network would send a LAN request over cellular (#168).
                wifi?.open(url)
            } else {
                openRemote(url)
            } ?: return null
            connection = opened.apply {
                requestMethod = "GET"
                connectTimeout = TIMEOUT_MS
                readTimeout = TIMEOUT_MS
                useCaches = false
                setRequestProperty("Accept", "application/json")
                if (token.isNotBlank()) {
                    setRequestProperty("Authorization", "Bearer $token")
                }
            }
            if (connection.responseCode != 200) return null
            return connection.inputStream.bufferedReader().use { it.readText() }
        } catch (e: IOException) {
            // The empty roster is the fallback, not a silence: the trace is
            // what separates "nothing is paired" from "the router was never
            // reached". Anything that is not an I/O fault is a bug and is
            // left to fall loud.
            warn("roster read from $url failed", e)
            return null
        } finally {
            connection?.disconnect()
        }
    }

    companion object {
        const val PATH = "/api/discovery/roster"

        /** What a verifier reads when there is no roster: nobody is trusted. */
        const val EMPTY = "[]"

        /** Five minutes, matching the iOS verifier's roster cache. */
        const val CACHE_MS = 300_000L

        const val TIMEOUT_MS = 8_000

        /**
         * The roster URL for a console status URL - the only console address
         * the app stores. Scheme and authority are kept (the LAN console is
         * http on a port, the tailnet one is https), and the path is replaced.
         */
        fun urlFor(statusUrl: String): String? = try {
            val status = URL(statusUrl)
            val authority = status.authority ?: return null
            "${status.protocol}://$authority$PATH"
        } catch (e: IOException) {
            null
        }
    }
}
