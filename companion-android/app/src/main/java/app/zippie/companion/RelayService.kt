package app.zippie.companion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.graphics.drawable.Icon
import android.net.ConnectivityManager
import android.os.PowerManager
import android.os.SystemClock
import android.os.UserManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.util.Log
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetSocketAddress
import java.net.UnknownHostException
import java.util.concurrent.atomic.AtomicLong
import kotlin.concurrent.thread

/**
 * CONTRIBUTE mode: lend this phone's cellular to the router's bond.
 *
 *     router --wifi--> [phone] --cellular--> home transport
 *
 * A port of CellularRelay.swift, including the reasoning:
 *
 *  - The phone is a HOP, not an endpoint. It never parses a frame, never
 *    decrypts anything, and has no idea what it carries. Home therefore needs
 *    no changes, the wire format can move without an app release, and nothing
 *    sensitive is readable in this process.
 *  - The router's source port is ephemeral and changes when it restarts, so the
 *    reply target is LEARNED from inbound traffic rather than configured.
 *
 * A FOREGROUND SERVICE, not a background one. Android stops background network
 * access within minutes of the screen going off, and a relay that dies when the
 * phone is pocketed is a leg the bond counts on and does not have. The
 * persistent notification is the price of that exemption, and it is also the
 * only place the person whose phone this is can see what it is doing.
 */
class RelayService : Service() {

    companion object {
        private const val TAG = "ZippieRelay"

        /** Said on screen while the announcement is withheld (zippie#603). */

        /** Said on screen while this phone rests: the system reports no mobile
         *  data and the hold has run out (zippie#911). */
        private const val RESTING = "no mobile data, so this phone is resting."

        /** How much longer than the hold the processor is kept awake to see
         *  the hold end, so the timer is not left waiting on a sleeping phone. */
        private const val HOLD_AWAKE_MARGIN_MS = 5_000L

        /** How often a repeating packet-loop complaint may re-notify (#186).
         *  Unthrottled, the downstream drops would call publish() thousands of
         *  times a second and bury the signal they exist to report. */
        private const val RENOTE_MS = 30_000L

        /** Stops the relay from the notification without opening the app. */
        const val ACTION_STOP = "app.zippie.companion.action.STOP_RELAY"

        /** The roaming switch was moved. Sent only to a relay that runs. */
        const val ACTION_ROAMING_SWITCH = "app.zippie.companion.action.ROAMING_SWITCH"

        /** Why [ACTION_STOP] was sent, for the goodbye. Absent means a person. */
        const val EXTRA_STOP_REASON = "stopReason"

        /**
         * How long a relay that is not a leg keeps the phone awake to become one
         * again (#777). Longer than the first 45 s step of the bind watchdog,
         * which like every retry here runs on a clock that stops in sleep.
         */
        private const val RECOVERY_AWAKE_MS = 60_000L

        private const val CHANNEL_ID = "relay"
        private const val NOTIFICATION_ID = 1

        /** How long the adopted router must be silent before another source may
         *  replace it. Mirrors the iOS relay and the datapath's epoch takeover. */
        private const val ROUTER_TAKEOVER_IDLE_MS = 5_000L

        /** Where the byte counters survive a process kill. Without this the cap
         *  resets every time Android reclaims the app, turning a monthly budget
         *  into a per-launch one. */
        private const val KEY_LEDGER = "budgetLedger"

        private const val MAX_DATAGRAM = 65_535
        private const val LEDGER_SAVE_INTERVAL_MS = 30_000L
        private const val BATTERY_EXEMPTION_REFRESH_MS = BatteryExemptionCache.DEFAULT_REFRESH_INTERVAL_MS
    }

    @Volatile private var running = false
    private var config: RelayConfiguration = RelayConfiguration()
    private var lanSocket: DatagramSocket? = null

    /** The wifi network [lanSocket]'s egress is currently pinned to, or null if
     *  it is unpinned. Compared by identity on every callback so a re-pin only
     *  happens when the network actually changed - onCapabilitiesChanged fires
     *  far too often to act on blindly. */
    @Volatile private var pinnedNetwork: Network? = null

    /** Observability, not control: the operator needs to be able to tell a leg
     *  that is unpinned from one that is merely quiet, because they look
     *  identical from the router. */
    @Volatile private var legPinned = false

    private var wifiPinCallback: ConnectivityManager.NetworkCallback? = null
    private var wifiPinThread: HandlerThread? = null

    /** Condition-signaled holder for the bound cellular socket. Hot paths read
     *  the volatile reference directly; pumpDown blocks here while cellular is
     *  absent instead of busy-sleeping. */
    private val cellularGate = CellularSocketGate<DatagramSocket>()
    private val cellSocket: DatagramSocket?
        get() = cellularGate.socket
    @Volatile private var homeAddress: InetSocketAddress? = null

    /**
     * Who may speak to this relay, and where replies go. The rules and the
     * reasoning live in RouterGuard so they can be proven in a test instead of
     * only on a phone.
     */
    private val guard = RouterGuard(ROUTER_TAKEOVER_IDLE_MS)

    private val upDatagrams = AtomicLong()
    private val upBytes = AtomicLong()
    private val downDatagrams = AtomicLong()
    private val downBytes = AtomicLong()
    private val errors = AtomicLong()

    private val budgetBlocked = AtomicLong()

    // WHY THE DOWNSTREAM DROPS ARE COUNTED SEPARATELY (#186). One counter for
    // "the reply did not go back" would have been enough to SEE the fault and
    // useless for FIXING it: "no peer" means the router has never spoken to this
    // phone, "no socket" means the listener died under us, and "send error"
    // means the LAN itself refused. Three different bugs wearing one symptom.
    private val downDroppedNoPeer = AtomicLong()
    private val downDroppedNoSocket = AtomicLong()
    private val downDroppedSendError = AtomicLong()

    /** What has failed and whether it still does, one record per operation. */
    private val faults = RelayFaults()

    /** One limiter per source. With one between them, two operations failing at
     *  the same time would each look like a new message to the other, and both
     *  would log and publish on every datagram. */
    private val dropNoteLimiters = FaultSource.entries.map { source ->
        DropNoteRateLimiter(
            renoteMs = RENOTE_MS,
            onErrorCounted = { errors.incrementAndGet() },
            onRecordLastError = { faults.failed(source, it) },
            onEmit = { message ->
                Log.w(TAG, message)
                publish()
            },
        )
    }

    @Volatile private var budgetExhausted: String? = null

    /** What Android says of the current cellular network. See [Roaming]. */
    private val roamingWatch = RoamingWatch<Network>()
    @Volatile private var roamingAllowed = false
    private fun roamingNow() = Roaming(roamingWatch.roaming, roamingAllowed)

    @Volatile private var cellularReady = false
    @Volatile private var carrier: CarrierInfo? = null

    /** When something last ARRIVED from the router. Recorded in pumpUp,
     *  BEFORE the forwarding decision - see the note there. The only evidence
     *  RelayStats carries that the far end exists (RelayVerdict.kt,
     *  quadseven/zippie#44). */
    @Volatile private var lastRouterInboundAtMs: Long? = null

    /** When home last answered over cellular. See [RelayStats.lastHomeReplyAtMs]. */
    @Volatile private var lastHomeReplyAtMs: Long? = null
    @Volatile private var unansweredSinceMs: Long? = null

    private val ispResolver = IspResolver()

    /**
     * Telling the router this phone exists. Without it the relay comes up,
     * carries perfectly and is invisible to the bond - which is what the deleted
     * static `companion-*` entries used to paper over, at the cost of claiming
     * the phone's endpoint and refusing the announced leg the bridge.
     */
    // PINNED TO WIFI. This announcer is what puts the phone in the bond, and on
    // a cold boot the router's wifi is unvalidated so the default network is
    // cellular (#168). SystemWifiRoute needs a Context, which a Service is.
    private val announcer = LegAnnouncer(HttpConsolePost(
        ConsoleTlsPin.route(SystemWifiRoute(this)) {
            AndroidManagedConfig.effectiveConfig(this).consoleSpkiSha256
        },
    ))

    /** True while the announcement renewal loop is actively running. */
    val isAnnouncing: Boolean get() = announcer.isRunning

