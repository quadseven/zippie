package app.zippie.companion

import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import org.json.JSONException
import org.json.JSONObject

/**
 * Tells the router this phone is here, and keeps saying so.
 *
 * A port of LegAnnouncer.swift, including the reasoning:
 *
 * WHY THIS REPLACES A CONFIG ENTRY. The router used to carry a static leg for
 * each phone: a name and a fixed address in zippie.toml. A phone is not a fixed
 * address. It moves on DHCP, it leaves, it comes back, and the entry stayed - so
 * the router kept dialling an address a phone held once, sprayed megabytes into
 * it, and reported the leg as healthy because a configured leg passes the
 * shallow checks.
 *
 * WORSE THAN USELESS FOR THIS PHONE, not merely stale. `match_interfaces`
 * excludes companion legs on their relay ENDPOINT rather than on the shared
 * br-lan, so a static entry that claims this phone's address takes the endpoint
 * and the announced leg is then refused the bridge, left with no interface and
 * DOWN. The static entries were deleted for that reason; announcing is the only
 * route in.
 *
 * AN ANNOUNCEMENT IS A LEASE. It expires. A phone that goes into a tunnel or
 * runs out of battery stops renewing and its leg goes away on its own, which is
 * the property a config file can never have.
 *
 * RENEWED FROM THE FOREGROUND SERVICE, not the activity. The relay is a
 * foreground service precisely so it survives the screen going off; announcing
 * from the UI would mean the leg expiring the moment someone pocketed the phone
 * while it was still relaying.
 */
