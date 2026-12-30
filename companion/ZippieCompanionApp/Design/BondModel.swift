import Combine
import Foundation
import Network
import SwiftUI
import ZippieCompanionKit

/// What the bond screen renders, derived from what the extension actually
/// reported.
///
/// THE RULE THIS TYPE EXISTS TO ENFORCE: never state something that has not
/// been measured. Every failure this system has had reads as "connected but
/// carrying nothing" - a leg UP on keepalives while delivering zero. So the
/// headline is derived from DELIVERED traffic, not from whether a socket
/// exists, and a stale report says so rather than showing its last good value
/// as if it were current.
@MainActor
final class BondModel: ObservableObject, ForegroundRelaySlot {

    // Staleness is NOT redefined here. RelayStatus already owns that rule and
    // the reasoning behind its threshold (a phone under memory pressure can
    // stall a background task for seconds without being dead). A second
    // definition in the view layer would drift from it silently.

    @Published private(set) var legs: [Leg] = []
    @Published private(set) var budget: BudgetSummary?
    @Published private(set) var report: RelayStatus?
    // The in-app diagnostic has no extension heartbeat. Sample it on the
    // same foreground tick as the mailbox, even while Diagnostics is open.
    @Published var foregroundChanging = false
    var foregroundRelay: CellularRelay? {
        didSet { foregroundStats = CellularRelay.Stats() }
    }
    @Published private(set) var foregroundStats = CellularRelay.Stats()
    @Published private(set) var now: Date = .init()
    /// The router's own view, when it can be reached. Nil means the phone is
    /// somewhere the console is not - which is a fact about location, not a
    /// fault, and is never rendered as an error.
    @Published private(set) var bond: BondStatus?
    /// Which job this phone is doing, and why (ADR 0022). Starts undetermined
    /// rather than guessing: a mode shown before the first probe is a claim
    /// made without evidence.
    @Published private(set) var decision = ModeDecision(proximity: .unreachable,
                                                        undetermined: true)
    /// Recent throughput for the whole bond. Drives the chart on this screen;
    /// per-leg RTT and loss stay one tap down, because "how much are we getting
    /// and from where" is the glance question and the rest is diagnosis.
    @Published private(set) var series: [BondSeries.Point] = []
    /// Leg order, held stable so a leg does not change colour when another
    /// joins or leaves mid-drive.
    @Published private(set) var seriesOrder: [String] = []
    /// Verified peers discovered on the local network. Updated from
    /// PeerDiscoveryService events; only verified peers are published.
    @Published private(set) var nearbyPeers: [VerifiedPeer] = []
    @Published private(set) var nearbyOutcome: String?
    @Published private(set) var addingPeer = false

    // Status opens first. Both tabs must see the profile installed at
    // startup, even if the user never visits Relay.
    let tunnel = TunnelController()

    private let defaults: UserDefaults
    private var ticker: AnyCancellable?
    /// The console is polled far more slowly than the local report. It is a
    /// network round trip to a small router that is also forwarding every
    /// packet in the car; a one-second poll would be a self-inflicted load for
    /// data that changes on the order of seconds.
    private var lastBondFetch: Date = .distantPast
    private var isBondFetchInFlight = false
    private let seriesFetcher = BondSeriesFetcher()
    private static let bondInterval: TimeInterval = 5
    /// Matches the agent's own ring buffer, so the app holds what the
    /// router holds and no more.
    private static let seriesCap = 720

    /// The Bonjour name this companion browses under.
    private static let discoveryServiceName = "zippie-companion"

    private var peerDiscovery: PeerDiscoveryService?
    private var peerDiscoveryTask: Task<Void, Never>?
    private var pollingGate = ForegroundPollingGate()
    private var localAddressCache = LocalAddressCache(refreshInterval: BondModel.bondInterval)
    private var pathMonitor: NWPathMonitor?
    private let pathMonitorQueue = DispatchQueue(label: "app.zippie.bond-path-monitor", qos: .utility)

    init(defaults: UserDefaults? = RelayConfiguration.sharedDefaults) {
        self.defaults = defaults ?? .standard
    }

    deinit {
        ticker?.cancel()
        peerDiscoveryTask?.cancel()
        peerDiscovery?.stop()
        pathMonitor?.cancel()
    }

