package app.zippie.companion

import android.app.Application
import android.util.Log
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.IOException

/**
 * What the status screen renders.
 *
 * THE RULE THIS TYPE EXISTS TO ENFORCE: never state something that has not been
 * measured. Every failure this system has had reads as "connected but carrying
 * nothing" - a leg up on keepalives while delivering zero. So nulls survive all
 * the way to the screen instead of being defaulted on the way through.
 */
data class BondUiState(
    val decision: ModeDecision = ModeDecision(RouterProximity.UNREACHABLE, undetermined = true),
    val legs: List<Leg> = emptyList(),
    val headline: String = "Checking",
    val subhead: String = "Asking the router what the bond looks like.",
    /** Null until the router has answered at least once. */
    val datapath: String? = null,
    /** The router answered with a shape that carried no `paths` key at all -
     *  different from a bond with no links, and worth saying out loud. */
    val pathsMissing: Boolean = false,
    /** Verbatim, because it is usually the only clue: a certificate error
     *  and a router that is switched off produce very different messages and the
     *  same blank screen. */
    val consoleError: String? = null,
    val consoleUrl: String? = null,
    val fetchedAtMs: Long? = null,
    val relay: RelayReport? = null,
    val carrier: CarrierInfo? = null,
    val localIp: String? = null,
    val listenPort: Int = RelayConfiguration().listenPort,
    /** The key this phone announces itself under, so the row in the router's
     *  list can be found by name rather than guessed at. Null until one has been
     *  minted. */
    val legName: String? = null,
    /** Whether a console write token is stored. The token itself is never read
     *  back into the UI: announcing needs it, looking at it does not. */
    val hasAnnounceToken: Boolean = false,
    /** Effective endpoint settings (MDM policy merged over local storage). */
    val homeHost: String = "",
    val homePort: Int = RelayConfiguration().homePort,
    val consoleLanHost: String = "",
    /** Keys currently controlled by MDM so the UI can mark them read-only. */
    val managedKeys: Set<String> = emptySet(),
    /** Validation error from the most recent endpoint save attempt, if any. */
    val endpointError: String? = null,
    /** True after the most recent endpoint save succeeded. */
    val endpointSaved: Boolean = false,
    /**
     * The bond's throughput over the last few minutes, computed from the byte
     * counters in polls this app was already making.
     *
     * SURVIVES A FAILED POLL, unlike [legs]. The rows are dropped when the
     * console stops answering because a stale row claims to be current; a chart
     * is explicitly a record of the past, and dropping it would hide the one
     * thing that outage is evidence of.
     */
    val throughput: BondThroughput.Chart = BondThroughput.Chart.EMPTY,
    val nowMs: Long = System.currentTimeMillis(),
    /** Whether [legs] describes the WHOLE bond (the router answered) or only
     *  what this phone can see on its own. Drives [legsHeading] and matches
     *  BondModel.swift's `bond != nil` - a heading that claimed a bond-wide
     *  count while showing a single fallback row would be wrong in the
     *  flattering direction. */
    val bondReachable: Boolean = false,
    val nearbyPeers: List<VerifiedPeer> = emptyList(),
    val nearbyNote: String? = null,
    val addingPeer: Boolean = false,
    /** The heading above the connection rows, pre-computed by [BondLegs] so
     *  the screen never has to guess at scope on its own. */
    val legsHeading: String = "What this phone carried",
) {
    fun relayVerdict(optOut: OptOut?): RelayVerdict = RelayVerdict.evaluate(
        relay,
        nowMs,
        // Match this phone by endpoint even when its leg has been renamed.
        routerSeesNothing = legs.any { it.isYou && it.neverAnswered },
        // A missing URL means no poll has completed against a configured console.
        routerReachable = consoleUrl == null || bondReachable,
        optOut = optOut,
    )

    /**
     * [measured] with the rows that come from the relay filled in from this
     * state, so Diagnostics and Relay cannot disagree.
     *
     * Taken each time the screen is drawn, not once with the other
     * measurements: a relay that starts or stops while Diagnostics is open
     * changes both screens at the same moment. A missing report, or one older
     * than [RelayReport.STALENESS_MS], contributes no announce and no byte
     * total. Those are not current (zippie#713).
     */
    fun diagnostics(measured: Diagnostics, optOut: OptOut?): Diagnostics {
        val live = relay?.takeUnless { it.isStale(nowMs) }
        val carried = live?.stats?.sessionBytes?.takeIf { it > 0 }
        return measured.copy(
            carrying = relayVerdict(optOut) is RelayVerdict.Carrying,
            lastAnnounce = live?.stats?.announceOutcome?.asDiagnostic()
                ?: DiagnosticState.NotChecked,
            bytesCarried = carried,
        )
    }
}