class LegAnnouncer(
    // NO DEFAULT. Every caller must say which route its console posts take,
    // because getting that wrong is silent: an unpinned announce still compiles,
    // still runs, and simply never reaches the router on a cold boot (#168).
    private val post: ConsolePost,
    /** Injected so the renewal loop can be PROVEN to renew in a test without it
     *  taking a minute. Production always uses [RENEW_INTERVAL_MS]. */
    private val renewIntervalMs: Long = RENEW_INTERVAL_MS,
    /** The same, for the wait on a late goodbye. */
    private val goodbyeWaitMs: Long = GOODBYE_WAIT_MS,
) {

    /**
     * Everything one announcement needs. [isUsable] is what stands between a
     * half-configured phone and a stream of 400s: without a token there is
     * nothing to announce WITH, and the relay should carry on relaying rather
     * than treat that as a failure.
     */
    data class Config(
        /** The router's console on its own LAN, as host:port. Announcing over
         *  the tailnet would be announcing to a router we are not on the
         *  network of. */
        val consoleHost: String,
        val token: String,
        /** The router's key for this leg. Stable across address changes - it is
         *  what makes a moved phone an update rather than a second leg. */
        val name: String,
        val label: String,
        val listenPort: Int,
    ) {
        val isUsable: Boolean
            get() = consoleHost.isNotBlank() && token.isNotEmpty() &&
                name.isNotEmpty() && listenPort in 1..65535

        /**
         * REDACTED. A data class prints every field, so one day's debug log
         * line - `Log.d(TAG, "$config")` - would put the router's write token
         * in logcat, where any app with READ_LOGS and every bug report picks it
         * up.
         */
        override fun toString(): String =
            "LegAnnouncer.Config(consoleHost=$consoleHost, token=<redacted>, " +
                "name=$name, label=$label, listenPort=$listenPort)"
    }

    /**
     * Three outcomes, not two. A router that is not there and a router that said
     * no need different words on screen, because they send whoever is reading to
     * check completely different things.
     */
    sealed class Outcome {
        data class Announced(val leaseRemainingS: Double) : Outcome()

        /** The router's own words, verbatim. It names exactly which field it
         *  refused, and inventing a friendlier message would lose that. */
        data class Refused(val reason: String) : Outcome()

        data class Unreachable(val reason: String) : Outcome()

        /**
         * Nothing was sent, on purpose: the caller's gate was closed (the relay
         * has no bound cellular socket, so it cannot carry what the router
         * would send it). Not a refusal and not a failure - the router was
         * never asked (zippie#603).
         */
        data class Held(val reason: String) : Outcome()
    }

    companion object {
        /**
         * The router caps a lease at 300s and defaults to 45s (DEFAULT_LEASE_S
         * in dynamic.py). Renewing at a third of that means two consecutive
         * failures - a locked screen, a bad radio moment - do not drop the leg.
         */
        const val LEASE_S = 45.0
        const val RENEW_INTERVAL_MS = 15_000L

        /**
         * Short. On the router's own LAN this is a sub-millisecond request, and
         * anywhere else it should fail fast rather than hold the renewal
         * cadence open.
         */
        const val TIMEOUT_MS = 4_000

        /**
         * How long a new worker waits for the goodbye of the one before it
         * (zippie#911). An interrupt does not end a request, so the old worker
         * can have its last announcement and its goodbye still to come, and
         * [TIMEOUT_MS] bounds the connect and the read of each on its own.
         */
        const val GOODBYE_WAIT_MS = 4L * TIMEOUT_MS + 1_000L

        const val ANNOUNCE_PATH = "/api/legs/announce"
        const val WITHDRAW_PATH = "/api/legs/withdraw"

        /** Why a phone is leaving on purpose, when it is switched off (zippie#522). The
         *  router allow-lists this value; anything else is dropped there. */
        const val WITHDRAW_OFF_BY_CHOICE = "off_by_choice"

        /** The other reasons (#777), so a goodbye in the router's log names
         *  itself. The router's list is WITHDRAW_REASONS in dynamic.py. */
        const val WITHDRAW_USER_STOP = "user_stop"
        const val WITHDRAW_SELF_CHECK = "self_check"
        const val WITHDRAW_SERVICE_STOPPED = "service_stopped"
        const val WITHDRAW_NETWORK_LOST = "network_lost"
        const val WITHDRAW_DATA_CAP = "data_cap"
        const val WITHDRAW_ROAMING = "roaming"

        /** What [Outcome.Held] says when a worker told to leave has no gate of
         *  its own to explain why. */
        const val HELD_RESTING = "resting"

        private const val MIN_SLEEP_MS = 1_000L

        /** Floored so a run of slow requests cannot turn the renewal into a
         *  spin, and never above the interval itself, which is what a test
         *  drives down. */
        internal fun nextSleepMs(renewIntervalMs: Long, elapsedMs: Long): Long =
            (renewIntervalMs - elapsedMs).coerceIn(minOf(MIN_SLEEP_MS, renewIntervalMs), renewIntervalMs)
    }

    @Volatile private var running = false
    /** True while the renewal loop is actively running. */
    val isRunning: Boolean get() = running
    @Volatile private var worker: Thread? = null

    /** Set when the running worker is replaced by one for the same leg. */
    private var replaced: AtomicBoolean? = null

    /**
     * What the owner can tell ONE worker to do, and the sign that it is done.
     *
     * Per worker, so a worker that has been told to leave keeps that
     * instruction when a new one is started - and so a new worker can wait for
     * the goodbye of the one it replaces instead of announcing a leg that the
     * goodbye then takes away (zippie#911).
     */
    private class Leaving {
        val requested = AtomicBoolean(false)
        val done = CountDownLatch(1)

        /** Set by a new worker for the same leg that waited in vain. From then
         *  on the goodbye is not sent any more: it would take the new leg away. */
        val overtaken = AtomicBoolean(false)
    }

    @Volatile private var leaving: Leaving? = null

    /**
     * True while the router may hold this phone's leg: an announce has been
     * attempted and nothing has withdrawn it since. Read by the owner to
     * decide whether a gap is worth holding a leg through (zippie#911).
     */
    @Volatile private var legOffered = false
    val hasLeg: Boolean get() = legOffered

    /** What the renewal loop is currently announcing. Volatile because
     *  [reconfigure] is called from the connectivity callback's thread and read
     *  by the announce thread. */
    @Volatile private var current: Config = Config("", "", "", "", 0)

    /**
     * One announcement. [address] is this phone's own LAN address; null means we
     * are not on a local network and there is nothing to announce.
     */
    fun announce(
        config: Config,
        address: String?,
        ispName: String? = null,
        legReport: LegReport? = null,
        roaming: Roaming? = null,
    ): Outcome {
        if (!config.isUsable) return Outcome.Refused("announcer is not configured")
        if (address.isNullOrEmpty()) {
            // NOT AN ERROR. Off a local network there is no address the router
            // could dial, and announcing a wrong one is worse than silence.
            return Outcome.Refused("no local address to announce")
        }
        val body = JSONObject()
            .put("name", config.name)
            .put("host", address)
            .put("port", config.listenPort)
            .put("label", config.label)
            // Asked for explicitly rather than left to the router's default, so
            // the two ends cannot drift apart silently.
            .put("lease_s", LEASE_S)
        if (!ispName.isNullOrBlank()) body.put("isp_name", ispName)
        // Sent only when there is one, so an announce without a report is
        // byte-for-byte what it was and an older router never sees the key.
        if (legReport != null) body.put("leg_report", legReport.toJson())
        // The router refuses a phone that roams, unless its owner allowed it here.
        roaming?.roaming?.let { body.put("roaming", it) }
        if (roaming?.allowed == true) body.put("roaming_allowed", true)
        return send(ANNOUNCE_PATH, body, config)
    }

    /**
     * An explicit goodbye, so a phone that stops relaying on purpose does not
     * linger for a whole lease. [legReport] is sent by a phone that is held: it
     * is not a leg, and this is the only way it can tell the router why.
     */
    fun withdraw(config: Config, reason: String? = null, legReport: LegReport? = null): Outcome {
        if (!config.isUsable) return Outcome.Refused("announcer is not configured")
        val body = JSONObject().put("name", config.name)
        // Sent only when there is one, so a plain goodbye is byte-for-byte what it was.
        if (reason != null) body.put("reason", reason)
        if (legReport != null) body.put("leg_report", legReport.toJson())
        return send(WITHDRAW_PATH, body, config)
    }

    private fun send(path: String, body: JSONObject, config: Config): Outcome {
        val url = "https://${config.consoleHost}$path"
        val reply = try {
            post.post(url, config.token, body.toString(), TIMEOUT_MS)
        } catch (e: IOException) {
            return Outcome.Unreachable(e.message ?: e.javaClass.simpleName)
        } catch (e: RuntimeException) {
            // Preserve the platform error for the operator.
            return Outcome.Unreachable(e.message ?: e.javaClass.simpleName)
        }
        if (reply.code != 200) {
            return Outcome.Refused(errorIn(reply.body) ?: "HTTP ${reply.code}")
        }
        val lease = leaseIn(reply.body) ?: LEASE_S
        return Outcome.Announced(lease)
    }

    /** The router's reason, when it sent one. A body that is not JSON at all
     *  leaves the caller to fall back on the status code rather than reporting
     *  a parse failure that would hide the code. */
    private fun errorIn(body: String): String? = try {
        JSONObject(body).optString("error").ifEmpty { null }
    } catch (e: JSONException) {
        null
    }

    private fun leaseIn(body: String): Double? = try {
        val o = JSONObject(body)
        if (o.has("lease_s")) o.optDouble("lease_s").takeIf { !it.isNaN() } else null
    } catch (e: JSONException) {
        null
    }

    // ---- keeping the lease alive ----------------------------------------

    /**
     * Announce now, then keep renewing until [stop].
     *
     * [address] is re-read every pass rather than captured, because AN
     * ANNOUNCEMENT IS ALSO A RENEWAL OF THE ADDRESS: a phone that picks up a new
     * DHCP lease must not leave the router dialling the old endpoint. The router
     * takes a changed host:port as a move and re-dials (reconcile_dynamic_legs).
     *
     * A plain thread rather than a coroutine, matching the relay's own pumps:
     * this is one blocking HTTP call on a fixed cadence for the life of a
     * foreground service, and a scope to cancel would be more machinery than the
     * job has.
     */
    fun start(
        config: Config,
        address: () -> String?,
        gate: Gate = Gate.OPEN,
        ispName: () -> String? = { null },
        legReport: () -> LegReport? = { null },
        roaming: () -> Roaming? = { null },
        report: (Outcome) -> Unit,
    ) {
        // THE SAME LEG IS NOT WITHDRAWN TO BE ANNOUNCED AGAIN (#777). The old
        // worker says goodbye on its own thread, so its goodbye could land after
        // the new worker's announcement and take the leg away.
        val sameLeg = current.name == config.name && current.consoleHost == config.consoleHost
        val leavingNow = leaving?.requested?.get() == true
        // It hands the duty to say goodbye to the new worker instead.
        // Not when the old worker was told to LEAVE (#911): that goodbye is
        // already owed, with the reason it was given, and the new worker waits
        // for it rather than inheriting a leg that is on its way out.
        val inherited = sameLeg && running && !leavingNow
        // Any worker this one replaces without inheriting its leg may still be
        // saying goodbye - the one told to leave, and equally one stopped a
        // moment ago whose request is still in flight. Waiting for it costs
        // nothing when it has already finished.
        val waitForGoodbye = if (inherited) null else leaving
        if (inherited) replaced?.set(true)
        if (leavingNow) {
            worker?.interrupt()
        } else {
            stop()
        }
        worker = null
        current = config
        running = true
        legOffered = inherited
        val superseded = AtomicBoolean(false).also { replaced = it }
        val ownLeaving = Leaving().also { leaving = it }
        worker = Thread(
            {
                loop(
                    address, gate, ispName, legReport, roaming, report,
                    superseded, ownLeaving, inherited, waitForGoodbye, sameLeg,
                )
            },
            "zippie-relay-announce",
        ).apply {
            isDaemon = true
            start()
        }
    }

    /**
     * Change what is announced WITHOUT dropping the leg.
     *
     * For the label, which is the field that can change while relaying: the
     * carrier is re-read when the radio hands over a network, and a phone that
     * started in a tunnel would otherwise keep announcing a label with no
     * carrier in it until the service restarted. Restarting the announcer
     * instead would withdraw the leg and re-announce it, and the router would
     * genuinely drop and rebuild the path for a cosmetic change.
     *
     * The NAME is not expected to change here - it is persisted and stable - and
     * changing it would leave the old leg to expire on its lease rather than
     * being withdrawn.
     */
    fun reconfigure(config: Config) {
        if (running) current = config
    }

    /**
     * Whether this phone may be a leg right now. Re-read every pass.
     *
     * A relay that cannot carry must not be announced (zippie#603): the router
     * counts an announced leg, and a leg whose upstream socket is unbound drops
     * every frame it is sent. [reason] is what the phone says on screen while
     * the gate is closed.
     */
    fun interface Gate {
        /** Null when the phone may announce; otherwise why it may not. */
        fun closedBecause(): String?

        /** The [WITHDRAW_NETWORK_LOST] kind of word for the router's log, given
         *  what [closedBecause] just answered. Null sends a plain goodbye. */
        fun goodbyeReason(closed: String): String? = null

        /**
         * True while the owner wants NOTHING sent: no announce, no withdraw, no
         * report. A loop that finds this at the top of a pass ends there and
         * then, so a loop started by a thread that had not yet seen the owner's
         * decision sends nothing either (zippie#911).
         */
        fun muted(): Boolean = false

        companion object {
            val OPEN = Gate { null }
        }
    }

    /** One permit per [wake]; the loop waits on it instead of sleeping. */
    private val wakeSignal = java.util.concurrent.Semaphore(0)

    /**
     * End the wait between passes now. The gate is only read once a pass, so
     * a caller whose gate just changed (cellular bound, cellular lost) calls
     * this and the change is announced or withdrawn at once and not up to a
     * whole renewal interval later.
     */
    fun wake() {
        wakeSignal.release()
    }

    private fun waitForNextPass(sleepMs: Long) {
        // Throws InterruptedException on stop(), which leaves the loop.
        wakeSignal.tryAcquire(sleepMs, java.util.concurrent.TimeUnit.MILLISECONDS)
        // Several wakes before one pass are one pass, not several.
        wakeSignal.drainPermits()
    }

    private fun loop(
        address: () -> String?,
        gate: Gate,
        ispName: () -> String?,
        legReport: () -> LegReport?,
        roaming: () -> Roaming?,
        report: (Outcome) -> Unit,
        superseded: AtomicBoolean,
        ownLeaving: Leaving,
        inherited: Boolean,
        waitForGoodbye: Leaving?,
        sameLeg: Boolean,
    ) {
        // True from an announce attempt until the withdraw that follows it, so
        // a gate that closes after the leg was announced says goodbye once.
        var announced = inherited
        // True when this worker ended the renewal for good - told to leave, or
        // told that nothing may be sent - rather than stopped or replaced.
        var finished = false
        try {
            // A worker that replaces one told to leave speaks only after that
            // goodbye has gone out, so the goodbye can never land after the new
            // announcement and take the leg away.
            if (waitForGoodbye != null &&
                !waitForGoodbye.done.await(goodbyeWaitMs, TimeUnit.MILLISECONDS) && sameLeg
            ) {
                waitForGoodbye.overtaken.set(true)
            }
            while (running) {
                val startedAtNs = System.nanoTime()
                if (ownLeaving.requested.get()) {
                    // ONE GOODBYE, THEN NOTHING (zippie#911). It carries the
                    // reason the owner gave and, like every goodbye of a held
                    // phone, the leg report that says what this phone knows:
                    // a phone at rest announces nothing, so the withdraw is
                    // the only place the router can learn it.
                    finished = true
                    legOffered = false
                    if (announced) {
                        announced = false
                        if (!ownLeaving.overtaken.get()) {
                            withdraw(current, withdrawReason, legReport()?.takeUnless { it.healthy })
                        }
                    }
                    report(Outcome.Held(gate.closedBecause() ?: HELD_RESTING))
                    break
                }
                if (gate.muted()) {
                    finished = true
                    break
                }
                val closed = gate.closedBecause()
                if (closed == null) {
                    announced = true
                    legOffered = true
                    report(announce(current, address(), ispName(), legReport(), roaming()))
                } else {
                    // HELD IS NOT SILENT. The withdraw goes out on every pass
                    // with the phone's own reason, so the router can say why
                    // there is no leg. It never adds one. With no report to
                    // give, one goodbye is enough. Not after stop(): a relay
                    // that is stopped or opted out has nothing to explain.
                    // A gate that opened in this moment makes the report healthy:
                    // the next pass announces, and this one explains nothing.
                    val why = legReport()?.takeUnless { it.healthy }
                    // Nor after another worker took over: its announce is newer.
                    if (running && !superseded.get() && (announced || why != null)) {
                        // The short reason belongs to the goodbye of a leg, once.
                        val reason = if (announced) gate.goodbyeReason(closed) else null
                        announced = false
                        legOffered = false
                        withdraw(current, reason, why)
                    }
                    report(Outcome.Held(closed))
                }
                // The cadence is measured from the START of the attempt, so a
                // request that spent its whole timeout does not push the next
                // renewal out to 19s. The lease is wall-clock; the router does
                // not care why we were late.
                // Not the wall clock: that one steps back when it is corrected.
                val elapsedMs = (System.nanoTime() - startedAtNs) / 1_000_000L
                waitForNextPass(nextSleepMs(renewIntervalMs, elapsedMs))
            }
        } catch (e: InterruptedException) {
            // The stop signal. Fall through to the withdraw below rather than
            // returning: this is the one chance to say goodbye.
        } finally {
            // ON THIS THREAD, not the caller's. stop() is called from
            // Service.onDestroy, which runs on the main thread, and an HTTP
            // request there is NetworkOnMainThreadException. The 45s lease is
            // the backstop if the process is killed before this lands.
            val goodbye = current
            // Not when the gate left nothing announced: there is no leg to withdraw.
            if (goodbye.isUsable && announced && !superseded.get() && !ownLeaving.overtaken.get()) {
                withdraw(goodbye, withdrawReason)
            }
            if (worker === Thread.currentThread()) {
                legOffered = false
                // Nobody else is renewing: the owner asked for silence, and the
                // loop must not read as running.
                if (finished) running = false
            }
            ownLeaving.done.countDown()
        }
    }

    /**
     * Withdraw the leg once and end the renewal loop for good (zippie#911).
     *
     * For a phone that goes to rest: it says goodbye, and then nothing runs
     * that could send. The goodbye carries the reason given here and the leg
     * report a held phone sends, and it goes out on the worker thread, so this
     * returns at once. [isRunning] goes false when the worker has finished.
     *
     * A worker started again before the goodbye has gone out waits for it, so
     * the goodbye cannot land after the new announcement.
     *
     * [reason] is remembered until the goodbye has gone out: a stop that
     * arrives while the worker is leaving does not change it.
     */
    fun leave(reason: String? = null) {
        if (!running) return
        // Set before the request, so the worker's goodbye reads it.
        withdrawReason = reason
        val own = leaving ?: return
        own.requested.set(true)
        wakeSignal.release()
    }

    /**
     * Stop renewing and withdraw. Returns immediately - the withdraw happens on
     * the worker thread (see [loop]).
     */
    fun stop(reason: String? = null) {
        // Set before the interrupt, so the worker's goodbye reads it (zippie#522).
        withdrawReason = reason
        running = false
        legOffered = false
        worker?.interrupt()
        worker = null
    }

    @Volatile
    private var withdrawReason: String? = null
}

