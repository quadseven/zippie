import Foundation
import Network
import NetworkExtension
import ZippieCompanionKit
import os

/// The background execution context for the cellular relay (ADR 0020, phase 2).
///
/// WHY A PACKET TUNNEL WHEN WE DO NOT WANT TO TUNNEL ANYTHING
/// ----------------------------------------------------------
///
/// `NEPacketTunnelProvider` exists to capture the DEVICE's traffic and carry it
/// somewhere. That is emphatically not what we want. We want the opposite: this
/// phone's own traffic must keep flowing exactly as it does today - over the
/// zippie router's wifi, through the bond, with wireless CarPlay unaffected -
/// while a separate socket relays SOMEBODY ELSE'S bytes over the cellular
/// radio.
///
/// We are here for one property only: an `NEPacketTunnelProvider` is the one
/// self-serve mechanism on iOS that gives a third-party process indefinite
/// background execution WITH the network up. Phase 1 proved the relay works and
/// proved the limitation in the same breath - the moment the screen locks, iOS
/// suspends the app and the leg dies. Everything else on the menu is worse:
///
///   - Background tasks (`BGTaskScheduler`) are minutes apart and seconds long.
///   - The silent-audio and VoIP-PushKit keepalive tricks are dead. Since
///     iOS 13 a VoIP push that does not report a call terminates the app.
///   - `NEDNSProxyProvider` and `NEAppProxyProvider` (per-app VPN) need a
///     supervised or MDM-managed device. This phone is neither.
///   - `NEHotspotHelper` is the one entitlement that IS still Apple-gated by a
///     request form, and it is for captive-portal login, not sockets.
///
/// So: take the packet tunnel for its lifetime guarantees, and configure it to
/// capture nothing. See `inertNetworkSettings` for exactly how, and for the
/// risk that carries.
///
/// WHAT RUNS IN HERE
/// The unmodified `CellularRelay` from `ZippieCompanionKit` - the same actor the
/// foreground path used, not a copy. It is still a dumb hop that never parses or
/// decrypts a frame; moving it into an extension changes when it runs, not what
/// it does.
///
/// MEMORY
/// Network Extension providers are killed hard when they exceed their limit,
/// with no warning and no crash the user can see. The ceiling is undocumented
/// and has been reported around 50 MB for packet-tunnel providers. That is why
/// there is no packet buffering anywhere in the relay: the extension stays as
/// close to "a socket and a counter" as it can. The heartbeat in
/// `RelayStatusStore` exists precisely so a silent jetsam shows up in the app
/// as "not reporting" rather than as frozen counters.
///
final class PacketTunnelProvider: NEPacketTunnelProvider {
    private static let log = Logger(subsystem: "app.zippie.companion", category: "tunnel")

    private let reporter = RelayStatusReporter(defaults: RelayConfiguration.sharedDefaults)
    private var relay: CellularRelay?
    private var heartbeat: Task<Void, Never>?
    /// Runs only for a relay with no saved wifi name (see `RouterPresence`).
    private var presenceWatch: Task<Void, Never>?
    /// Set before this process cancels its own tunnel. The stop that follows
    /// is then never stored as the owner's, and the goodbye gives this reason
    /// and not the system's. Locked: a task writes it, the system's stop reads it.
    private let endingItselfBecause = OSAllocatedUnfairLock<RelayStopReason?>(initialState: nil)
    /// Set only in client mode. Nil means this is a contributor tunnel, which
    /// is the mode that has been shipping.
    private var clientTunnel: ClientTunnel?
    /// Tells the router this phone is a leg, and keeps saying so. Held here
    /// because the lease must be renewed for as long as the RELAY runs, which
    /// outlives the app.
    private let announcer = LegAnnouncer()
    /// Names the carrier behind THIS phone's cellular uplink, so the router can
    /// show it on the leg. Its queries are pinned to the cellular interface and
    /// it refreshes on its own task, so DNS never sits on the announce path:
    /// the announcer only ever reads the cached name.
    private let ispResolver = IspResolver(route: CellularDnsRoute())
    /// The system's own word about mobile data (#911). Registered for as long
    /// as the tunnel runs, resting included: it is a message rather than a
    /// timer, and a phone that is resting is waiting for exactly one of them.
    private var pathMonitor: NWPathMonitor?
    /// The one writer for `MobileDataOffer`, its hold timer, and the queue that
    /// carries out what it decides. Nil before the relay has started and after
    /// the tunnel has stopped.
    private var gate: MobileDataGate?
    /// Whether this phone has withdrawn its leg to rest. Read on the way down,
    /// where a resting phone has already said goodbye and must not say it
    /// twice. Locked because a task writes it and the system's stop reads it.
    private let resting = OSAllocatedUnfairLock<Bool>(initialState: false)

    /// The last verdict this process logged. Touched only from the heartbeat
    /// Task, which is the single writer, so no lock: adding one here would
    /// suggest a second caller exists.
    private var lastSupervisionName: String?

    // MARK: - client mode