    /// Pauses the 1 Hz timer, Bonjour peer discovery, and path monitor when the
    /// scene leaves `.active`, and resumes all three with an immediate refresh
    /// on returning to `.active`.
    func setSceneActive(_ active: Bool) {
        switch pollingGate.transition(isActive: active) {
        case .unchanged:
            return
        case .resume:
            localAddressCache.invalidate()
            ConsoleWriteToken.shared.invalidateCache()
            // Reads the saved profile, and repairs one that cannot start the
            // relay any more (#691).
            Task { await tunnel.rearmIfNeeded() }
            startPolling()
            startPeerDiscovery()
            startPathMonitor()
            Task { await refresh() }
        case .pause:
            stopPolling()
            stopPeerDiscovery()
            stopPathMonitor()
        }
    }

    private func startPolling() {
        guard ticker == nil else { return }
        // One second: fast enough that a share bar animating reads as live,
        // slow enough that a mounted phone is not redrawing constantly.
        ticker = Timer.publish(every: 1, on: .main, in: .common)
            .autoconnect()
            .sink { [weak self] _ in Task { await self?.refresh() } }
    }

    private func stopPolling() {
        ticker?.cancel()
        ticker = nil
    }

    private func startPeerDiscovery() {
        guard peerDiscovery == nil else { return }
        // Browse only: the phone holds no discovery proof of its own, so it
        // has no TXT record a peer could verify and advertises nothing.
        // Created fresh on each resume because PeerDiscoveryService and
        // NWBrowser are one-shot after stop().
        let config = PeerDiscoveryService.Config(
            serviceName: Self.discoveryServiceName,
            listenPort: UInt16(clamping: Settings.listenPort)
        )
        let service = PeerDiscoveryService(
            config: config,
            verifier: GoPeerVerifier(),
            browser: NWBrowserAdapter()
        )
        peerDiscovery = service
        service.start()
        peerDiscoveryTask = Task { [weak self] in
            for await _ in await service.events {
                let peers = await service.peers
                guard !Task.isCancelled else { return }
                // A device may advertise under several service names.
                var seen = Set<UInt32>()
                self?.nearbyPeers = peers.filter { seen.insert($0.clientID).inserted }
            }
        }
    }

    private func stopPeerDiscovery() {
        peerDiscoveryTask?.cancel()
        peerDiscoveryTask = nil
        peerDiscovery?.stop()
        peerDiscovery = nil
        nearbyPeers = []
    }