    /**
     * Whether the announcer may run at all (zippie#911).
     *
     * A phone with no mobile data offers nothing, so it sends nothing. Through
     * a gap shorter than the hold the leg is kept - the announcer stays, and
     * its gate stays open - but a phone with no leg to keep is silent from the
     * first message, and a resting phone has no announcer at all.
     */
    private val mayAnnounce: Boolean
        get() {
            // ONE READ OF THE PHASE, NOT TWO. The phase is volatile, so every
            // thread sees the callback thread's last word at once; read twice,
            // a caller could see HOLDING in the first and RESTING in the
            // second, and open the gate on a resting phone.
            val phase = offer.phase
            return phase != MobileDataOffer.Phase.RESTING &&
                (phase != MobileDataOffer.Phase.HOLDING || announcer.hasLeg)
        }

    /** The router's last word on this phone's announcement, in the words the
     *  router used. Null until the first attempt returns. */
    @Volatile private var announceState: String? = null
    @Volatile private var announceOutcome: AnnounceOutcome? = null

    /** The name this phone announces itself under, once resolved. Kept so a
     *  label change can be re-announced under the SAME key - a different name
     *  would be a second leg, not an update. */
    @Volatile private var legName: String? = null

    private lateinit var ledger: BudgetLedger
    private val ledgerSaveGate = LedgerSaveGate()
    private val batteryExemptionCache = BatteryExemptionCache(BATTERY_EXEMPTION_REFRESH_MS) {
        readIgnoringBatteryOptimizations()
    }

    private var connectivity: ConnectivityManager? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private var cellularRequest: NetworkRequest? = null

    /** Guards registering and withdrawing the cellular callback, which the
     *  stall watchdog does on the callback thread and onDestroy does on the
     *  main thread (zippie#603). */
    private val cellularRequestLock = Any()

    /**
     * The NetworkCallback runs on the MAIN thread unless it is given a handler,
     * and everything it does here - opening a socket, resolving the home host -
     * is exactly what NetworkOnMainThreadException exists to punish. So the
     * callback gets its own thread.
     */
    private var callbackThread: HandlerThread? = null
    private var callbackHandler: Handler? = null
    private var cellularController: CellularBindingController<Network, DatagramSocket>? = null

    /**
     * What the system reports about mobile data decides whether this phone
     * offers its relay (zippie#911). Touched only on the callback thread.
     */
    private val offer = MobileDataOffer()

    /** Reports mobile data, and holds the request that lets it come back. */
    private var mobileDataCallback: ConnectivityManager.NetworkCallback? = null

    /** The hold's one timer. Cancelled whenever there is no hold to time. */
    private val holdRunnable = Runnable { onHoldExpired() }

    /** The heartbeat thread, so rest can end it and an offer can start it. */
    @Volatile private var heartbeatThread: Thread? = null

    /** The heartbeat's pace: slower while the leg is idle (zippie#911). */
    private val pace = LegPace()

    private var notificationText: String? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Before anything that can fail or return early. A service started as a
        // foreground service and stopped before startForeground crashes the app
        // with ForegroundServiceDidNotStartInTimeException, which would turn
        // every configuration mistake below into a crash report.
        ensureChannel()
        goForeground(notificationText ?: getString(R.string.relay_starting))

        if (intent?.action == ACTION_STOP) {
            val reason = intent.getStringExtra(EXTRA_STOP_REASON) ?: LegAnnouncer.WITHDRAW_USER_STOP
            stopReason = reason
            if (reason == LegAnnouncer.WITHDRAW_USER_STOP) {
                BootReceiver.cancelRetry(this)
            }
            stopSelf()
            return START_NOT_STICKY
        }
        // OFF BY CHOICE (zippie#522). Answered after the foreground start above, which
        // Android requires, and before anything that touches the network or the radio.
        // A running relay that is now opted out (muster set relay=off) stops here too.
        AndroidManagedConfig.optOut(this)?.let { optOut ->
            BootLog.record(this, "relay", "service stopped: ${RelayOptOut.describe(optOut)}")
            BootReceiver.cancelRetry(this)
            stopSelf()
            return START_NOT_STICKY
        }
        if (intent?.action == ACTION_ROAMING_SWITCH && !running) {
            // The relay ended before this arrived. The switch starts nothing.
            stopSelf()
            return START_NOT_STICKY
        }
        if (running) {
            readRoamingSwitch()
            // #237: If the relay started before unlock, it was running with an empty token
            // and could not announce. A subsequent start command (from BOOT_COMPLETED
            // or RETRY) delivers the token from the now-unlocked storage and starts
            // announcing without tearing down the carrying leg.
            recoverAnnounceIfUnlocked()
            recoverLegIfAbsent()
            return START_STICKY
        }

        // Policy applied here, not just in the UI: this is the path that relays.
        // Reading stored config directly would make an MDM-pushed token configure
        // a screen and nothing else.
        // READING CONFIG MUST NOT KILL THE SERVICE. Before first unlock this threw
        // out of RelayConfiguration.prefs and took the process with it, one
        // second after BootReceiver had correctly started the relay:
        //
        //   E AndroidRuntime: Unable to start service RelayService
        //   I ActivityManager: Process app.zippie.companion has died
        //   W ActivityManager: Scheduling restart of crashed service in 1800000ms
        //
        // Android's own 30-MINUTE backoff is what made it look permanent rather
        // than transient. RelayConfiguration now reads device-protected storage
        // while locked, so this should not throw - but a crash here costs half an
        // hour of downtime on a phone nobody is holding, so it is caught anyway.
        val effective = runCatching { AndroidManagedConfig.effectiveConfig(this) }
            .onFailure { fail("could not read configuration: ${it.message}") }
            .getOrNull()
        if (effective == null) { stopSelf(); return START_NOT_STICKY }
        Log.i(TAG, "onStartCommand: unlocked=" +
            getSystemService(UserManager::class.java)?.isUserUnlocked +
            " console=" + effective.consoleLanHost.ifEmpty { "(none)" } +
            " home=" + effective.homeHost.ifEmpty { "(none)" } +
            " token=" + (if (effective.announceToken.isBlank()) "ABSENT" else "present"))
        // A phone provisioned by MDM before its first launch has the key set
        // already, so the role is applied on the way up rather than waiting for
        // a restrictions-changed broadcast that has already been and gone.
        HomeScreenRole.apply(this, AndroidManagedConfig.read(this))
        BootLog.record(this, "relay",
            "service started: unlocked=" +
                getSystemService(UserManager::class.java)?.isUserUnlocked +
                " console=" + effective.consoleLanHost.ifEmpty { "(none)" } +
                " token=" + (if (effective.announceToken.isBlank()) "ABSENT" else "present"))
        val validated = effective.validated().getOrElse {
            // Refuse rather than fall back to a shipped default. A relay pointed
            // at the wrong endpoint comes up green and forwards the router's
            // frames into a hole.
            fail("refusing to start: ${it.message}")
            stopSelf()
            return START_NOT_STICKY
        }
        config = validated
        val decodedLedger = BudgetLedgerCodec.decode(
            RelayConfiguration.prefs(this).getString(KEY_LEDGER, null),
            validated.budget,
        )
        ledger = decodedLedger ?: BudgetLedger(validated.budget)
        ledgerSaveGate.seed(currentLedgerSnapshot())
        batteryExemptionCache.refresh()
        cellularGate.reset()
        carrier = CarrierInfo.read(this)
        roamingAllowed = RoamingChoice.allowed(this)