    /// Bring up the capturing tunnel that carries this phone's own traffic.
    ///
    /// A FAILURE HERE IS FATAL TO THE START, not something to fall back from.
    /// Silently reverting to the contributor relay would leave the phone with a
    /// VPN badge, no bonded traffic, and no explanation - and if the reason was
    /// a missing pairing key, falling back would be the difference between
    /// refusing to run and running unencrypted.
    private func startClientMode(_ config: ClientConfig,
                                 completionHandler: @escaping (Error?) -> Void) {
        // CONFIGURED legs, which is not the same number as the legs that come
        // up: `ClientTunnel.start` re-pins them against the live interface list
        // and drops the ones that no longer resolve. It logs what it admitted.
        Self.log.log("starting CLIENT mode home=\(config.homeEndpoint, privacy: .public) configured legs=\(config.links.count, privacy: .public)")

        startCapturing(config, prepare: { $0.routeStateChanged = { state in
            if let defaults = RelayConfiguration.sharedDefaults {
                ClientProtectionStore.write(state, to: defaults)
            }
        } }, started: { error in
            if error == nil, let defaults = RelayConfiguration.sharedDefaults {
                ClientProtectionStore.clear(from: defaults)
            }
            completionHandler(error)
        })
    }

    /// Install the routes of `config` and carry what they capture.
    private func startCapturing(_ config: ClientConfig,
                                prepare: (ClientTunnel) -> Void,
                                started: @escaping (Error?) -> Void) {
        let tunnel = ClientTunnel(config: config, packetFlow: packetFlow)
        clientTunnel = tunnel
        prepare(tunnel)
        // A refused settings change is logged here and handed to `done`.
        // `ClientTunnel.probeHome` then keeps the previous route state, so it
        // does not claim the routes moved, and the next probe tries again.
        tunnel.applyRouteState = { [weak self] state, done in
            guard let self else {
                done(ClientTunnelError.datapathFailed("provider stopped"))
                return
            }
            self.setTunnelNetworkSettings(
                ClientTunnel.networkSettings(config, state: state)) { error in
                if let error {
                    Self.log.error("client route settings refused: \(error.localizedDescription, privacy: .public)")
                }
                done(error)
            }
        }

        setTunnelNetworkSettings(ClientTunnel.networkSettings(config, state: .capturing)) { [weak self] error in
            if let error {
                Self.log.error("client settings refused: \(error.localizedDescription, privacy: .public)")
                self?.clientTunnel = nil
                started(error)
                return
            }
            // Stopped while the system applied the settings.
            guard self?.clientTunnel === tunnel else {
                started(ClientTunnelError.datapathFailed("stopped before the start"))
                return
            }
            do {
                try tunnel.start()
                Self.log.log("client mode carrying")
                started(nil)
            } catch {
                Self.log.error("client start failed: \(error.localizedDescription, privacy: .public)")
                tunnel.stop()
                self?.clientTunnel = nil
                started(error)
            }
        }
    }

    // MARK: - private pages

    /// Carry the private addresses and nothing else. `done` gets the reason
    /// when it could not start, and the screen gets it from the shared store.
    private func startPrivateAccess(_ access: PrivateAccess,
                                    done: @escaping (Error?) -> Void) {
        func report(_ status: PrivateAccessStatus) {
            if let defaults = RelayConfiguration.sharedDefaults {
                PrivateAccessStatus.write(status, to: defaults)
            }
        }
        let config: ClientConfig
        do {
            config = access.clientConfig(frameKey: try PhoneKey.load().frameKey(for: access))
            // Said before home can answer: it proves that this process, which
            // runs behind a locked screen, can use the key the app made.
            report(.keyWorks)
        } catch {
            Self.log.error("private pages: no key: \(error.localizedDescription, privacy: .public)")
            report(.failed(error.localizedDescription))
            done(error)
            return
        }
        startCapturing(config, prepare: { $0.homeStateChanged = { state in
            report(state == .capturing ? .connected : .homeSilent)
        } }, started: { error in
            if let error { report(.failed(error.localizedDescription)) }
            done(error)
        })
    }

    /// Private pages beside a relay that already runs. The relay comes first:
    /// when this fails, the tunnel goes back to carrying nothing.
    private func addPrivateAccess(_ access: PrivateAccess) {
        startPrivateAccess(access) { [weak self] error in
            guard let error else { return }
            if (error as? PhoneKey.Failure)?.endsWithTheFirstUnlock == true {
                // The relay can start by itself before the phone has been
                // unlocked once after a restart. The key is readable after that.
                Task { [weak self] in
                    try? await Task.sleep(nanoseconds: 15_000_000_000)
                    guard let self, self.relay != nil, self.clientTunnel == nil else { return }
                    self.addPrivateAccess(access)
                }
                return
            }
            self?.setTunnelNetworkSettings(Self.inertNetworkSettings()) { error in
                if let error {
                    Self.log.error("restoring the relay's settings failed: \(error.localizedDescription, privacy: .public)")
                }
            }
        }
    }

    // MARK: - lifecycle