/** Accepted, or the router's refusal. Anything else is not an acceptance. */
private fun AnnounceOutcome.asDiagnostic(): DiagnosticState = when (this) {
    AnnounceOutcome.Accepted -> DiagnosticState.Ok()
    is AnnounceOutcome.Refused -> DiagnosticState.Failed(DiagnosticFailure.Refused(reason))
    is AnnounceOutcome.Unreachable, is AnnounceOutcome.Held -> DiagnosticState.NotChecked
}

class BondViewModel(app: Application) : AndroidViewModel(app) {

    private val _state = MutableStateFlow(BondUiState())
    val state: StateFlow<BondUiState> = _state.asStateFlow()

    /**
     * The rolling window the throughput chart is drawn from.
     *
     * Only ever touched from `refresh`, which runs on viewModelScope's main
     * dispatcher, so the reassignment needs no lock. Held here rather than in
     * BondUiState because the state object is what the screen reads and the raw
     * snapshots are not something any screen should be reading.
     *
     * FOUR POLLS is what counts as a gap. Three consecutive failed reads is
     * already a router that is not answering, and averaging the bytes either
     * side of that into a single bar would claim a shape for a stretch of time
     * nobody observed.
     */
    private var history = ThroughputHistory(maxIntervalMs = CONSOLE_INTERVAL_MS * 4)
    private val poller = ForegroundPoller(
        scope = viewModelScope,
        intervalMs = CONSOLE_INTERVAL_MS,
        onPoll = { refresh() },
    )

    init {
        // The relay reports on its own heartbeat, and the screen must follow it
        // rather than the console poll: it is the one number the phone itself
        // measured.
        viewModelScope.launch {
            RelayStatusStore.report.collect { report ->
                _state.value = _state.value.copy(
                    relay = report,
                    nowMs = System.currentTimeMillis(),
                )
            }
        }
    }

    /**
     * Starts or stops the 5-second console and telephony polling loop to match
     * the activity's `STARTED` foreground lifecycle. Returning to foreground
     * triggers an immediate [refresh].
     */
    fun setForeground(foreground: Boolean) {
        browsing = foreground
        if (!foreground) stopNearby()
        poller.setForeground(foreground)
    }

    private var browsing = false
    private var console: NearbyConsole? = null
    private var rosterJob: Job? = null
    private val discovery = NsdPeerDiscovery(AndroidNsdSource(app), GoPeerCryptoImpl())

    private fun stopNearby() {
        rosterJob?.cancel()
        console = null
        discovery.stop()
        _state.value = _state.value.copy(nearbyPeers = emptyList())
    }

    // Refresh already reads managed settings on each foreground poll. Retry a
    // failed roster read there, and retire the old browse if settings change.
    private fun browseNearby(config: RelayConfiguration) {
        if (!browsing) return
        if (console?.matches(config) == true &&
            (discovery.isRunning || rosterJob?.isActive == true)
        ) return
        stopNearby()
        if (config.consoleLanHost.isBlank() || config.announceToken.isBlank()) return
        val current = NearbyConsole(
            SystemWifiRoute(getApplication<Application>()), config.consoleLanHost,
            config.announceToken, config.consoleSpkiSha256,
        )
        console = current
        rosterJob = viewModelScope.launch {
            val roster = try {
                withContext(Dispatchers.IO) { current.roster() }
            } catch (e: IOException) {
                Log.w("Nearby", "Could not read the discovery roster", e)
                return@launch
            }
            val list = NearbyList()
            fun publish() {
                viewModelScope.launch {
                    if (console === current) _state.value = _state.value.copy(nearbyPeers = list.peers)
                }
            }
            discovery.start(
                roster,
                onVerified = { name, peer -> list.onVerified(name, peer); publish() },
                onRefused = { _, reason -> Log.i("Nearby", "Peer refused: $reason") },
                onLost = { name -> list.onLost(name); publish() },
            )
        }
    }