/** A reply from the console: the status code and the body, whichever stream it
 *  arrived on. */
data class ConsoleReply(val code: Int, val body: String)

/**
 * The one network call the announcer makes, behind an interface so the
 * announcer's behaviour can be proven off a device.
 */
fun interface ConsolePost {
    /** @throws IOException when the router could not be reached at all, which is
     *  a different fact from the router refusing. */
    fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply
}

/**
 * HttpURLConnection, like BondStatusClient: this app makes two kinds of request
 * to one small router, and a client library with its own interceptor stack buys
 * nothing here.
 */
class HttpConsolePost(private val wifi: WifiRoute? = null) : ConsolePost {
    override fun post(url: String, token: String, body: String, timeoutMs: Int): ConsoleReply {
        // ALWAYS OVER WIFI IN PRODUCTION. An announcement goes to the LAN console
        // (`https://<consoleHost>`), and on a cold boot that wifi is unvalidated, so
        // the default network is cellular and this request would leave through
        // clat and never arrive (#168). Announcing is also the step that BREAKS
        // the deadlock - it is what puts this phone in the bond and gives the
        // router its uplink - so it is the one that most needs pinning.
        val opened = if (wifi != null) {
            wifi.open(url) ?: throw IOException("no wifi network, so $url cannot be reached")
        } else {
            URL(url).openConnection() as HttpURLConnection
        }
        val connection = opened.apply {
            instanceFollowRedirects = false
            requestMethod = "POST"
            connectTimeout = timeoutMs
            readTimeout = timeoutMs
            useCaches = false
            doOutput = true
            // AUTHENTICATED, because an announcement adds a leg the router will
            // DIAL. Unauthenticated, anything on this wifi could point the bond
            // at an address it chose - which is why the router answers 401.
            setRequestProperty("Authorization", "Bearer $token")
            setRequestProperty("Content-Type", "application/json")
            setRequestProperty("Accept", "application/json")
        }
        try {
            connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            val code = connection.responseCode
            // The refusal body arrives on the ERROR stream, and it is the part
            // worth keeping: the router names the field it refused.
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            return ConsoleReply(code, text)
        } finally {
            connection.disconnect()
        }
    }
}

/**
 * The router's write token, as pasted by a person.
 *
 * PURE, AND THE PART WORTH TESTING. `cat console_token` yields a trailing
 * newline and a long-press paste often carries surrounding whitespace; both
 * produce a 401 that reads as "wrong token" and send the reader back to the
 * router to copy the same string again. Stripping a pasted "Bearer " prefix
 * costs nothing and saves the same wasted trip. Mirrors ConsoleWriteToken in
 * LegEdit.swift so the two apps cannot disagree about what a token is.
 */
object ConsoleWriteToken {
    fun normalise(raw: String): String? {
        var value = raw.trim()
        if (value.lowercase().startsWith("bearer ")) {
            value = value.substring("bearer ".length).trim()
        }
        return value.ifEmpty { null }
    }
}