    override func startTunnel(options: [String: NSObject]?,
                              completionHandler: @escaping (Error?) -> Void) {
        // ONE DECISION, MADE IN THE KIT (#48). The two modes are mutually
        // exclusive - away from the router this phone bonds its OWN wifi and
        // cellular home (ADR 0022); on the router's network it lends cellular
        // to the bond instead, and running both would put two processes on one
        // UDP port. This used to be an ad hoc `providerConfiguration["client"]`
        // subscript here with the fallback order spelled out a second time in
        // `resolveConfiguration`; neither could be reached by any test, and the
        // key the app writes had drifted to not existing at all.
        let installed = resolveInstalledTunnel()
        if let defaults = RelayConfiguration.sharedDefaults { PrivateAccessStatus.clear(from: defaults) }
        switch installed {
        case let .client(clientConfig):
            startClientMode(clientConfig, completionHandler: completionHandler)
            return
        case let .privateOnly(access):
            startPrivateAccess(access, done: completionHandler)
            return
        case let .refuse(why):
            // Refusing beats guessing. A provider that defaulted its way past a
            // missing configuration would come up green and spray the router's
            // frames at an endpoint nobody chose - indistinguishable, from the
            // phone, from a working leg. And a client key that will not parse
            // must NOT become a contributor relay: away from the router that
            // spends metered data on a bond that cannot hear this phone.
            Self.log.error("start refused: \(installed.summary, privacy: .public)")
            completionHandler(TunnelStartError.refused(why))
            return
        case let .contribute(config, source):
            // AN ERROR, even though the relay is about to run. Reaching the app
            // group means the profile the app saved did not survive - or the
            // App Group entitlement is wrong, which fails silently in the other
            // direction too. A relay that quietly runs on a configuration from
            // an older build is how a wrong home host outlives the edit that
            // fixed it.
            if source == .appGroup {
                Self.log.error("the profile was unusable, falling back to the app group")
            }
            startContributor(config, completionHandler: completionHandler)
        }
    }

    private func startContributor(_ config: RelayConfiguration,
                                  completionHandler: @escaping (Error?) -> Void) {
        if let defaults = RelayConfiguration.sharedDefaults {
            ClientProtectionStore.clear(from: defaults)
            // A relay that is starting is not stopped by its owner, whoever
            // started it. That includes the switch in the system settings,
            // which the app never sees.
            RelayOwnerStop.clear(from: defaults)
        }
        Self.log.log("""
            starting relay home=\(config.homeHost, privacy: .public):\
            \(config.homePort, privacy: .public) listen=\(config.listenPort, privacy: .public)
            """)

        let relay = CellularRelay(config: config.relayConfig)
        self.relay = relay

        // WHEN THIS RELAY BEGAN LISTENING, captured before the loop that reads
        // it. `RelaySupervision` refuses to judge silence without an anchor,
        // and rightly: "quiet for ten minutes" and "came up a second ago" are
        // the same reading without one.
        let startedAt = Date()

        // WHETHER ANYTHING WOULD BRING THE TUNNEL BACK if this process
        // cancelled itself. Worked out from the configuration the rules were
        // built from, because the extension is handed the provider dictionary
        // and never the NETunnelProviderManager - `isOnDemandEnabled` is
        // simply not readable from this process. Asked on every pass: with no
        // saved name the answer depends on whether the console is answering.
        let presence = RouterPresence()

        // ONE GATE OWNS THE RULE THAT DECIDES WHEN A PHONE WITH NO MOBILE DATA
        // RESTS (#911). It is given the relay to read the count of answers from
        // home, and this closure to carry out what it decides - one step at a
        // time, never overlapping. Nothing else in this file feeds the rule or
        // starts or stops anything on its account.
        let gate = MobileDataGate(relay: relay) { [weak self] step in
            guard let self else { return }
            switch step {
            case .rest:
                await self.restForNoMobileData(relay: relay, config: config)
            case .offer:
                await self.offerAgain(relay: relay, config: config, presence: presence)
            case .shutdown:
                break
            }
        }
        self.gate = gate

        // Heartbeat first, so even a start that fails halfway leaves an
        // observable trail in the app group rather than silence.
        let reporter = self.reporter
        startHeartbeat(relay: relay, config: config, presence: presence,
                       startedAt: startedAt, gate: gate)

        setTunnelNetworkSettings(Self.inertNetworkSettings()) { error in
            if let error {
                // The system rejected the settings. Nothing downstream can work,
                // and a tunnel that reports connected without settings is worse
                // than one that refuses.
                Self.log.error("setTunnelNetworkSettings failed: \(error.localizedDescription, privacy: .public)")
                self.heartbeat?.cancel()
                completionHandler(error)
                return
            }
            Task {
                do {
                    try await relay.start { _ in }
                    let initialStats = await relay.currentStats()
                    await reporter.begin()
                    await reporter.record(initialStats)
                    await reporter.flush()

                    await self.startLeg(relay: relay, config: config, presence: presence)
                    self.startWatchingMobileData(gate: gate)
                    Self.log.log("relay started")
                    completionHandler(nil)
                    if let access = config.privateAccess { self.addPrivateAccess(access) }
                } catch {
                    // Almost always the UDP listener failing to bind. That means
                    // the router can never reach this phone, so the leg is dead
                    // on arrival - fail the start rather than sit connected and
                    // deaf.
                    Self.log.error("relay start failed: \(error.localizedDescription, privacy: .public)")
                    self.heartbeat?.cancel()
                    completionHandler(error)
                }
            }
        }
    }

    // MARK: - no mobile data (#911)