    fun chooseNearby(peer: VerifiedPeer) {
        val current = console ?: return
        if (_state.value.addingPeer || peer !in _state.value.nearbyPeers) return
        _state.value = _state.value.copy(addingPeer = true, nearbyNote = "Adding peer ${peer.clientId}…")
        viewModelScope.launch {
            val note = try {
                withContext(Dispatchers.IO) { current.choose(peer) }
            } catch (e: IOException) {
                e.message ?: "Could not confirm the leg edit."
            }
            _state.value = _state.value.copy(addingPeer = false, nearbyNote = note)
        }
    }

    fun refresh() {
        viewModelScope.launch {
            val context = getApplication<Application>()
            // All three touch disk or the telephony binder, and this runs every
            // few seconds behind a screen that must stay responsive.
            val managed = withContext(Dispatchers.IO) { AndroidManagedConfig.read(context) }
            val config = withContext(Dispatchers.IO) {
                ManagedConfig.merge(RelayConfiguration.load(context), managed)
            }
            browseNearby(config)
            val managedKeys = ManagedConfig.managedKeys(managed).toSet()
            val localIp = withContext(Dispatchers.IO) { LocalAddress.wifiIPv4(context) }
            val carrier = withContext(Dispatchers.IO) { CarrierInfo.read(context) }
            // READ, never minted here. The relay service mints the name when it
            // first announces; showing a name the service has not used would put
            // a leg on this screen that the router has never heard of.
            val legName = withContext(Dispatchers.IO) { LegNameStore.read(context) }
            val (result, proximity) = BondStatusClient.probe(
                config.consoleCandidates,
                wifi = ConsoleTlsPin.route(SystemWifiRoute(context)) { config.consoleSpkiSha256 },
            )
            val now = System.currentTimeMillis()

            when (result) {
                is ConsoleResult.Ok -> {
                    val status = result.status
                    publishBond(context, status, result.rawPayload)
                    val rows = BondLegs.rows(status, config.listenPort, localIp)
                    // STAMPED WITH THIS PHONE'S CLOCK, not the router's, because
                    // the interval a rate is computed over is the interval
                    // between two of THESE polls - see BondLegs.snapshot.
                    history = history.plus(BondLegs.snapshot(status, now))
                    _state.value = _state.value.copy(
                        decision = ModeDecision(proximity),
                        legs = rows,
                        headline = BondLegs.headline(rows),
                        subhead = BondLegs.subhead(rows),
                        bondReachable = true,
                        legsHeading = BondLegs.legsHeading(rows, bondReachable = true),
                        datapath = status.datapath,
                        pathsMissing = status.paths == null,
                        consoleError = null,
                        consoleUrl = config.consoleCandidates.firstOrNull {
                            it.isLocal == (proximity == RouterProximity.LOCAL)
                        }?.url,
                        fetchedAtMs = now,
                        carrier = carrier,
                        localIp = localIp,
                        listenPort = config.listenPort,
                        legName = legName,
                        hasAnnounceToken = config.announceToken.isNotEmpty(),
                        homeHost = config.homeHost,
                        homePort = config.homePort,
                        consoleLanHost = config.consoleLanHost,
                        managedKeys = managedKeys,
                        throughput = history.chart(),
                        nowMs = now,
                    )
                }

                is ConsoleResult.Failed -> {
                    publishBond(context, null, null)
                    // The last good snapshot is DROPPED rather than left on
                    // screen pretending to be current. A bond that cannot be
                    // observed is not the same as a bond that is fine.
                    //
                    // `throughput` is deliberately NOT in this copy, so the
                    // chart carries over. It is the one thing on the screen that
                    // does not claim to be current, and the outage draws itself
                    // as the break in the bars it really is once the router
                    // answers again.
                    //
                    // THE ONE ROW THIS PHONE CAN STILL VOUCH FOR, matching
                    // BondModel.swift's fallback: no console does not mean no
                    // information, it means the only information left is this
                    // phone's own relay counters. Built from whatever
                    // [RelayReport] the OTHER collector in `init` has already
                    // published - never re-fetched here, so this branch cannot
                    // disagree with the "This phone" section on the Relay tab
                    // about what the relay is doing.
                    val fallback = BondLegs.thisPhoneFallback(_state.value.relay, now)
                    // WHY IT FAILED, not just that it did (#154). Off the
                    // router's LAN the only path is the tailnet, and a phone
                    // without Tailscale times out exactly like a router that is
                    // down. This phone's own addresses separate the two.
                    val reason = withContext(Dispatchers.IO) {
                        BondStatusClient.unreachableReason(config.consoleCandidates)
                    }
                    val decision = ModeDecision(proximity, unreachableReason = reason)
                    // Logged on change only: this poll repeats every few seconds
                    // while off the tailnet.
                    if (_state.value.decision.reason != decision.reason) {
                        Log.w(TAG, "console unreachable: ${reason.logName}")
                    }
                    _state.value = _state.value.copy(
                        decision = decision,
                        legs = fallback,
                        headline = if (config.consoleCandidates.isEmpty()) {
                            "Console not configured"
                        } else if (decision.reason == UnreachableReason.NO_TAILNET_ROUTE) {
                            "Not on the tailnet"
                        } else {
                            "The router is not answering"
                        },
                        subhead = if (config.consoleCandidates.isEmpty()) {
                            "Set the HTTPS console in Relay or through managed configuration."
                        } else "Nothing on this screen can be trusted to be current.",
                        bondReachable = false,
                        legsHeading = BondLegs.legsHeading(fallback, bondReachable = false),
                        datapath = null,
                        pathsMissing = false,
                        consoleError = result.message,
                        consoleUrl = config.consoleCandidates.firstOrNull()?.url,
                        fetchedAtMs = _state.value.fetchedAtMs,
                        carrier = carrier,
                        localIp = localIp,
                        listenPort = config.listenPort,
                        legName = legName,
                        hasAnnounceToken = config.announceToken.isNotEmpty(),
                        homeHost = config.homeHost,
                        homePort = config.homePort,
                        consoleLanHost = config.consoleLanHost,
                        managedKeys = managedKeys,
                        nowMs = now,
                    )
                }
            }
        }
    }