        running = true
        BootReceiver.superviseRunningRelay(this)
        stayAwakeToRecover()
        // REGISTERED AT RUNTIME, not in the manifest.
        // ACTION_APPLICATION_RESTRICTIONS_CHANGED is delivered only to
        // runtime-registered receivers; a manifest entry never fires and fails
        // silently, which looks exactly like the MDM being ignored.
        registerRestrictionsReceiver()
        startListener()
        requestCellular()
        watchMobileData()
        startAnnouncing()
        startHeartbeat()
        return START_STICKY
    }

    // ---- announcing ------------------------------------------------------

    /**
     * AFTER startListener, deliberately. An announcement tells the router to
     * dial this phone at a port; announcing before the socket is bound points it
     * at a port nothing answers on, and the leg's first probe fails for a reason
     * that has nothing to do with the radio.
     *
     * Started while cellular is still coming up, but it announces nothing until
     * the cellular socket is bound (zippie#603): a leg the router counts that
     * cannot carry is worse than a leg that is absent. The phone says on its own
     * screen why it is not announcing, and the stall watchdog logs each retry
     * of the bind, so the state is visible while it lasts.
     */
    private fun startAnnouncing() {
        // The system's word on mobile data comes first (zippie#911): a phone
        // that must send nothing starts no announcer, whatever else asks.
        if (!mayAnnounce) return
        if (lanSocket == null) {
            // NEVER ANNOUNCE AN ENDPOINT WE DO NOT HOLD. startListener failed to
            // bind - the port is taken, or another copy of this app is running -
            // and the router would dial a port nothing answers on, then report
            // the leg as down for a reason that has nothing to do with the
            // radio. The relay is stopping anyway; it must not leave a leg.
            announceState = "Not announcing: nothing is listening on ${config.listenPort}."
            announceOutcome = null
            publish()
            return
        }
        // LegNameStore, which the screens read too: the leg NAME is identity and
        // must be the same string whether or not the phone is unlocked. Reading
        // it from lock-state-dependent storage renamed the phone on a locked boot.
        val name = LegNameStore.resolve(this, Build.MODEL)
        legName = name
        val announceConfig = config.announceConfig(name, LegLabel.forDevice(Build.MODEL, carrier))
        if (announceConfig == null) {
            // NOT A FAILURE. Without a console write token this phone cannot
            // announce, and it can still relay. Said plainly on the screen
            // because the symptom otherwise is a working relay that never
            // appears in the bond, which reads as a broken relay.
            announceState = "Not announcing: no console write token set, so the " +
                "router will not see this phone as a leg."
            announceOutcome = null
            publish()
            return
        }
        announcer.start(
            announceConfig,
            // Re-read every pass rather than captured: an announcement is also a
            // RENEWAL of the address, and a phone that moved on DHCP must not
            // leave the router dialling the old endpoint.
            address = { LocalAddress.wifiIPv4(this) },
            // NOT A LEG WHILE IT CANNOT CARRY (zippie#603). With no bound cellular
            // socket every frame the router sends is dropped, and an announced
            // leg is one the router counts. Re-read every pass, and woken by the
            // bind, bind failure and loss callbacks so a change is not left
            // waiting out a renewal interval.
            ispName = { ispResolver.name() },
            // Nor past its data cap (#777), nor while it roams: the pump refuses
            // the router's frames then, so an announced leg would only lose them.
            gate = object : LegAnnouncer.Gate {
                override fun closedBecause(): String? =
                    if (offer.isResting) {
                        RESTING
                    } else {
                        // A gap shorter than the hold KEEPS the leg (zippie#911):
                        // the phone goes on renewing it while the system reports
                        // no mobile data, so the router does not throw a leg out
                        // and take it in again on the way out of a tunnel. Only
                        // that reason gives way: a spent cap or a phone that is
                        // known to roam ends the leg in a gap as well.
                        AnnounceHold.throughGap(
                            AnnounceHold.closedBecause(ledger.verdict().reason, cellularReady, roamingNow()),
                            keepsLeg = offer.keepsLeg && announcer.hasLeg,
                        )
                    }
                override fun goodbyeReason(closed: String): String? =
                    if (closed == RESTING) LegAnnouncer.WITHDRAW_NETWORK_LOST else AnnounceHold.goodbyeReason(closed)
                // Read at the TOP of a pass, before anything is sent: while the
                // phone may not announce, it sends nothing at all - not even the
                // withdraw that explains a held phone.
                override fun muted(): Boolean = !mayAnnounce
            },
            roaming = { roamingNow() },
            // Read at each pass, from the same snapshot the screen draws, so the
            // router hears what the phone's own screen says. It rides on the
            // announce, or on the withdraw while the gate above is closed.
            // The cap comes from the ledger, as in that gate: the snapshot learns
            // of it only from a packet, and a held phone is sent none.
            legReport = {
                val stats = snapshot().copy(budgetExhausted = ledger.verdict().reason)
                LegReport.from(stats, System.currentTimeMillis())
            },
        ) { outcome -> onAnnounced(name, outcome) }
    }

    /**
     * If the relay was started before first unlock (e.g. from LOCKED_BOOT_COMPLETED),
     * it was forwarding bytes without an announcement token. When user unlock occurs,
     * the token becomes available in credential storage; refresh the config and start
     * announcing without interrupting the carrying sockets.
     *
     * A config that cannot be read or validated is logged, not raised: this
     * relay is already carrying, and stopping it over the announcement would
     * trade a missing leg label for a missing leg. The next pass tries again.
     */
    internal fun recoverAnnounceIfUnlocked() {
        if (!mayAnnounce) return
        if (!isAnnouncing || config.announceToken.isBlank()) {
            val effective = runCatching { AndroidManagedConfig.effectiveConfig(this) }
                .onFailure { Log.w(TAG, "recovery: could not read configuration", it) }
                .getOrNull()
            val validated = effective?.validated()
                ?.onFailure { Log.w(TAG, "recovery: configuration is invalid: ${it.message}") }
                ?.getOrNull()
            if (validated != null && validated.announceToken.isNotBlank()) {
                config = validated
                startAnnouncing()
            }
        }
    }

    /** Re-announce under the same name with the carrier the radio now reports.
     *  A no-op when nothing is being announced. */
    private fun relabelAnnouncement() {
        val name = legName ?: return
        val updated = config.announceConfig(name, LegLabel.forDevice(Build.MODEL, carrier)) ?: return
        announcer.reconfigure(updated)
    }

    /** Why this service is stopping, for the goodbye. Null means nobody asked. */
    @Volatile private var stopReason: String? = null

    private val recoveryLock: PowerManager.WakeLock? by lazy {
        getSystemService(PowerManager::class.java)
            ?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "zippie:relay-recovery")
            ?.apply { setReferenceCounted(false) }
    }

    /**
     * Keep the processor running until the leg is announced again, or for
     * [RECOVERY_AWAKE_MS] (#777).
     *
     * Every step back into the bond waits on a timer or a thread that stands
     * still while the phone sleeps: the bind retry, the bind watchdog, the
     * announcement. Without this a phone that lost cellular in a pocket could
     * stay out of the bond for as long as it slept.
     *
     * NOT CALLED FROM A FAILED BIND, which repeats for as long as there is no
     * coverage and would hold the phone awake all that time.
     */
    private fun stayAwakeToRecover() {
        recoveryLock?.acquire(RECOVERY_AWAKE_MS)
    }

    /**
     * The same lock for [forMs], which the hold of a kept leg asks for: the
     * hold's timer and the renewal that keeps the leg both wait on clocks that
     * stop in sleep, so without the processor the leg would expire in a tunnel
     * while the phone still counted it as kept (zippie#911).
     */
    private fun stayAwakeForHold(forMs: Long) {
        recoveryLock?.acquire(forMs)
    }

    /** The 15-minute check lands here. A relay that is not a leg gets a minute
     *  awake to bind and announce, because its timers do not run in sleep. */
    private fun recoverLegIfAbsent() {
        // A phone that may not announce has nothing to wake the announcer for,
        // and no reason to hold the processor awake (zippie#911).
        if (!mayAnnounce) return
        if (RelayStatusStore.report.value?.isAnnounced == true) return
        stayAwakeToRecover()
        announcer.wake()
    }

    private fun releaseRecovery() {
        recoveryLock?.let { if (it.isHeld) it.release() }
    }

    private fun onAnnounced(name: String, outcome: LegAnnouncer.Outcome) {
        if (outcome is LegAnnouncer.Outcome.Announced && cellularReady) releaseRecovery()
        val text = when (outcome) {
            is LegAnnouncer.Outcome.Announced ->
                "Announced as $name, lease ${outcome.leaseRemainingS.toInt()}s."
            // The router's own words. It names the field it refused, and a
            // friendlier sentence would lose the only actionable part.
            is LegAnnouncer.Outcome.Refused ->
                "The router refused this phone's announcement: ${outcome.reason}"
            is LegAnnouncer.Outcome.Unreachable ->
                "Could not reach the router console to announce: ${outcome.reason}"
            // Never starts with "Announced": the app and the second-chance guard
            // read that prefix as "the router has this leg".
            is LegAnnouncer.Outcome.Held ->
                "Not announcing: ${outcome.reason}"
        }
        // The goodbye of a phone going to rest has gone out: nothing more is
        // owed the processor for it (zippie#911).
        if (outcome is LegAnnouncer.Outcome.Held && outcome.reason == RESTING) releaseRecovery()
        val stored = outcome.stored()
        if (text == announceState && stored == announceOutcome) return
        announceState = text
        announceOutcome = outcome.stored()
        // Logged without the token, which lives only in the Config and is
        // redacted even in its toString.
        Log.i(TAG, text)
        publish()
    }

    // ---- wifi side -------------------------------------------------------

    /**
     * Bound before cellular is available on purpose. It makes the difference
     * between "the router cannot reach this phone" and "the router reaches it
     * but the phone has no radio" observable, and those have different fixes.
     */
    private fun startListener() {
        try {
            lanSocket = DatagramSocket(config.listenPort)
        } catch (e: Exception) {
            fail("cannot listen on ${config.listenPort}: ${e.message}")
            stopSelf()
            return
        }
        // A NEW socket carries no pin, whatever the previous one had.
        pinnedNetwork = null
        legPinned = false
        watchWifiForLegPin()
        thread(name = "zippie-relay-up") { pumpUp() }
        thread(name = "zippie-relay-down") { pumpDown() }
        publish()
    }

    /**
     * PIN THE LEG SOCKET'S REPLIES TO WIFI.
     *
     * Holding an address on the router's subnet is not enough to answer the
     * router. While the router's own uplink is down its wifi fails Android's
     * validation, so that network's routes are NOT installed in the default
     * table and CELLULAR is the default network. An unpinned socket then answers
     * a datagram that arrived on wlan0 by sending out the modem, from a source
     * address the router has never heard of. Measured on two Pixels 2026-08-23,
     * each holding an address on the router's own subnet on wlan0:
     *
     *     ip route get <the router's LAN address>  ->  dev v4-rmnet1  src 192.0.0.4
     *
     * That `192.0.0.4` is the RFC 7335 clat address - the same address, and the
     * same cause, as the console failure quoted in WifiRoute's header.
     *
     * From the router it is indistinguishable from a dead phone: it dials the
     * announced endpoint, the phone receives the packet and answers it, nothing
     * comes back, and the leg reads `never_handshaked` with rx 0 while the
     * phone's own counters show it forwarding.
     *
     * NOT the same operation as WifiRoute, which pins an OUTBOUND request it
     * creates. This pins the EGRESS of a socket that must keep receiving on the
     * wildcard: bindSocket sets the socket's routing mark and leaves inbound
     * delivery alone, which is what a listener needs.
     */
    private fun watchWifiForLegPin() {
        val cm = getSystemService(ConnectivityManager::class.java)
        if (cm == null) {
            note("no ConnectivityManager; the leg socket cannot be pinned to wifi", FaultSource.LEG_PIN)
            return
        }
        connectivity = cm
        // registerNetworkCallback, NOT requestNetwork: this only OBSERVES a wifi
        // the phone has already joined. requestNetwork asks the system to bring
        // one up and needs CHANGE_NETWORK_STATE; observation needs neither, and
        // a relay must never be the reason a phone turns its radio on.
        //
        // NO capability filter, deliberately. Requiring NET_CAPABILITY_VALIDATED
        // or NET_CAPABILITY_INTERNET would match only a wifi that already has an
        // uplink - which is precisely the uplink this relay exists to create.
        // That is the deadlock WifiRoute's header describes, and it would be
        // reinstated here by one extra line.
        val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .build()
        val handlerThread = HandlerThread("zippie-relay-legpin").apply { start() }
        wifiPinThread = handlerThread
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = pinLegSocket(network)

            // Re-pin rather than assume the pin holds. A roam or a reconnect
            // hands out a NEW Network object, and a pin to the old one fails as
            // silently as no pin at all - which is the failure mode this whole
            // method exists to end.
            override fun onCapabilitiesChanged(
                network: Network,
                caps: NetworkCapabilities,
            ) = pinLegSocket(network)

            override fun onLost(network: Network) {
                if (network == pinnedNetwork) {
                    pinnedNetwork = null
                    legPinned = false
                    publish()
                }
            }
        }
        wifiPinCallback = callback
        try {
            // Fires onAvailable for a wifi that is ALREADY joined, so no separate
            // first-time lookup is needed.
            cm.registerNetworkCallback(request, callback, Handler(handlerThread.looper))
        } catch (e: SecurityException) {
            wifiPinCallback = null
            note("cannot observe wifi to pin the leg socket: ${e.message}", FaultSource.LEG_PIN)
        }
    }

    private fun pinLegSocket(network: Network) {
        if (network == pinnedNetwork) return
        val socket = lanSocket ?: return
        try {
            network.bindSocket(socket)
            pinnedNetwork = network
            legPinned = true
            faults.cleared(FaultSource.LEG_PIN)
            BootLog.record(this, "leg", "leg socket pinned to wifi; replies leave on wlan")
        } catch (e: Exception) {
            // NOT fatal. On a phone whose wifi IS the default network an unpinned
            // socket already replies correctly, and that is the configuration
            // every leg that has ever carried was running in. Degrading loudly
            // beats refusing to relay.
            pinnedNetwork = null
            legPinned = false
            note("could not pin the leg socket to wifi: ${e.message}", FaultSource.LEG_PIN)
        }
        publish()
    }

    // ---- cellular side ---------------------------------------------------

    /**
     * THE LINE THE WHOLE DESIGN RESTS ON.
     *
     * requestNetwork with TRANSPORT_CELLULAR and then Network.bindSocket is
     * Android's equivalent of iOS's requiredInterfaceType = .cellular. Without
     * it the forward leaves by whichever interface wins the routing table -
     * which on a phone joined to the router's wifi is that same wifi, making
     * the "second path" a loop back into the first.
     *
     * requestNetwork also needs CHANGE_NETWORK_STATE; without that permission it
     * throws SecurityException at runtime and the relay never carries.
     */
    private fun requestCellular() {
        val cm = getSystemService(ConnectivityManager::class.java)
        if (cm == null) {
            fail("no ConnectivityManager; cannot pin to cellular")
            stopSelf()
            return
        }
        connectivity = cm
        val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_CELLULAR)
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()

        // REUSED across an offer after rest (zippie#911): the thread stays alive
        // to carry the system's messages while nothing else runs.
        val handlerThread = callbackThread?.takeIf { it.isAlive }
            ?: HandlerThread("zippie-relay-net").apply { start() }.also { callbackThread = it }
        val handler = Handler(handlerThread.looper)
        callbackHandler = handler

        val controller = buildCellularController(handler)
        cellularController = controller
        cellularRequest = request

        synchronized(cellularRequestLock) {
            if (!registerCellularCallbackLocked(cm, request, controller, handler)) return
        }
        // After the request, so the watchdog's first deadline counts from the
        // moment the system was asked (zippie#603).
        controller.watch()
    }

    /** Registers a fresh callback for [request]. False, with the relay
     *  stopping, when the system refuses the request outright. */
    private fun registerCellularCallbackLocked(
        cm: ConnectivityManager,
        request: NetworkRequest,
        controller: CellularBindingController<Network, DatagramSocket>,
        handler: Handler,
    ): Boolean {
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                // Bind, look up home and announce before the phone sleeps again.
                if (!cellularReady) stayAwakeToRecover()
                roamingWatch.available(network)
                // The name of the provider is looked up once it is known that
                // this network may be used.
                ispResolver.onRoute(null)
                controller.onAvailable(network)
            }

            // Android calls this right after onAvailable, and again whenever the
            // phone starts or stops to roam.
            override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                val roams = !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_ROAMING)
                if (roamingWatch.capabilities(network, roams)) onRoamingChanged()
            }

            override fun onLost(network: Network) {
                roamingWatch.lost(network)
                controller.onLost(network)
            }
        }
        networkCallback = callback
        return try {
            cm.requestNetwork(request, callback, handler)
            true
        } catch (e: SecurityException) {
            networkCallback = null
            fail("cannot request cellular: ${e.message}")
            stopSelf()
            false
        }
    }

    /**
     * The watchdog's remedy (zippie#603): withdraw the cellular request and
     * make it again. A request the system never answered gets a fresh one,
     * which is what a force-stop and restart did by hand on the phone where
     * this was seen. The new callback's onAvailable starts a bind as usual.
     *
     * Runs on the callback thread. Under [cellularRequestLock] and only while
     * [running], so it cannot register a request after onDestroy has
     * withdrawn the last one and leave the radio held up for a dead service.
     */
    private fun reRequestCellular(waitedMs: Long) {
        synchronized(cellularRequestLock) {
            if (!running) return
            val cm = connectivity ?: return
            val request = cellularRequest ?: return
            val controller = cellularController ?: return
            val handler = callbackHandler ?: return
            networkCallback?.let { old ->
                try {
                    cm.unregisterNetworkCallback(old)
                } catch (e: IllegalArgumentException) {
                    Log.w(TAG, "stalled cellular callback was not registered", e)
                }
            }
            networkCallback = null
            BootLog.record(
                this,
                "cellular",
                "STALLED: not bound after ${waitedMs / 1000}s; requesting the cellular network again",
            )
            registerCellularCallbackLocked(cm, request, controller, handler)
        }
    }

    private fun buildCellularController(
        handler: Handler,
    ): CellularBindingController<Network, DatagramSocket> =
        CellularBindingController(
            openSocket = { DatagramSocket() },
            bindAndResolve = { network, socket ->
                network.bindSocket(socket)
                // Resolved ON the cellular network rather than with the default
                // resolver. A captive portal on the wifi this phone is joined to
                // answers every DNS query with its own address, and a relay that
                // believed it would spray the bond's frames at a landing page.
                val resolved = network.getByName(config.homeHost)
                    ?: throw UnknownHostException(config.homeHost)
                InetSocketAddress(resolved, config.homePort)
            },
            scheduler = CellularBindingController.RetryScheduler { delayMs, action ->
                val runnable = Runnable { action() }
                handler.postDelayed(runnable, delayMs)
                CellularBindingController.Cancellable { handler.removeCallbacks(runnable) }
            },
            listener = object : CellularBindingController.Listener<DatagramSocket> {
                override fun onBound(socket: DatagramSocket, homeAddress: InetSocketAddress) {
                    onCellularBound(socket, homeAddress)
                }

                override fun onBindFailed(error: IOException, nextRetryDelayMs: Long) {
                    onCellularBindFailed(error, nextRetryDelayMs)
                }

                override fun onLost() {
                    ispResolver.onRoute(null)
                    onCellularLost()
                }

                override fun onStopped() {
                    ispResolver.onRoute(null)
                    cellularGate.set(null)
                    homeAddress = null
                    cellularReady = false
                }

                override fun onCloseError(error: IOException) {
                    Log.w(TAG, "closing cellular socket: ${error.message}")
                }

                override fun onStalled(waitedMs: Long) {
                    val message = "cellular not bound after ${waitedMs / 1000}s; " +
                        "requesting the cellular network again"
                    faults.failed(FaultSource.CELLULAR, message)
                    errors.incrementAndGet()
                    Log.w(TAG, message)
                    reRequestCellular(waitedMs)
                    publish()
                }
            },
        )

    /** Roaming began or ended, or the owner moved the switch. Acted on now, not
     *  at the next renewal. */
    private fun onRoamingChanged() {
        val now = roamingNow()
        val network = roamingWatch.network
        ispResolver.onRoute(if (now.mayCarry && network != null) CellularDnsRoute(network) else null)
        BootLog.record(this, "cellular", "roaming=${now.roaming ?: "unknown"} allowed=${now.allowed}")
        // The goodbye or the announcement goes out before the phone sleeps again.
        // A phone that may not announce sends neither (zippie#911).
        if (mayAnnounce) stayAwakeToRecover()
        announcer.wake()
        publish()
    }

    private fun readRoamingSwitch() {
        val allowed = RoamingChoice.allowed(this)
        if (allowed == roamingAllowed) return
        roamingAllowed = allowed
        onRoamingChanged()
    }

    private fun onCellularBound(socket: DatagramSocket, resolvedHome: InetSocketAddress) {
        homeAddress = resolvedHome
        cellularGate.set(socket)
        cellularReady = true
        // The bind ends the cellular faults and only those: the sends and
        // receives that failed used a socket that is gone. A fault towards the
        // router is not cellular's to clear.
        faults.cleared(FaultSource.CELLULAR)
        faults.cleared(FaultSource.CELL_SEND)
        faults.cleared(FaultSource.CELL_RECEIVE)
        // THE TRANSITION, not the per-packet drop. `dropped upstream:
        // cellular not ready` sits inside the pump loop, and recording
        // there would write thousands of lines a second to flash. This is
        // the moment the answer changes, which is the only moment worth a
        // line: it is the timestamp that says how long after boot the
        // phone actually became able to carry.
        BootLog.record(
            this,
            "cellular",
            "bound: home=${config.homeHost} resolved on the cellular network",
        )
        carrier = CarrierInfo.read(this)
        // The radio has only now said which network it registered on. A
        // phone that started the relay in a tunnel would otherwise keep
        // announcing a label with no carrier in it, which is the very thing
        // an Android leg exists to stop doing.
        relabelAnnouncement()
        // The gate just opened: announce now, not at the next renewal.
        announcer.wake()
        publish()
    }

    private fun onCellularBindFailed(error: IOException, nextRetryDelayMs: Long) {
        cellularGate.set(null)
        homeAddress = null
        cellularReady = false
        faults.failed(FaultSource.CELLULAR, "cellular bind failed: ${error.message}")
        errors.incrementAndGet()
        Log.w(TAG, "cellular bind failed; retrying in ${nextRetryDelayMs}ms", error)
        announcer.wake()
        publish()
    }

    private fun onCellularLost() {
        // Aeroplane mode, no data plan, or the radio dropped. Say so
        // rather than sitting in a state that looks like "starting".
        cellularGate.set(null)
        homeAddress = null
        cellularReady = false
        faults.failed(FaultSource.CELLULAR, "cellular lost; the relay is not carrying")
        BootLog.record(
            this,
            "cellular",
            "LOST: the relay is no longer carrying",
        )
        stayAwakeToRecover()
        // The gate just closed: withdraw the leg now, not when its lease runs out.
        announcer.wake()
        publish()
    }

    // ---- what the system says about mobile data (zippie#911) -------------

    /**
     * WATCH mobile data, with a request that outlives rest.
     *
     * requestNetwork, not registerNetworkCallback. A phone that relays is on
     * the router's wifi, and with wifi up Android may take mobile data down
     * once no app asks for it. [rest] gives the relay's own request back, so a
     * watcher that only listened could wait for a network nobody asks for, and
     * the phone would rest for good after its mobile data returned.
     *
     * It costs a running relay nothing: the same request is already held to
     * bind the socket. It does not override the user or the network either:
     * in aeroplane mode, with mobile data off or with no service the request
     * just waits. Every callback re-reads the system's own list of networks
     * rather than trusting one network object.
     *
     * ON THE CALLBACK THREAD, like everything else here, so the rule and all
     * it touches are driven by one thread.
     */
    private fun watchMobileData() {
        val cm = connectivity
        if (cm == null) {
            Log.w(TAG, "no ConnectivityManager; mobile data is not observed")
            return
        }
        val handler = callbackHandler
        if (handler == null) {
            Log.w(TAG, "no callback thread; mobile data is not observed")
            return
        }
        val request = cellularRequest
        if (request == null) {
            Log.w(TAG, "no cellular request; mobile data is not observed")
            return
        }
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = onMobileData(mobileDataNow())
            override fun onLost(network: Network) = onMobileData(mobileDataNow(lost = network))
            override fun onCapabilitiesChanged(
                network: Network,
                caps: NetworkCapabilities,
            ) = onMobileData(mobileDataNow())
        }
        mobileDataCallback = callback
        try {
            cm.requestNetwork(request, callback, handler)
        } catch (e: SecurityException) {
            mobileDataCallback = null
            note("cannot observe mobile data: ${e.message}", FaultSource.CELLULAR)
            return
        }
        // What the system says NOW, on the callback thread like every other
        // message. A phone that starts with no mobile data must not offer
        // itself until the system says there is some.
        handler.post { onMobileData(mobileDataNow()) }
    }

    /** The system's own answer: is there a cellular network with INTERNET?
     *  [lost] is the network a message just called gone, which the list may
     *  still hold for a moment. */
    private fun mobileDataNow(lost: Network? = null): Boolean {
        val cm = connectivity ?: return false
        return cm.allNetworks.any { network ->
            if (network == lost) return@any false
            val caps = cm.getNetworkCapabilities(network)
            caps != null &&
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        }
    }

    /** Seconds on a clock that keeps running while the phone sleeps, which is
     *  what a gap measured across sleep needs. */
    private fun nowS(): Double = SystemClock.elapsedRealtime() / 1000.0

    private fun onMobileData(available: Boolean) {
        if (!running) return
        val now = nowS()
        val replies = downDatagrams.get()
        val before = offer.phase
        var effect = offer.mobileData(available, now, replies)
        if (effect == MobileDataOffer.Effect.REST && available) {
            // The message that found the hold over may be the one that says
            // mobile data is back. The gap was longer than the hold, so the leg
            // goes first; the same system's word, read once more, is what makes
            // the phone offer itself again. The new announcer waits for the
            // goodbye of the old one (LegAnnouncer.start).
            rest()
            effect = offer.mobileData(true, now, replies)
        }
        when (effect) {
            MobileDataOffer.Effect.REST -> rest()
            MobileDataOffer.Effect.OFFER -> startOffering()
            MobileDataOffer.Effect.NONE -> settle(
                enteredHold = !available &&
                    before != MobileDataOffer.Phase.HOLDING &&
                    offer.phase == MobileDataOffer.Phase.HOLDING,
            )
        }
    }

    private fun onHoldExpired() {
        if (!running) return
        if (offer.holdExpired(nowS()) == MobileDataOffer.Effect.REST) rest() else settle(enteredHold = false)
    }

    /**
     * Arm the hold's one timer, or cancel it when none is owed, and bring the
     * announcer in line with what the phone may do.
     */
    private fun settle(enteredHold: Boolean) {
        val handler = callbackHandler ?: return
        handler.removeCallbacks(holdRunnable)
        val remaining = offer.holdEnds(nowS())
        if (remaining != null) {
            handler.postDelayed(holdRunnable, (remaining * 1000.0).toLong())
            if (enteredHold && announcer.hasLeg) {
                // The leg is kept through the gap, and both the renewal and the
                // hold's timer wait on clocks that stop in sleep: without the
                // processor the leg would expire in a tunnel while the phone
                // still counted it as kept.
                stayAwakeForHold((remaining * 1000.0).toLong() + HOLD_AWAKE_MARGIN_MS)
            }
        }
        when {
            // Told to leave already, and nothing may run. A second message
            // while the goodbye is still going out must not stop the worker
            // that is sending it.
            offer.isResting -> Unit
            // No leg to keep: silent from the first message that says there
            // is no mobile data.
            !mayAnnounce -> if (isAnnouncing) announcer.stop(LegAnnouncer.WITHDRAW_NETWORK_LOST)
            !isAnnouncing -> startAnnouncing()
        }
    }

    /**
     * No mobile data for the whole hold. The leg is withdrawn once, and
     * everything that could send is stopped: the announcer, the heartbeat and
     * its name lookups, and the cellular request with its bind retries and
     * stall watchdog. The hold's timer is cancelled. What stays is the
     * watcher's request to the system, which is what wakes the phone again.
     */
    private fun rest() {
        callbackHandler?.removeCallbacks(holdRunnable)
        if (isAnnouncing) {
            announcer.leave(LegAnnouncer.WITHDRAW_NETWORK_LOST)
        } else {
            announceState = "Not announcing: $RESTING"
            announceOutcome = AnnounceOutcome.Held(RESTING)
            releaseRecovery()
        }
        heartbeatThread?.interrupt()
        heartbeatThread = null
        withdrawCellularRequest()
        BootLog.record(
            this,
            "cellular",
            "RESTING: no mobile data for ${MobileDataOffer.HOLD_SECONDS.toInt()}s; the leg is withdrawn " +
                "and nothing runs until the system reports mobile data again",
        )
        publish()
    }

    /** The system reports mobile data again: offer the relay, as on a start. */
    private fun startOffering() {
        BootLog.record(this, "cellular", "OFFERING: the system reports mobile data again")
        requestCellular()
        startAnnouncing()
        startHeartbeat()
        publish()
    }

    /** Give the cellular request back. Under the same lock as the re-request,
     *  and stopping the controller cancels its bind retries and its watchdog. */
    private fun withdrawCellularRequest() {
        synchronized(cellularRequestLock) {
            networkCallback?.let { callback ->
                try {
                    connectivity?.unregisterNetworkCallback(callback)
                } catch (e: IllegalArgumentException) {
                    Log.w(TAG, "cellular callback was not registered", e)
                }
            }
            networkCallback = null
        }
        cellularController?.stop()
        cellularController = null
    }

    // ---- forwarding ------------------------------------------------------

    private fun pumpUp() {
        val buffer = ByteArray(MAX_DATAGRAM)
        val rxPacket = DatagramPacket(buffer, buffer.size)
        val txPacket = DatagramPacket(buffer, 0)
        while (running) {
            val lan = lanSocket ?: break
            rxPacket.setData(buffer, 0, buffer.size)
            try {
                lan.receive(rxPacket)
            } catch (e: Exception) {
                if (running) noteRateLimited("upstream receive: ${e.message}", FaultSource.LAN_RECEIVE)
                continue
            }
            faults.worked(FaultSource.LAN_RECEIVE)
            // A RESTING PHONE SENDS NOTHING (zippie#911). The router may still
            // be waking a leg it has not yet given up on; those datagrams are
            // dropped without a word, as a phone with no mobile data must.
            if (offer.isResting) continue
            if (!guard.accept(rxPacket.address, rxPacket.port)) continue

            // THE ONE PLACE INBOUND EVIDENCE IS RECORDED, and BEFORE the
            // forwarding decision below - so a router dialling a phone whose
            // cellular has died still shows up as a router that is dialling
            // (ZippieCompanionKit/CellularRelay.swift, quadseven/zippie#44).
            // guard.accept() has already proven the source is the router;
            // everything from here on is about whether THIS PHONE can get the
            // bytes out, which is a separate question from whether the router
            // is there.
            val inboundAtMs = System.currentTimeMillis()
            unansweredSinceMs = LegReport.unansweredSince(unansweredSinceMs, lastRouterInboundAtMs, inboundAtMs)
            lastRouterInboundAtMs = inboundAtMs

            // THE CAP IS ENFORCED, NOT DISPLAYED. A budget that only warns is
            // what produces a surprise bill, and this phone is the one place in
            // the system where the data is metered and someone else pays for it.
            if (!withinBudget()) {
                budgetBlocked.incrementAndGet()
                continue
            }
            // Not the gate alone: the router goes on sending until the goodbye arrives.
            if (!roamingNow().mayCarry) continue
            val cell = cellSocket
            val home = homeAddress
            if (cell == null || home == null) {
                // Dropped rather than queued. A relay that buffers while its
                // uplink is down delivers a burst of stale packets when it
                // recovers, which is worse for a reordering transport than loss.
                noteRateLimited("dropped upstream: cellular not ready", FaultSource.CELL_SEND)
                continue
            }
            try {
                txPacket.setData(buffer, 0, rxPacket.length)
                txPacket.socketAddress = home
                cell.send(txPacket)
                faults.worked(FaultSource.CELL_SEND)
                upDatagrams.incrementAndGet()
                upBytes.addAndGet(rxPacket.length.toLong())
                pace.traffic(relayedBytes())
                // BOTH directions count against the cap. The carrier bills for
                // the download too, and on a phone that is the larger half.
                ledger.record(rxPacket.length.toLong())
            } catch (e: Exception) {
                noteRateLimited("up: ${e.message}", FaultSource.CELL_SEND)
            }
        }
    }

    private fun pumpDown() {
        val buffer = ByteArray(MAX_DATAGRAM)
        val rxPacket = DatagramPacket(buffer, buffer.size)
        val txPacket = DatagramPacket(buffer, 0)
        while (running) {
            val cell = cellularGate.awaitSocket() ?: break
            rxPacket.setData(buffer, 0, buffer.size)
            try {
                cell.receive(rxPacket)
            } catch (e: Exception) {
                // Expected when the socket is swapped out under us; the next
                // iteration picks up the replacement.
                if (running && cellSocket === cell) {
                    noteRateLimited("downstream receive: ${e.message}", FaultSource.CELL_RECEIVE)
                }
                continue
            }
            faults.worked(FaultSource.CELL_RECEIVE)
            lastHomeReplyAtMs = System.currentTimeMillis()
            unansweredSinceMs = null
            // THE TWO SILENT DROPS (#186).
            //
            // These were bare `?: continue`. No counter, no note, nothing - so a
            // relay in either state forwarded UPSTREAM perfectly, reported
            // `Carrying` honestly (that verdict only requires inbound-from-router
            // plus upDatagrams > 0), and dropped every reply on the floor.
            //
            // Measured 2026-08-17: home RECEIVED the router's keepalives via this
            // phone and SENT replies, while the router's own packet counters read
            // `replies_in=0` for the whole outage. Everything upstream was working
            // and the return path evaporated here, invisibly. Naming which of the
            // two it was is the difference between a diagnosis and a guess.
            val peer = guard.peer
            if (peer == null) {
                downDroppedNoPeer.incrementAndGet()
                noteRateLimited("down dropped: no router peer learned yet", FaultSource.LAN_SEND)
                continue
            }
            val lan = lanSocket
            if (lan == null) {
                downDroppedNoSocket.incrementAndGet()
                noteRateLimited("down dropped: LAN socket is gone", FaultSource.LAN_SEND)
                continue
            }
            try {
                txPacket.setData(buffer, 0, rxPacket.length)
                txPacket.socketAddress = peer
                lan.send(txPacket)
                faults.worked(FaultSource.LAN_SEND)
                downDatagrams.incrementAndGet()
                downBytes.addAndGet(rxPacket.length.toLong())
                pace.traffic(relayedBytes())
                ledger.record(rxPacket.length.toLong())
            } catch (e: Exception) {
                downDroppedSendError.incrementAndGet()
                noteRateLimited("down: ${e.message}", FaultSource.LAN_SEND)
            }
        }
    }

    /** True while the relay may still spend cellular. Checked on the way UP, the
     *  only direction we can actually refuse: once home has sent something down,
     *  the bytes are already paid for. */
    private fun withinBudget(): Boolean {
        val verdict = ledger.verdict()
        if (verdict.isAllowed) {
            if (budgetExhausted != null) {
                // A rollover re-opened the tap; say so rather than leaving the
                // old message describing a state that has ended.
                budgetExhausted = null
                publish()
            }
            return true
        }
        if (budgetExhausted != verdict.reason) {
            budgetExhausted = verdict.reason
            publish()
        }
        return false
    }

    // ---- reporting -------------------------------------------------------

    /**
     * Rewrites the report on an interval even when nothing changed, 2 seconds
     * in use and 10 while the leg is idle ([LegPace]), so a dead pump reads as "not reporting" rather than leaving its last counters
     * on screen looking current. It is also where the byte counters are
     * persisted, because a process kill gives no warning.
     */
    private fun startHeartbeat() {
        heartbeatThread?.interrupt()
        pace.reset()
        val next = Thread({
            var sinceSaveMs = 0L
            val mine = Thread.currentThread()
            // Ends at rest (zippie#911): the heartbeat is one of the things a
            // phone with no mobile data must not send, and nothing at rest
            // rewrites the report it left behind.
            while (running && heartbeatThread === mine) {
                // Refresh battery-exemption status only on the heartbeat thread
                // so packet threads calling publish() never invoke PowerManager
                // Binder IPC.
                batteryExemptionCache.get()
                // Judged before the report is written: the report says which
                // beat follows it, and its limits depend on that.
                pace.beat(SystemClock.elapsedRealtime(), relayedBytes())
                val pauseMs = pace.everyMs
                publish()
                ispResolver.update(pace.idle)
                // Answers from home empty the wait that earlier silent rejoins
                // built up. The rule belongs to the callback thread, so the
                // count is handed over rather than read across threads.
                callbackHandler?.post { offer.homeReplies(downDatagrams.get()) }
                sinceSaveMs += pauseMs
                if (sinceSaveMs >= LEDGER_SAVE_INTERVAL_MS) {
                    saveLedger()
                    sinceSaveMs = 0
                }
                try {
                    pace.await(pauseMs)
                } catch (e: InterruptedException) {
                    break
                }
            }
        }, "zippie-relay-heartbeat")
        heartbeatThread = next
        next.start()
    }

    private fun relayedBytes(): Long = upBytes.get() + downBytes.get()

    private fun note(message: String, source: FaultSource) {
        errors.incrementAndGet()
        faults.failed(source, message)
        Log.w(TAG, message)
        publish()
    }

    /**
     * note() for something that can happen on EVERY datagram.
     *
     * Packet-loop errors can fire thousands of times a second during a cellular
     * outage or socket fault, so an unconditional note() would bury the signal
     * in logs and status publishes. This counts every error while emitting at
     * most one Log.w + publish() per RENOTE_MS for a repeated message.
     */
    private fun noteRateLimited(message: String, source: FaultSource) {
        dropNoteLimiters[source.ordinal].record(message)
    }

    private fun fail(message: String) {
        faults.failed(FaultSource.RELAY, message)
        Log.e(TAG, message)
        publish()
    }

    /**
     * The one Android call that answers "will this process keep being
     * scheduled". Isolated here because it throws "Stub!" against the stub
     * android.jar the unit tests run on - the DECISION lives in
     * [BatteryExemption], which takes this Boolean and is provable.
     *
     * Defaults TRUE on failure, deliberately. A false reading would put a
     * warning on the screen of a phone that is fine, and a warning that cries
     * wolf is worse than none - the router's own view is the backstop.
     */
    private fun readIgnoringBatteryOptimizations(): Boolean = try {
        val pm = getSystemService(android.os.PowerManager::class.java)
        pm?.isIgnoringBatteryOptimizations(packageName) ?: true
    } catch (e: RuntimeException) {
        Log.w(TAG, "could not read battery optimization status", e)
        true
    }

    private fun currentLedgerSnapshot(): LedgerSnapshot {
        val verdict = ledger.verdict()
        return LedgerSnapshot(
            dayUsed = ledger.dayUsed,
            monthUsed = ledger.monthUsed,
            budgetExhausted = !verdict.isAllowed,
        )
    }

    private fun snapshot(): RelayStats {
        val ledgerReady = ::ledger.isInitialized
        val seenFaults = faults.snapshot()
        return RelayStats(
            listening = lanSocket != null,
            cellularReady = cellularReady,
            upDatagrams = upDatagrams.get(),
            upBytes = upBytes.get(),
            downDatagrams = downDatagrams.get(),
            downBytes = downBytes.get(),
            errors = errors.get(),
            rejectedSources = guard.rejected,
            budgetBlocked = budgetBlocked.get(),
            downDroppedNoPeer = downDroppedNoPeer.get(),
            downDroppedNoSocket = downDroppedNoSocket.get(),
            downDroppedSendError = downDroppedSendError.get(),
            budgetExhausted = budgetExhausted,
            roamingHeld = roamingNow().held,
            lastError = RelayFaults.current(seenFaults),
            faults = seenFaults,
            dayUsedBytes = if (ledgerReady) ledger.dayUsed else 0,
            monthUsedBytes = if (ledgerReady) ledger.monthUsed else 0,
            budget = if (ledgerReady) ledger.budget else DataBudget.unlimited,
            carrier = carrier,
            announce = announceState,
            announceOutcome = announceOutcome,
            lastRouterInboundAtMs = lastRouterInboundAtMs,
            lastHomeReplyAtMs = lastHomeReplyAtMs,
            unansweredSinceMs = unansweredSinceMs,
            ignoringBatteryOptimizations = batteryExemptionCache.cachedValue(),
            resting = offer.isResting,
        )
    }

    private fun publish() {
        val stats = snapshot()
        RelayStatusStore.publish(this, stats, everyMs = pace.everyMs)
        val text = stats.summary
        // Only when the words change. Rewriting an identical notification a few
        // times a second is work the system does not need.
        if (text != notificationText) {
            notificationText = text
            notificationManager()?.notify(NOTIFICATION_ID, buildNotification(text))
        }
    }

    private fun saveLedger() {
        if (!::ledger.isInitialized) return
        val verdict = ledger.verdict()
        val current = LedgerSnapshot(
            dayUsed = ledger.dayUsed,
            monthUsed = ledger.monthUsed,
            budgetExhausted = !verdict.isAllowed,
        )
        if (!ledgerSaveGate.shouldPersist(current)) return
        val encoded = BudgetLedgerCodec.encode(ledger)
        RelayConfiguration.prefs(this).edit()
            .putString(KEY_LEDGER, encoded)
            .apply()
        if (!verdict.isAllowed && !BootConfigStore.persistExhaustedLedger(this, encoded)) {
            Log.e(TAG, "could not persist exhausted data budget for locked boot")
        }
        ledgerSaveGate.markPersisted(current)
    }

    // ---- foreground plumbing --------------------------------------------

    private fun notificationManager(): NotificationManager? =
        getSystemService(NotificationManager::class.java)

    private fun ensureChannel() {
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.relay_channel_name),
            // LOW: ongoing and worth being able to see, never worth a sound at
            // 70mph.
            NotificationManager.IMPORTANCE_LOW,
        ).apply { description = getString(R.string.relay_channel_description) }
        notificationManager()?.createNotificationChannel(channel)
    }

    private fun goForeground(text: String) {
        // The type is passed here as well as declared in the manifest: from
        // Android 14 the system checks the value given to startForeground, and
        // connectedDevice additionally requires a permission from its
        // prerequisite list - CHANGE_NETWORK_STATE, which the relay needs anyway
        // to request the cellular network.
        startForeground(
            NOTIFICATION_ID,
            buildNotification(text),
            ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE,
        )
    }

    private fun buildNotification(text: String): Notification {
        val open = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE,
        )
        val stop = PendingIntent.getForegroundService(
            this,
            1,
            Intent(this, RelayService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_IMMUTABLE,
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setContentTitle(getString(R.string.relay_notification_title))
            .setContentText(text)
            // A platform glyph: this app has no icon assets yet, and a blank
            // square in the status bar would be worse than a borrowed arrow.
            .setSmallIcon(android.R.drawable.stat_sys_upload)
            .setOngoing(true)
            .setContentIntent(open)
            .addAction(
                Notification.Action.Builder(
                    Icon.createWithResource(this, android.R.drawable.ic_menu_close_clear_cancel),
                    getString(R.string.relay_stop),
                    stop,
                ).build(),
            )
            .build()
    }

    override fun onDestroy() {
        running = false
        // FIRST, so the goodbye goes out while the process is still alive. The
        // withdraw itself happens on the announce thread - this call only signals
        // it - because onDestroy runs on the main thread, where any network call
        // is NetworkOnMainThreadException. Without the goodbye the leg would
        // linger for up to its 45s lease, and the router would keep dialling a
        // phone that has stopped relaying.
        // Off by choice (zippie#522): say so in the goodbye, so the router does not read the
        // leg's departure as a failure. Read here, on the main thread, from prefs and restrictions only.
        announcer.stop(
            reason = if (AndroidManagedConfig.optOut(this) != null) {
                LegAnnouncer.WITHDRAW_OFF_BY_CHOICE
            } else {
                stopReason ?: LegAnnouncer.WITHDRAW_SERVICE_STOPPED
            },
        )
        releaseRecovery()
        heartbeatThread?.interrupt()
        heartbeatThread = null
        saveLedger()
        mobileDataCallback?.let { callback ->
            try {
                connectivity?.unregisterNetworkCallback(callback)
            } catch (e: IllegalArgumentException) {
                Log.w(TAG, "mobile data callback was not registered", e)
            }
        }
        mobileDataCallback = null
        synchronized(cellularRequestLock) {
            networkCallback?.let { callback ->
                try {
                    connectivity?.unregisterNetworkCallback(callback)
                } catch (e: IllegalArgumentException) {
                    Log.w(TAG, "network callback was not registered")
                }
            }
            networkCallback = null
        }
        cellularController?.stop()
        cellularController = null
        callbackHandler?.removeCallbacksAndMessages(null)
        callbackHandler = null
        callbackThread?.quitSafely()
        callbackThread = null
        wifiPinCallback?.let { callback ->
            try {
                connectivity?.unregisterNetworkCallback(callback)
            } catch (e: IllegalArgumentException) {
                Log.w(TAG, "wifi pin callback was not registered")
            }
        }
        wifiPinCallback = null
        wifiPinThread?.quitSafely()
        wifiPinThread = null
        pinnedNetwork = null
        legPinned = false
        lanSocket?.close()
        lanSocket = null
        cellularGate.stop()
        homeAddress = null
        cellularReady = false
        // Cleared rather than zeroed: absent means "nothing is running", which
        // is the truth after a stop, whereas a zeroed report reads as "running
        // and carrying nothing". Mirrors to disk too (RelayReportFile.clear),
        // or a widget reading the persisted record would show this leg's
        // corpse forever.
        RelayStatusStore.clear(this)
        unregisterRestrictionsReceiver()
        super.onDestroy()
    }

    // ---------------------------------------------------------------- policy

    private var restrictionsReceiver: RestrictionsChangedReceiver? = null

    /**
     * Pick up an MDM configuration change without a restart.
     *
     * Reading policy once at startup is enough for an app somebody opens. This
     * one is meant never to be opened - a phone gets enrolled, handed a token,
     * and left alone - so a pushed token that waits for the next process start
     * may wait forever.
     *
     * Only the CONFIGURATION is refreshed. The relay is not started or
     * restarted here: a restriction edit must not be able to turn on cellular
     * relaying with no other signal, and tearing down a carrying leg to apply a
     * changed comment field would be worse than applying it late.
     */
    private fun registerRestrictionsReceiver() {
        if (restrictionsReceiver != null) return
        val r = RestrictionsChangedReceiver { updated ->
            // A muster change that opts this phone out ends a running relay now, not at the
            // next restart (zippie#522). Nothing else here stops the service: an unrelated
            // restriction edit must not tear down a carrying leg.
            if (AndroidManagedConfig.optOut(this) != null) {
                BootLog.record(this, "relay", "restrictions changed: opted out, stopping")
                BootReceiver.cancelRetry(this)
                stopSelf()
            } else {
                updated.validated()
                    .onSuccess {
                        config = it
                        if (::ledger.isInitialized) ledger.budget = it.budget
                        startAnnouncing()
                    }
                    .onFailure { Log.w(TAG, "restrictions changed: kept the old configuration: ${it.message}") }
            }
        }
        restrictionsReceiver = r
        registerReceiver(r, IntentFilter(Intent.ACTION_APPLICATION_RESTRICTIONS_CHANGED))
    }

    private fun unregisterRestrictionsReceiver() {
        restrictionsReceiver?.let {
            // Swallowed deliberately: unregistering one that was never
            // registered throws, and a crash during teardown would lose the
            // real stop reason.
            runCatching { unregisterReceiver(it) }
        }
        restrictionsReceiver = null
    }

}

/**
 * Rate-limits repeating packet-loop error notifications (`Log.w` + `publish`)
 * to at most once per [renoteMs] while still counting and recording every error.
 */
internal class DropNoteRateLimiter(
    private val renoteMs: Long = DEFAULT_RENOTE_MS,
    private val onErrorCounted: () -> Unit,
    private val onRecordLastError: (String) -> Unit,
    private val onEmit: (String) -> Unit,
) {
    private var lastNoteAtMs: Long = 0L
    private var lastNoteText: String? = null

    @Synchronized
    fun record(message: String, nowMs: Long = System.currentTimeMillis()): Boolean {
        onErrorCounted()
        onRecordLastError(message)
        val elapsed = nowMs - lastNoteAtMs
        if (message == lastNoteText && elapsed >= 0L && elapsed < renoteMs) {
            return false
        }
        lastNoteText = message
        lastNoteAtMs = nowMs
        onEmit(message)
        return true
    }

    companion object {
        const val DEFAULT_RENOTE_MS: Long = 30_000L
    }
}