    /// The hold ran out with no mobile data: withdraw the leg and stop
    /// everything that sends or ticks, then say so ONCE.
    ///
    /// Called only by the gate, which calls it once - a resting phone ignores
    /// every further message until mobile data comes back. Nothing here keeps
    /// a timer or a loop: what is left is the path monitor, which is the
    /// system's own message rather than anything of ours, and the gate, which
    /// has no timer left to run.
    private func restForNoMobileData(relay: CellularRelay, config: RelayConfiguration) async {
        resting.withLock { $0 = true }
        Self.log.log("no mobile data for the whole hold: withdrawing the leg and resting")
        heartbeat?.cancel()
        heartbeat = nil
        presenceWatch?.cancel()
        presenceWatch = nil
        ispResolver.stop()
        // Read before the relay stops, so the goodbye says what the router
        // needs to know - that cellular is not usable - rather than what a
        // stopped relay looks like.
        let stats = await relay.currentStats()
        await relay.stop()
        if let announce = config.announceConfig {
            await announcer.stop(announce, report: LegReport.from(stats))
        }
        // ONE report, and it is the last thing written until the phone offers
        // again: the heartbeat that would have rewritten it is already gone.
        await reporter.setResting(true)
        await reporter.flush()
    }

    /// Mobile data is back: start everything that was stopped, with no tap.
    ///
    /// Also called only by the gate, and only from a rest. The resting report
    /// is undone here and the heartbeat's first pass writes it, so the screen
    /// stops saying the phone is resting the moment it is not - a report only
    /// the rest and offer paths set, which no counter update can quietly
    /// change either way.
    private func offerAgain(relay: CellularRelay, config: RelayConfiguration,
                            presence: RouterPresence) async {
        guard let gate = self.gate else { return }
        resting.withLock { $0 = false }
        await reporter.setResting(false)
        Self.log.log("mobile data is back: offering the relay again")
        do {
            try await relay.start { _ in }
        } catch {
            // Almost always the UDP listener failing to bind again. There is
            // no leg to announce, so nothing is announced; the heartbeat
            // starts anyway, so the app can see what happened.
            Self.log.error("relay restart failed: \(error.localizedDescription, privacy: .public)")
            startHeartbeat(relay: relay, config: config, presence: presence,
                           startedAt: Date(), gate: gate)
            return
        }
        await startLeg(relay: relay, config: config, presence: presence)
        startHeartbeat(relay: relay, config: config, presence: presence,
                       startedAt: Date(), gate: gate)
    }

    // MARK: - what runs beside the relay

    /// The heartbeat: the relay's counters into the app group, the count of
    /// answers from home into the rule, and supervision - once per pass.
    ///
    /// Started at the beginning and again on every offer (#911), so it is one
    /// function rather than two copies. `startedAt` is when THIS relay began
    /// listening: after an offer that is the offer, because the silence of the
    /// relay that rested hours ago is not evidence about the one that has just
    /// come back.
    private func startHeartbeat(relay: CellularRelay, config: RelayConfiguration,
                                presence: RouterPresence, startedAt: Date,
                                gate: MobileDataGate) {
        let reporter = self.reporter
        heartbeat?.cancel()
        heartbeat = Task { [weak self] in
            // Slower while the leg is idle (#911). A clock that keeps running
            // while the phone sleeps, as the hold has.
            var pace = LegPace()
            let clock = ContinuousClock()
            let origin = clock.now
            while !Task.isCancelled {
                let stats = await relay.currentStats()
                pace.beat(at: (clock.now - origin) / .seconds(1), totalBytes: stats.upBytes + stats.downBytes)
                guard !Task.isCancelled else { return }
                self?.ispResolver.setIdle(pace.isIdle)
                // Before the report is written: it names the beat that follows.
                await reporter.setEvery(pace.every)
                await reporter.record(stats)
                await reporter.flush()
                // The rule is told what home has answered. Whether that means
                // anything is the rule's decision, not this loop's.
                await gate.homeReplies(stats.downDatagrams)
                // Supervision rides the heartbeat rather than owning a timer.
                // Two timers would be two things to cancel on the way out, and
                // this one has to stop the instant the heartbeat does - a
                // supervisor still running against a relay that has been torn
                // down would cancel a tunnel that is already going.
                let wouldReconnect = await presence.wouldReconnect(config)
                await self?.superviseSelf(since: startedAt, onDemandArmed: wouldReconnect)
                await relay.pause(for: pace.every, orUntilBytes: pace.busyAtBytes)
            }
        }
    }

    /// The three things beside the relay that speak to the router: the carrier
    /// name, the announcement lease, and the watch that ends the relay when
    /// the router has gone. Started at the beginning and again on every offer
    /// (#911), for the same reason the heartbeat is.
    private func startLeg(relay: CellularRelay, config: RelayConfiguration,
                          presence: RouterPresence) async {
        // Listener readiness is asynchronous. Include its current
        // state with each lease, even while waiting or failed.
        if let announce = config.announceConfig {
            let resolver = self.ispResolver
            resolver.start()
            let reporter = self.reporter
            // The report closure cannot hop to the actor itself. Each note
            // waits for the one before it, so the last outcome is the one
            // that stays.
            let announceNotes = OSAllocatedUnfairLock<Task<Void, Never>?>(initialState: nil)
            await self.announcer.start(announce,
                                       address: { LocalAddress.wifiIPv4() },
                                       ispName: { resolver.name() },
                                       stats: { await relay.currentStats() },
                                       report: { outcome in
                switch outcome {
                case let .announced(lease):
                    Self.log.log("announced as a leg, lease \(lease, privacy: .public)s")
                case let .refused(why):
                    // The router's own words. It names the field.
                    Self.log.error("router refused the announcement: \(why, privacy: .public)")
                case let .unreachable(why):
                    // Expected off the router's network, and not
                    // worth an error there.
                    Self.log.debug("console unreachable: \(why, privacy: .public)")
                }
                let recorded = RelayAnnounce(outcome)
                announceNotes.withLock { last in
                    let before = last
                    last = Task {
                        await before?.value
                        await reporter.noteAnnounce(recorded)
                    }
                }
            })
        } else if let issue = config.announcementIssue {
            Self.log.notice("\(issue.headline, privacy: .public)")
        }
        if RouterPresence.applies(to: config) {
            self.presenceWatch = self.watchForRouter(config, presence)
        }
    }