    /**
     * Record what the console answered with, for the home-screen widget.
     *
     * THE WIDGET CANNOT FETCH IT. A widget updates in whatever process the
     * launcher happens to start, which is frequently a FRESH one, and this poll
     * is the only thing that can keep that record moving - so skipping the
     * write would leave the medium size showing the this-phone row forever
     * while looking entirely healthy.
     *
     * `status == null` means every address failed. Clearing rather than leaving
     * the last good bond on disk matches the screen's own rule, which drops it
     * rather than showing something that stopped being true; a widget aging the
     * same record out over twenty seconds instead would say the same thing much
     * more slowly, and the person reading the home screen is not the person who
     * can see the console error.
     *
     * Best-effort by construction: [RelayBondFile.publish] never throws, and a
     * full disk must not be the reason the status screen stops updating.
     */
    private fun publishBond(
        context: android.content.Context,
        status: BondStatus?,
        rawPayload: String?,
    ) {
        if (status == null || rawPayload.isNullOrEmpty()) {
            RelayBondStore.clear(context)
            return
        }
        RelayBondStore.publish(
            context,
            WidgetBondSnapshot(status, System.currentTimeMillis()),
            rawPayload,
        )
    }

    /**
     * Store the router's write token, or clear it when the field was left empty.
     *
     * NEVER LOGGED, and normalised on the way in: a token pasted from a terminal
     * carries a trailing newline, and a token pasted from a header carries
     * "Bearer ". Both produce a 401 that reads as "wrong token" and send someone
     * back to the router to copy the same string again.
     *
     * The relay reads the token when it starts announcing, so a token saved
     * while the relay is running takes effect at its next start. Said in the UI
     * rather than silently restarting the service under someone.
     */
    fun saveAnnounceToken(raw: String) {
        viewModelScope.launch {
            val context = getApplication<Application>()
            val token = ConsoleWriteToken.normalise(raw).orEmpty()
            withContext(Dispatchers.IO) {
                RelayConfiguration.saveAnnounceToken(context, token)
            }
            refresh()
        }
    }