    private func startPathMonitor() {
        guard pathMonitor == nil else { return }
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.localAddressCache.invalidate()
            }
        }
        pathMonitor = monitor
        monitor.start(queue: pathMonitorQueue)
    }

    private func stopPathMonitor() {
        pathMonitor?.cancel()
        pathMonitor = nil
    }

    func chooseNearby(_ peer: VerifiedPeer) async {
        guard !addingPeer, nearbyPeers.contains(peer) else { return }
        guard let console = DefaultRosterClient.console else {
            nearbyOutcome = "Set a router address before adding a peer."
            return
        }
        guard let token = ConsoleWriteToken.shared.read() else {
            nearbyOutcome = LegEditError.tokenMissing.message
            return
        }
        addingPeer = true
        defer { addingPeer = false }
        nearbyOutcome = "Adding peer \(peer.clientID)…"
        switch await NearbyLeg.choose(peer, console: console, token: token) {
        case .success(let receipt):
            nearbyOutcome = "Added \(receipt.leg)."
        case .failure(let error):
            nearbyOutcome = error.message
        }
    }

    func refresh(forceBond: Bool = false) async {
        if let relay = foregroundRelay {
            let stats = await relay.currentStats()
            if foregroundRelay === relay { foregroundStats = stats }
        }
        now = Date()
        report = RelayStatusStore.read(from: defaults)
        if forceBond {
            lastBondFetch = .distantPast
        }
        await refreshBondIfDue()
        rebuild()
    }

    /// Ask the router what the bond looks like, and work out where we are.
    ///
    /// TWO ADDRESSES FOR ONE CONSOLE. iOS runs exactly ONE packet-tunnel
    /// provider at a time, so while this app's tunnel is up Tailscale's is not
    /// and the tailnet name will not resolve - on the router's own wifi the LAN
    /// address is the only one that answers. Away from it, only the tailnet
    /// name does.
    ///
    /// This method also decides the MODE, because which address answered is
    /// exactly the fact that separates "on the router's network" from "the
    /// router is alive somewhere". See the comment on the race below - the
    /// distinction is easy to lose and expensive to get wrong.
    private func refreshBondIfDue() async {
        guard !isBondFetchInFlight else { return }
        guard now.timeIntervalSince(lastBondFetch) >= Self.bondInterval else { return }
        isBondFetchInFlight = true
        defer { isBondFetchInFlight = false }
        lastBondFetch = now

        let candidates = Settings.consoleCandidates
        guard !candidates.isEmpty else {
            bond = nil
            decision = ModeDecision(proximity: .unreachable)
            return
        }

        // BOTH AT ONCE, BUT THE LOCAL ANSWER IS THE DECISIVE ONE.
        //
        // Started concurrently so the LAN attempt's timeout does not delay the
        // tailnet one on every network that is not the router's - which is most
        // of them.
        //
        // NOT first-past-the-post, though. Proximity is decided ONLY by whether
        // the LOCAL address answered, and taking whichever reply landed first
        // would let a fast tailnet response on the router's own wifi report
        // `.remote` and drop the phone into client mode while it is sitting on
        // the network it should be contributing to. So the local result is
        // awaited on its own terms; the remote one only supplies data if the
        // local probe found nothing.
        //
        // The local timeout is short because a router on this LAN answers in
        // milliseconds. If it has not replied by then it is not here, and
        // waiting longer only delays an answer that is already known.
        async let localHit: StatusProbeResult? = Self.first(
            of: candidates.filter(\.isLocal), timeout: 1.5)
        async let remoteHit: StatusProbeResult? = Self.first(
            of: candidates.filter { !$0.isLocal }, timeout: 3)

        if let local = await localHit {
            publish(local.status)
            decision = ModeDecision(proximity: .local)
            // On its own task: a start can take seconds, and this poll drives
            // the screen.
            Task { await tunnel.startIfDown(atRouter: true) }
            await refreshSeries(preferredStatusURL: local.url, candidates: candidates)
            return
        }
        if let remote = await remoteHit {
            publish(remote.status)
            decision = ModeDecision(proximity: .remote)
            await refreshSeries(preferredStatusURL: remote.url, candidates: candidates)
            return
        }
        // WHY IT FAILED, not just that it did (#154). Off the router's LAN the
        // only path is the tailnet, and a phone without Tailscale times out
        // exactly like a router that is down. This phone's own tailnet address
        // separates the two, so the screen and the logs can say which.
        let reason = UnreachableReason.decide(
            hasRemoteCandidate: candidates.contains { !$0.isLocal },
            tailnetAddress: TailnetPresence.address())
        let previous = decision
        decision = ModeDecision(proximity: .unreachable, unreachableReason: reason)
        // Logged on change only: this runs every few seconds while off the
        // tailnet, and one line per transition is what a reader needs.
        if previous.unreachableReason != reason {
            Observability.consoleUnreachable(reason)
        }
        // Every address failed. The bond is not observable from here, and
        // saying so is better than leaving the last good snapshot on screen
        // pretending to be current.
        bond = nil
        WidgetBondStore.clear(from: defaults)
    }

    /// Record a bond the router actually answered with, for the widget process.
    ///
    /// THE WIDGET CANNOT FETCH IT. A WidgetKit extension has no business opening
    /// a console connection, and more to the point it usually runs when the app
    /// does not - so this poll is the only thing that can keep that record
    /// moving, and skipping the write here would leave the medium size showing
    /// the this-phone row forever.
    ///
    /// THE COST, STATED. This record only advances while the app is in the
    /// foreground, so on a home screen with the app closed the widget finds it
    /// stale within `WidgetBondSnapshot.stalenessThreshold` and falls back to
    /// the single this-phone row - see that type's doc comment. Widening it
    /// would mean polling a router from a background task for the sake of a
    /// glance, which is a different trade and belongs in its own decision.
    private func publish(_ status: BondStatus) {
        bond = status
        WidgetBondStore.write(status, to: defaults, at: now)
    }

    private var isStale: Bool {
        guard let r = report else { return true }
        return r.isStale(asOf: now)
    }

    // MARK: - the sentence

    /// The headline is a claim, so it is only ever as strong as the evidence.
    /// When the router can be reached it is the better witness - it sees every
    /// leg, this phone sees only itself. So the bond's sentence wins, and the
    /// local relay report is what fills in the "is it me" detail underneath.
    var headline: String {
        if Settings.consoleCandidates.isEmpty { return "Console not configured" }
        if let b = bond { return BondLegs.headline(for: b, rows: legs) }
        return localVerdict.headline
    }

    var subhead: String {
        if Settings.consoleCandidates.isEmpty { return "Set the router console in Relay." }
        if let b = bond { return BondLegs.subhead(for: b, rows: legs) }
        // Named when known, so "the router" is never left to be read as the
        // wifi router this phone is joined to (#44 operator follow-up,
        // 2026-08-08). See Settings.routerDisplayName.
        return localVerdict.detail(router: Settings.routerDisplayName)
    }

    /// What THIS PHONE can prove on its own, decided in the Kit (#44).
    ///
    /// This screen had its own copy of the same reasoning and its own copy of
    /// the same fabricated sentence - "Connected to the router, waiting for
    /// traffic to carry.", said whenever the phone's cellular was usable and
    /// nothing at all had been heard from the router. Two screens deriving one
    /// claim from one report is one derivation too many, so both now read it
    /// from `RelayVerdict`, where the rule is tested.
    ///
    /// No report at all is `.off` rather than "not reporting": the store is
    /// CLEARED on a clean stop, so absent means nothing is running, while a
    /// present-but-old report means something died holding it.
    private var localVerdict: RelayVerdict {
        relayVerdict(run: report == nil ? .off : .running, report: report, now: now)
    }

    /// Both screens use the last console probe. An unconfigured console or
    /// a pending first probe supplies no evidence that the router failed.
    /// Only the active profile can establish that this relay has a token.
    /// A credential saved in the app takes effect on the next start.
    func relayVerdict(run: RelayRun, report: RelayStatus?, now: Date = Date()) -> RelayVerdict {
        let checkFailed = decision.unreachableReason != nil && !Settings.consoleCandidates.isEmpty
        let snapshot = bond.map { WidgetBondSnapshot(status: $0, updatedAt: lastBondFetch) }
        let noReply = snapshot?.routerSeesNothing(legName: legName, now: now) == true
        return RelayVerdict.evaluate(run: run, report: latestReport(including: report), now: now,
                                     hasToken: tunnel.activeRelay?.hasAnnouncementToken ?? true,
                                     routerSeesNothing: noReply,
                                     routerReachable: !checkFailed)
    }

    /// The provider reply can be newer than the mailbox while Relay is
    /// polling. Diagnostics keeps receiving the mailbox after leaving that tab.
    func latestReport(including live: RelayStatus?) -> RelayStatus? {
        if foregroundRelay != nil { return RelayStatus(stats: foregroundStats, updatedAt: now) }
        guard let stored = report else { return live }
        guard let live, live.updatedAt >= stored.updatedAt else { return stored }
        return live
    }

    /// This phone's leg name, without minting one if no relay has ever run.
    var legName: String? {
        if let active = tunnel.activeRelay?.legName.trimmingCharacters(in: .whitespacesAndNewlines),
           !active.isEmpty {
            return active
        }
        return LegName.stored(in: defaults)
    }

    var screenRelayRun: RelayRun {
        foregroundRelay == nil ? tunnel.relayRun : .running
    }

    /// Overlay the live relay onto measured Diagnostics. Carrying and the
    /// leg name come from the same verdict as the Relay screen (#710).
    /// Last announce and the session total come from the newest report, the
    /// one the verdict reads: `tunnel.report` alone is read once when the
    /// screen opens and is stale ten seconds later. A missing or stale report
    /// clears them (#713). The network measurements are left as measured.
    func diagnostics(from measured: Diagnostics) -> Diagnostics {
        let verdict = relayVerdict(run: screenRelayRun, report: tunnel.report)
        return measured.withRelay(verdict: verdict, legName: legName)
            .withRelayReport(latestReport(including: tunnel.report))
    }

    /// The mode or released-route warning, said plainly. A client tunnel can
    /// remain connected after releasing its routes, so the VPN badge alone
    /// cannot tell the reader whether this phone's traffic is protected.
    ///
    /// Named when the unreachable case fires, for the same reason as
    /// `subhead` above - this is the sentence that used to sit directly under
    /// a fabricated "Connected to the router" and still say "the router",
    /// which read as a claim about the wifi router the phone was actually
    /// joined to.
    var modeText: String {
        if ClientProtectionStore.isReleased(from: defaults) {
            return "Not protected - the home datapath is unreachable. This phone is using its own network."
        }
        return decision.summary(router: Settings.routerDisplayName)
    }

    /// Router name -> human label, for the chart legend. The series keys by
    /// internal name and every other surface shows the label.
    var legLabels: [String: String] {
        var out: [String: String] = [:]
        for p in bond?.paths ?? [] {
            if let n = p.name, let l = p.label, !l.isEmpty { out[n] = l }
        }
        return out
    }

    var legsHeading: String {
        guard bond != nil else { return "What this phone carried" }
        // "one out of two" was literally the question. Answer it in the
        // heading rather than making someone count rows and infer.
        let carrying = legs.filter(\.isCarrying).count
        return "Connections - \(carrying) of \(legs.count) carrying"
    }

    var emptyLegsMessage: String {
        report == nil
            ? "Nothing has reported yet."
            : "No traffic has crossed this phone yet."
    }

    /// Where the numbers came from. Said plainly because the two sources answer
    /// different questions, and a reader who cannot tell them apart will
    /// over-read the single-row case as "the bond has one leg".
    var sourceText: String {
        bond == nil
            ? "Showing this phone only - the router's console is not reachable from here."
            : "Reported by the router."
    }

    /// How old the numbers ON SCREEN are.
    ///
    /// MUST FOLLOW THE SOURCE, not the relay report. When the router is
    /// answering, these rows are seconds old - but the local report can be
    /// forty minutes stale from a relay that stopped long ago, and stamping
    /// "Updated 2661s ago" under fresh router data is a lie in the direction
    /// that makes working things look broken. Caught by looking at the screen;
    /// both numbers were individually correct.
    var freshnessText: String? {
        if bond != nil {
            let age = Int(now.timeIntervalSince(lastBondFetch))
            return age < 2 ? "Updated just now" : "Updated \(age)s ago"
        }
        guard let r = report else { return nil }
        let age = Int(now.timeIntervalSince(r.updatedAt))
        if age < 2 { return "Updated just now" }
        return "Updated \(age)s ago"
    }

    // MARK: - derivation

    private struct StatusProbeResult: Sendable {
        let status: BondStatus
        let url: URL
    }

    /// First successful fetch among a set of equivalent addresses, or nil.
    ///
    /// Concurrent because these are alternative routes to the SAME console -
    /// there is nothing to gain by asking them in turn, and the loser is
    /// cancelled as soon as one answers.
    private nonisolated static func first(
        of candidates: [Settings.ConsoleCandidate],
        timeout: TimeInterval
    ) async -> StatusProbeResult? {
        let urls = candidates.compactMap { URL(string: $0.url) }
        guard !urls.isEmpty else { return nil }
        return await withTaskGroup(of: StatusProbeResult?.self) { group in
            for url in urls {
                group.addTask {
                    if case let .success(status) = await BondStatusClient.fetch(
                        url: url, timeout: timeout) {
                        return StatusProbeResult(status: status, url: url)
                    }
                    return nil
                }
            }
            for await result in group where result != nil {
                group.cancelAll()
                return result
            }
            return nil
        }
    }

    /// Pull recent history for the chart, INCREMENTALLY.
    ///
    /// I originally wrote this as a full-window fetch and justified it in a
    /// comment: "the payload is a few hundred points, and an incremental cursor
    /// is one more piece of state to get wrong for a saving nobody would
    /// notice". Then I measured it. The window is 407 KB, this polls every five
    /// seconds, and that is 650 kbit/s sustained - forever, on a metered phone,
    /// over the very bond it is drawing. About 7 GB a day.
    ///
    /// The saving is the entire point. `since` takes an epoch-millisecond
    /// cursor and the agent filters strictly greater-than, so the newest
    /// timestamp we hold is the exact cursor to send.
    ///
    /// The buffer is capped and trimmed locally: an unbounded append would grow
    /// without limit on a screen someone leaves open.
    private func refreshSeries(
        preferredStatusURL: URL,
        candidates: [Settings.ConsoleCandidate]
    ) async {
        // Nil on the first fetch of a session, which is the one full
        // window we pay for.
        let cursor = series.compactMap(\.t).max()
        let candidateURLs = candidates.compactMap { URL(string: $0.url) }
        guard let answer = await seriesFetcher.fetch(
            preferredStatusURL: preferredStatusURL,
            candidateStatusURLs: candidateURLs,
            since: cursor,
            timeout: 6
        ) else { return }

        let fresh = answer.series.points ?? []
        // An empty incremental response means nothing new, NOT that the
        // history vanished - replacing on empty would blank the chart
        // every time the poll outran the agent's 1.4s cadence.
        let points = cursor == nil ? fresh
                                   : Array((series + fresh).suffix(Self.seriesCap))
        series = points
        // Union across the window, so a leg that dropped out mid-window
        // keeps its colour and its place rather than the stack
        // reshuffling under a glance.
        var seen: [String] = seriesOrder
        for p in points {
            for name in Array((p.paths ?? [:]).keys).sorted() where !seen.contains(name) {
                seen.append(name)
            }
        }
        seriesOrder = seen
    }

    private func rebuild() {
        // THE ROUTER IS THE BETTER WITNESS when it can be reached: it knows
        // every leg, including the ethernet WAN and the other phone, none of
        // which this device can observe on its own.
        if let b = bond {
            let localIPs = localAddressCache.current(at: now) { LocalAddress.localIPv4s() }
            legs = BondLegs.rows(from: b,
                                 localIPs: localIPs,
                                 listenPort: UInt16(Settings.listenPort))
            // The session total comes from THIS phone's relay, which the
            // router cannot report - so it is shown only while that relay is
            // still checking in. A stale report's byte count under a live leg
            // table reads as current spending and is not; it is whatever the
            // relay had counted before it stopped.
            budget = (report.flatMap { isStale ? nil : $0 }).map {
                BudgetSummary(usedBytes: UInt64(max(0, $0.stats.upBytes + $0.stats.downBytes)),
                              exhausted: $0.stats.budgetExhausted)
            }
            return
        }

        guard let r = report, !isStale else {
            legs = []
            budget = nil
            return
        }

        // No console. Only THIS phone is knowable from the extension's own
        // counters, so it shows one honest row rather than inventing siblings.
        // An invented leg would be exactly the fabrication this product forbids.
        let state = legState(localVerdict)
        let me = Leg(
            id: "this-phone",
            name: "This phone",
            state: state,
            upBytes: UInt64(max(0, r.stats.upBytes)),
            downBytes: UInt64(max(0, r.stats.downBytes)),
            latencyMS: nil,
            isYou: false,
            note: r.stats.budgetExhausted ?? r.stats.lastError,
            stateWord: state == .carrying ? "carrying" : "not carrying",
            isCarrying: state == .carrying
        )
        legs = [me]

        budget = BudgetSummary(
            usedBytes: UInt64(r.stats.upBytes + r.stats.downBytes),
            exhausted: r.stats.budgetExhausted
        )
    }

    /// The row's colour follows the same evidence as the sentence above it.
    /// `.carrying` is only ever the recent-inbound-and-forwarding case, so a
    /// leg that carried an hour ago and has been silent since draws as idle
    /// instead of green - which is the whole of #44 restated as a dot.
    ///
    /// `isCarryingLeg` / `isDownLeg` live on `RelayVerdict` in the Kit rather
    /// than being re-switched here, so this screen's single-phone fallback
    /// row and the widget's leg list (#244) read the same mapping instead of
    /// two switches that could quietly drift apart.
    private func legState(_ verdict: RelayVerdict) -> LegState {
        if verdict.isCarryingLeg { return .carrying }
        if verdict.isDownLeg { return .down }
        return .idle
    }
}

struct BudgetSummary {
    let usedBytes: UInt64
    let exhausted: String?

    var usedText: String {
        let mb = Double(usedBytes) / 1_048_576
        return mb < 10 ? String(format: "%.1f MB", mb) : String(format: "%.0f MB", mb)
    }
    var ofText: String { "of cellular relayed" }
    var warning: String? { exhausted }
}