    /// Start listening to the system's own word about mobile data (#911).
    ///
    /// The monitor asks about the CELLULAR interface and nothing else, so
    /// "satisfied" means this phone has mobile data - not that it has a network.
    /// It is never cancelled for resting: the message that mobile data is back
    /// is the only thing that ends a rest.
    private func startWatchingMobileData(gate: MobileDataGate) {
        let monitor = NWPathMonitor(requiredInterfaceType: .cellular)
        // ONE AT A TIME, IN THE ORDER THE SYSTEM SAID THEM. Each message
        // starts a task of its own, and nothing promises two tasks reach the
        // gate in the order they were made. Applied out of order, "lost" after
        // "available" leaves the phone holding a leg it withdraws a minute
        // later with mobile data in reach and no further message to correct
        // it - the path has not changed again, so the system has nothing more
        // to say. So each message waits for the one before it.
        let tail = OSAllocatedUnfairLock<Task<Void, Never>?>(initialState: nil)
        let resolver = self.ispResolver
        monitor.pathUpdateHandler = { path in
            let available = path.status == .satisfied
            if available { resolver.networkChanged() }
            let previous = tail.withLock { $0 }
            let message = Task {
                _ = await previous?.value
                await gate.mobileData(available)
            }
            tail.withLock { $0 = message }
        }
        monitor.start(queue: DispatchQueue(label: "app.zippie.companion.mobile-data"))
        pathMonitor = monitor
    }

    // MARK: - watching its own datapath

    /// The relay checking whether it is being SERVICED, once per heartbeat.
    ///
    /// WHY THE EXTENSION IS THE ONE THAT MATTERS. The app can restart this
    /// tunnel and its lever is the stronger one, but the app is only awake
    /// while somebody is holding the phone - and the phone this exists for is
    /// in a car with nobody near it. This process is awake whenever it is being
    /// scheduled, which is precisely the state the 2026-08-22 leg was in: the
    /// extension up, the socket bound, the announcement lease renewing, and
    /// nothing servicing a single packet. The router saw a leg that was
    /// announced, in the bond, and deaf; this phone saw "Ready".
    ///
    /// `run: .running` is not an assumption. This code executes inside the
    /// provider's own heartbeat, which exists only between `startTunnel` and
    /// `stopTunnel`, so being here IS the tunnel running. For the same reason
    /// the report is built from the live snapshot stamped `now` rather than
    /// read back from the app group: a process able to evaluate this is a
    /// process whose heartbeat is being scheduled, so `.heartbeatStopped` is
    /// unreachable from in here by construction. That case belongs to the app,
    /// which reads the mailbox from outside. What only this process can see is
    /// its own datapath going quiet while it is demonstrably alive.
    ///
    /// The decision - every threshold, the cooldown, and the hard gate on
    /// on-demand - is `RelaySupervision` in the Kit, where `swift test` can
    /// reach it. Nothing here judges anything; it supplies the two facts only a
    /// live extension has and carries out the answer.
    private func superviseSelf(since startedAt: Date, onDemandArmed: Bool) async {
        // A rest already under way (#911). `restForNoMobileData` says so
        // before it stops anything, so a pass that was in flight when the hold
        // ran out has nothing to judge: the relay is being stopped on purpose,
        // and the report it would read is not yet the resting one.
        guard !resting.withLock({ $0 }) else { return }
        let now = Date()
        let report = await reporter.status(at: now)
        let defaults = RelayConfiguration.sharedDefaults
        let verdict = RelaySupervision.evaluate(run: .running,
                                                report: report,
                                                runningSince: startedAt,
                                                now: now)
        let remedy = verdict.remedy(
            for: .tunnelExtension,
            onDemandArmed: onDemandArmed,
            lastRemedyAt: defaults.flatMap { RelaySupervisionStore.lastRemedy(from: $0) },
            now: now)

        guard case let .cancelTunnel(why) = remedy else {
            // DECLINING IS LOGGED, because four separate mechanisms in this
            // tree have been found declining in silence and each cost hours.
            // Logged on a CHANGE of verdict rather than every pass: this runs
            // every two seconds in use, and a reason repeated thirty times a minute is
            // a reason nobody reads. `RelaySupervision.name` is the de-dup key
            // precisely because it carries no durations - keying on the
            // sentence would log afresh every time a counter ticked.
            note(verdict, remedy.why)
            return
        }
        Self.log.error("supervision: \(why, privacy: .public)")

        // RECORDED BEFORE THE CANCEL, because the cancel ends this process and
        // a marker written after it is a marker never written. Getting this
        // backwards costs the cooldown entirely - the replacement would start
        // with a clean slate and cancel again the moment the fault recurred,
        // which on a wedge that reproduces is a loop. The cost of the ordering
        // chosen here is one skipped supervision window if the cancel somehow
        // does not happen.
        if let defaults { RelaySupervisionStore.recordRemedy(at: now, to: defaults) }
        endTunnel(.wedged(why), because: .relayFailed)
    }