    /**
     * Validate and persist local endpoint settings (`homeHost`, `homePort`,
     * `consoleLanHost`), preserving any stored `announceToken`, mirroring into
     * device-protected storage for locked boot, and refreshing immediately.
     *
     * MDM precedence in [ManagedConfig.merge] is untouched: if an MDM key is
     * active, [refresh] continues to surface the managed value.
     */
    fun saveEndpointSettings(homeHost: String, homePortRaw: String, consoleLanHost: String) {
        val validated = validateEndpointSettings(homeHost, homePortRaw, consoleLanHost)
        if (validated is EndpointValidation.Invalid) {
            _state.value = _state.value.copy(
                endpointError = validated.message,
                endpointSaved = false,
            )
            return
        }
        val valid = validated as EndpointValidation.Valid
        viewModelScope.launch {
            val context = getApplication<Application>()
            withContext(Dispatchers.IO) {
                saveValidatedEndpoints(
                    valid = valid,
                    loadStored = { RelayConfiguration.load(context) },
                    saveConfig = { RelayConfiguration.save(context, it) },
                    // The receiver reads a separate snapshot. Sync also updates
                    // the device-protected relay configuration from the saved values.
                    mirrorForLockedBoot = { BootConfigStore.sync(context) },
                    triggerRefresh = {},
                )
            }
            _state.value = _state.value.copy(
                endpointError = null,
                endpointSaved = true,
            )
            refresh()
        }
    }

    companion object {
        internal const val CONSOLE_INTERVAL_MS = 5_000L
        private const val TAG = "ZippieBond"
    }
}

internal sealed interface EndpointValidation {
    data class Valid(
        val homeHost: String,
        val homePort: Int,
        val consoleLanHost: String,
    ) : EndpointValidation

    data class Invalid(val message: String) : EndpointValidation
}

/**
 * Pure validator for in-app endpoint fields.
 *
 * Enforces [ManagedConfig.validConsoleLanHost] so phones never send the router
 * write token to public IPs or arbitrary hostnames.
 */
internal fun validateEndpointSettings(
    homeHost: String,
    homePortRaw: String,
    consoleLanHost: String,
): EndpointValidation {
    val host = homeHost.trim()
    if (host.isEmpty()) {
        return EndpointValidation.Invalid("Home host cannot be empty.")
    }
    val port = homePortRaw.trim().toIntOrNull()
    if (port == null || port !in 1..65535) {
        return EndpointValidation.Invalid("Home port must be between 1 and 65535.")
    }
    val validConsole = ManagedConfig.validConsoleLanHost(consoleLanHost)
        ?: return EndpointValidation.Invalid(
            "Router console must be a private IP literal or localhost with a valid port (host:port).",
        )
    return EndpointValidation.Valid(
        homeHost = host,
        homePort = port,
        consoleLanHost = validConsole,
    )
}

/**
 * Persists validated endpoint fields without overwriting the stored
 * `announceToken` or other unrelated preferences, then mirrors into
 * device-protected storage for locked boot and triggers a refresh.
 */
internal fun saveValidatedEndpoints(
    valid: EndpointValidation.Valid,
    loadStored: () -> RelayConfiguration,
    saveConfig: (RelayConfiguration) -> Unit,
    mirrorForLockedBoot: () -> Unit,
    triggerRefresh: () -> Unit,
): RelayConfiguration {
    val updated = loadStored().copy(
        homeHost = valid.homeHost,
        homePort = valid.homePort,
        consoleLanHost = valid.consoleLanHost,
    )
    saveConfig(updated)
    mirrorForLockedBoot()
    triggerRefresh()
    return updated
}

/**
 * Lifecycle-scoped poller for [BondViewModel].
 *
 * Runs [onPoll] immediately when entering the foreground and repeats every
 * [intervalMs] until [setForeground] is called with `false`, cancelling the
 * coroutine so backgrounded activities stop polling router HTTP and telephony.
 */
internal class ForegroundPoller(
    private val scope: CoroutineScope,
    private val intervalMs: Long,
    private val onPoll: () -> Unit,
    private val delayFn: suspend (Long) -> Unit = { delay(it) },
) {
    private var job: Job? = null

    val isPolling: Boolean
        get() = job?.isActive == true

    fun setForeground(foreground: Boolean) {
        if (foreground) start() else stop()
    }

    private fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            while (true) {
                onPoll()
                delayFn(intervalMs)
            }
        }
    }

    private fun stop() {
        job?.cancel()
        job = null
    }
}