    /// End this tunnel from inside. The on-demand rules belong to the app's
    /// saved profile, which this process cannot reach, so they stay armed and
    /// start the relay again where one of them matches.
    private func endTunnel(_ why: TunnelSupervisionError, because reason: RelayStopReason) {
        endingItselfBecause.withLock { $0 = reason }
        cancelTunnelWithError(why)
    }

    /// Ask for the router once a minute, and end the relay when it has been
    /// gone for the whole of `RouterPresence`'s limit (#691).
    ///
    /// NOT PART OF THE HEARTBEAT. A check away from the router waits for its
    /// timeout, and a heartbeat that waited with it would read as stopped.
    private func watchForRouter(_ config: RelayConfiguration,
                                _ presence: RouterPresence) -> Task<Void, Never> {
        Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: UInt64(RouterPresence.checkInterval * 1_000_000_000))
                guard !Task.isCancelled else { return }
                let answered = await RouterPresence.consoleAnswers(config.consoleHost)
                // A stop during the check fails the check. It is not a miss.
                guard !Task.isCancelled else { return }
                if await presence.record(answered: answered) {
                    Self.log.log("the router has not answered for 10 checks, ending the relay")
                    self?.endTunnel(.awayFromRouter, because: .wifiChanged)
                    return
                }
            }
        }
    }

    private func note(_ verdict: RelaySupervision, _ why: String) {
        guard verdict.name != lastSupervisionName else { return }
        lastSupervisionName = verdict.name
        // A fault we are not acting on is the line worth finding in a log, so
        // it is an error even though nothing broke here - the whole point is
        // that something IS broken and this process cannot fix it.
        if verdict.isFault {
            Self.log.error("supervision holding: \(why, privacy: .public)")
        } else {
            Self.log.log("supervision: \(why, privacy: .public)")
        }
    }

    // MARK: - lifecycle, continued

    override func stopTunnel(with reason: NEProviderStopReason,
                             completionHandler: @escaping () -> Void) {
        Self.log.log("stopping, reason=\(reason.rawValue, privacy: .public)")
        let ownEnding = endingItselfBecause.withLock { $0 }
        var supervisedRestart = false
        if reason == .userInitiated, let shared = RelayConfiguration.sharedDefaults {
            supervisedRestart = clientTunnel == nil && ownEnding == nil
                && RelaySupervisionStore.consumeAppRestart(from: shared)
            if !supervisedRestart {
                RelaySupervisionStore.clear(from: shared)
                if clientTunnel == nil, ownEnding == nil { RelayOwnerStop.record(to: shared) }
            }
        }
        // The system's word about mobile data stops here. The gate is told
        // below, where the stop can wait for it.
        pathMonitor?.cancel()
        pathMonitor = nil
        // Client mode owns sockets and a datapath goroutine; leaving them
        // running after a stop would hold the radio and the loopback port,
        // and the NEXT start would fail to bind for reasons that point
        // nowhere near here.
        clientTunnel?.stop()
        clientTunnel = nil
        if let defaults = RelayConfiguration.sharedDefaults {
            ClientProtectionStore.clear(from: defaults)
            PrivateAccessStatus.clear(from: defaults)
        }
        // An explicit goodbye, so a phone that stops relaying on purpose does
        // not sit in the router's leg list for the rest of its lease. Only a
        // contributor ever announced itself as a leg, so only a contributor has
        // anything to withdraw. Sent below, where the stop waits for it.
        var goodbye: LegAnnouncer.Config?
        if case let .contribute(config, _) = resolveInstalledTunnel() {
            goodbye = config.announceConfig
        }
        let why = ownEnding ?? (supervisedRestart ? .relayFailed : RelayStopReason(reason))
        let gate = self.gate
        self.gate = nil
        let relay = self.relay
        self.relay = nil
        let reporter = self.reporter
        let announcer = self.announcer
        Task {
            // A rest or an offer already under way finishes first (#911), so
            // this teardown cannot race one and leave half of it running. The
            // gate accepts nothing after this returns.
            await gate?.shutdown()
            // Stopped whatever the mode: a resolver left running would keep
            // querying over the radio for a relay that is gone.
            self.presenceWatch?.cancel()
            self.presenceWatch = nil
            self.ispResolver.stop()
            self.heartbeat?.cancel()
            self.heartbeat = nil
            await relay?.stop()
            // BEFORE THE COMPLETION HANDLER, which lets the system end this
            // process. Bounded, because the router may be gone (#691). A phone
            // that is resting has already withdrawn its leg, and a second
            // goodbye would be a second withdraw.
            let alreadyWithdrawn = self.resting.withLock { $0 }
            if let goodbye, !alreadyWithdrawn { await announcer.stop(goodbye, report: .stopped(why)) }
            // Clear rather than write a zeroed report: absent means "nothing is
            // running", a zeroed report would read as "running and carrying
            // nothing", and those need different fixes.
            await reporter.clear()
            completionHandler()
        }
    }

    /// Answers `NETunnelProviderSession.sendProviderMessage`. The app group
    /// mailbox is the primary channel because it survives the extension dying;
    /// this is the low-latency one for when the UI is actually on screen.
    override func handleAppMessage(_ messageData: Data, completionHandler: ((Data?) -> Void)?) {
        let reporter = self.reporter
        let relay = self.relay
        Task {
            if let relay {
                let stats = await relay.currentStats()
                await reporter.record(stats)
            }
            // Built by the reporter, which is the one thing that knows whether
            // the phone is resting: an answer that dropped that would show a
            // resting phone as a relay whose counters are a corpse.
            let status = await reporter.status()
            completionHandler?(try? JSONEncoder().encode(status))
        }
    }

    // MARK: - configuration

    /// What this tunnel was started with, decided by `TunnelPlan.installed`.
    ///
    /// EVERY RULE IT APPLIES IS IN THE KIT, with tests: a client key wins
    /// outright, a client key that will not parse refuses rather than falling
    /// back, the profile beats the app group, and the app group serves the
    /// contributor only. This function's whole job is to hand it the two things
    /// only a live extension can see.
    ///
    /// Read on every call rather than cached. `stopTunnel` needs the same
    /// answer to send the router a goodbye, and a cached copy would be one more
    /// thing to invalidate for no gain - the dictionary is already in memory.
    private func resolveInstalledTunnel() -> InstalledTunnel {
        let proto = protocolConfiguration as? NETunnelProviderProtocol
        return TunnelPlan.installed(
            providerConfiguration: proto?.providerConfiguration,
            // The App Group entitlement failing is SILENT -
            // `UserDefaults(suiteName:)` returns a working object and the
            // sandbox discards every write - so this is a fallback that can
            // itself be empty, which the Kit treats as "no fallback".
            appGroupRelay: RelayConfiguration.sharedDefaults
                .flatMap { RelayConfiguration.stored(in: $0) })
    }

    // MARK: - the tunnel that carries nothing

    /// Network settings chosen so iOS keeps this process alive while routing
    /// ZERO of the device's traffic into it.
    ///
    /// THE MECHANISM
    /// `setTunnelNetworkSettings` is what promotes the extension from "starting"
    /// to a live tunnel; without it the provider is not a tunnel and the system
    /// will not keep it running. But what gets captured is decided entirely by
    /// the ROUTES, not by the fact that a utun interface exists. So:
    ///
    ///   - `includedRoutes = []`. This is the whole trick. Nothing is routed
    ///     into the tunnel, so the phone's own packets never come near it. The
    ///     default route stays on wifi (or on cellular, if wifi drops), the
    ///     bond keeps working, and CarPlay is untouched.
    ///   - `excludedRoutes = [default]`. Redundant with the above by design.
    ///     If a future edit adds an included route without thinking, the
    ///     explicit exclusion is the second line of defence, and it documents
    ///     the intent in a place a reviewer cannot miss.
    ///   - Address `192.0.2.2/32` from TEST-NET-1 (RFC 5737), which is reserved
    ///     for documentation and is guaranteed never to be a real destination.
    ///     An RFC 1918 address here could collide with the very LAN the phone
    ///     is joined to - and colliding with the zippie router's own subnet is
    ///     not a hypothetical, it is the single most likely address to pick.
    ///     The /32 mask keeps even the implicit on-link route to one address.
    ///   - `dnsSettings` deliberately NOT set. Setting it would make this
    ///     extension the resolver for the entire device. It resolves nothing,
    ///     so every name lookup on the phone would fail. This is the most
    ///     dangerous single line that could be added to this function.
    ///   - `ipv6Settings` deliberately nil, for the same reason: no settings
    ///     means no IPv6 route is installed and the device's IPv6 is untouched.
    ///
    /// AND WE NEVER READ FROM packetFlow
    /// With no included routes nothing would arrive anyway, but not calling
    /// `packetFlow.readPacketObjects` is also the belt-and-braces version of the
    /// same statement: this extension has no interest in the device's packets
    /// and never looks at one.
    ///
    /// THE RISK, STATED PLAINLY
    /// The user gets a permanent VPN badge in the status bar and an entry under
    /// Settings > General > VPN & Device Management for a VPN that carries none
    /// of their traffic. That is honest but confusing, and it is unavoidable
    /// with this mechanism. The second risk is App Review: guideline 5.4 scopes
    /// VPN entitlements to apps that provide VPN services, and a tunnel that
    /// exists purely to hold a background socket is exactly the shape a reviewer
    /// pushes back on. Internal TestFlight does not go through review, so this
    /// is a problem for public distribution only - but it is a real one, and it
    /// has no workaround, because there is no other self-serve way to stay
    /// alive in the background on iOS.
    ///
    /// The third risk is the local-network permission under on-demand start:
    /// if the extension starts in the background via on-demand while local-network
    /// permission is unknown (the user has not yet opened the app to trigger and
    /// grant the prompt), iOS suppresses permission prompts in app extensions.
    /// The UDP listener cannot receive frames from the router on the local Wi-Fi
    /// until the user opens the app in the foreground and approves the grant.
    /// The provider receives no local-network grant state in its configuration,
    /// so it cannot distinguish this case from another listener failure at
    /// start. `relay.start` reports a failed bind through the normal start error;
    /// a listener that enters `.waiting` reports its state through relay stats.
    /// Only a device test with the permission still unknown can verify this
    /// platform behavior; a package test cannot simulate the privacy prompt.
    static func inertNetworkSettings() -> NEPacketTunnelNetworkSettings {
        let settings = NEPacketTunnelNetworkSettings(tunnelRemoteAddress: "192.0.2.1")
        let ipv4 = NEIPv4Settings(addresses: ["192.0.2.2"], subnetMasks: ["255.255.255.255"])
        ipv4.includedRoutes = []
        ipv4.excludedRoutes = [NEIPv4Route.default()]
        settings.ipv4Settings = ipv4
        // Set only so the interface is well formed. Nothing is routed here, so
        // no packet is ever measured against it.
        settings.mtu = 1500
        return settings
    }
}

/// Why a start was refused, in words that survive into the system log. The app
/// never receives this object - `startTunnel` errors are consumed by
/// NetworkExtension - so the message is the only artefact, and it has to be
/// enough to diagnose from `log stream` alone.
enum TunnelStartError: LocalizedError {
    /// The Kit's verdict, carried rather than restated. Two refusals with one
    /// message would hide the difference that matters: "nothing is configured"
    /// is a setup mistake, and "a pairing is installed and will not parse" is a
    /// phone that must NOT quietly go back to contributing.
    case refused(InstalledTunnel.RefusalReason)

    var errorDescription: String? {
        switch self {
        case let .refused(why):
            return InstalledTunnel.refuse(why: why).summary
        }
    }
}

/// Why supervision destroyed a tunnel that was still nominally up.
///
/// Separate from `TunnelStartError` because it answers a different question -
/// that one is why a tunnel never began, this is why a running one was ended -
/// and folding them together would produce one error type whose message could
/// mean either. `cancelTunnelWithError` hands this to the system, which logs
/// it; nothing in the app receives it, so the sentence is the only artefact and
/// has to be enough to diagnose from `log stream` alone.
enum TunnelSupervisionError: LocalizedError {
    /// The relay was alive and its datapath was not being serviced.
    case wedged(String)
    /// The router was gone, and no on-demand rule would have stopped the relay.
    case awayFromRouter

    var errorDescription: String? {
        switch self {
        case let .wedged(why): return why
        case .awayFromRouter:
            return "The router has not answered for \(RouterPresence.missesBeforeEnding) minutes, so "
                 + "the relay ended itself. It starts again on the router's network."
        }
    }
}

/// Owns the counters on their way back to the app.
///
/// An actor rather than a lock because the writes arrive from
/// `CellularRelay`'s network callbacks (arbitrary queues, potentially per
/// datagram) while the reads come from a timer. The relay reports on EVERY
/// forwarded datagram; writing UserDefaults that often would be absurd, so the
/// reporter keeps the latest snapshot in memory and the heartbeat flushes it on
/// a fixed interval. That collapses an unbounded write rate into a known one
/// and doubles as the liveness signal the app uses to tell "idle" from "dead".
actor RelayStatusReporter {
    private let defaults: UserDefaults?
    private var latest = CellularRelay.Stats()
    /// Whether the phone has withdrawn its leg and is resting (#911). Set only
    /// by the rest and offer paths, never by a counter update, so a heartbeat
    /// pass or an app message cannot quietly un-rest a resting phone.
    private var resting = false
    private var announce: RelayAnnounce?
    /// The beat the heartbeat runs at, named in every report (#911).
    private var every = RelayStatus.heartbeatInterval
    /// True from the start of a relay to its stop. A note runs in a task of its
    /// own and can arrive after the stop, when a new report would say that a
    /// stopped relay is running (zippie#713).
    private var running = false
    private var flushPolicy = RelayStatusFlushPolicy()
    init(defaults: UserDefaults?) {
        self.defaults = defaults
    }

    func begin() { running = true }

    func record(_ stats: CellularRelay.Stats) { latest = stats }

    func setEvery(_ value: TimeInterval) { every = value }

    /// The router's last answer goes with the leg: a resting phone withdrew it.
    func setResting(_ value: Bool) {
        resting = value
        if value { announce = nil }
    }

    /// The report as it stands, outcome included, for this process's own
    /// supervision and for the app's message.
    func status(at now: Date = Date()) -> RelayStatus {
        RelayStatus(stats: latest, updatedAt: now, announce: announce, resting: resting, every: every)
    }

    /// Store the announcer's outcome and write it now. A later stats flush
    /// must keep this value, or the next heartbeat would wipe it.
    func noteAnnounce(_ announce: RelayAnnounce, at now: Date = Date()) {
        guard running else { return }
        // A note from before the rest must not bring the withdrawn leg back,
        // nor write a report that says this phone is not resting (#911).
        guard !resting else { return }
        self.announce = announce
        guard let defaults else { return }
        RelayStatusStore.write(latest, announce: announce, to: defaults, at: now, every: every)
        flushPolicy.recordFlush(latest, at: now, every: every)
    }

    func flush(at now: Date = Date()) {
        guard let defaults else { return }
        RelayStatusStore.writeIfNeeded(latest, announce: announce, to: defaults, policy: &flushPolicy,
                                       at: now, resting: resting, every: every)
    }

    func clear() {
        running = false
        announce = nil
        flushPolicy.reset()
        guard let defaults else { return }
        RelayStatusStore.clear(from: defaults)
    }
}
