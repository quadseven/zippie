import Foundation
import Network

/// Relays zippie frames between the router (over wifi) and the home transport
/// (over CELLULAR), making this phone a bonded leg.
///
/// THE SHAPE, AND WHY IT IS THIS SHAPE
/// -----------------------------------
///
///     zippie router --wifi--> [phone] --cellular--> home transport
///                   <--wifi--         <--cellular--
///
/// The phone is a HOP, not an endpoint. It never parses a frame, never
/// decrypts anything, and has no idea what it is carrying - it forwards opaque
/// bytes. That matters for three reasons:
///
///   1. The home end needs no changes. To it, this leg is indistinguishable
///      from one of the travel router's own tunnels.
///   2. The frame format can change without touching the app, which is good
///      because shipping an iOS build is slow and TestFlight builds are rate
///      limited.
///   3. Nothing sensitive is readable here. The payload is already WireGuard
///      ciphertext; the phone is a dumb pipe, which is the correct amount of
///      trust to place in a relay.
///
/// This is what makes the phone contribute AND receive over one wifi
/// association - the constraint that killed USB tethering (ADR 0020).
public actor CellularRelay {
    public struct Config: Sendable {
        /// UDP port the phone listens on, reachable from the router over wifi.
        public let listenPort: UInt16
        /// The home transport's public endpoint - the same host:port the travel router's
        /// legs spray to.
        public let homeHost: String
        public let homePort: UInt16

        /// Hard ceiling on relayed cellular. Unlimited by default - see
        /// DataBudget for why inventing a cap would be wrong.
        public let budget: DataBudget

        public init(listenPort: UInt16 = 51999, homeHost: String, homePort: UInt16 = 51902,
                    budget: DataBudget = .unlimited) {
            self.listenPort = listenPort
            self.homeHost = homeHost
            self.homePort = homePort
            self.budget = budget
        }
    }

    /// Codable because in phase 2 these counters are produced in the Network
    /// Extension and consumed in the app - two processes, so the struct has to
    /// survive a serialisation round trip (see `RelayStatusStore`).
    public struct Stats: Sendable, Equatable, Codable {
        public var upDatagrams = 0
        public var upBytes = 0
        public var downDatagrams = 0
        public var downBytes = 0
        public var errors = 0
        /// Set once the cellular socket is actually ready. Distinct from
        /// "listening": the wifi side can be up while cellular is unusable, and
        /// conflating those hides the failure that matters.
        public var cellularReady = false

        // Readiness belongs to a connection. Its history belongs to the relay
        // session and must survive retries and unrelated error messages.
        public private(set) var hadCellular = false

        mutating func markCellularReady() {
            cellularReady = true
            hadCellular = true
        }

        /// Datagrams refused because the sender was not a plausible router:
        /// a non-local source, or a second source trying to displace a live
        /// one. A number that climbs on a network you trust is worth looking
        /// at; on an untrusted one it is the guard doing its job.
        public var rejectedSources = 0
        /// Set when the relay has stopped carrying because the data cap is
        /// spent. Distinct from lastError: this is not a failure, it is the
        /// budget working, and the UI should say so differently.
        public var budgetExhausted: String?
        /// Datagrams the relay declined to send because the cap was spent.
        /// Exists so the gate can be PROVEN wired: a budget that is computed
        /// and then ignored looks identical to one that is enforced, until the
        /// bill arrives.
        public var budgetBlocked = 0
        /// The most important fault that is still happening, or nil when none
        /// is (`RelayFaults.current(faults)`). Kept alongside `faults` so
        /// `RelayVerdict`, `BondModel`, and older reports keep one string seam.
        public var lastError: String?
        /// Every fault source that has failed since the relay started, with
        /// count, recency, and whether each is still current (#710). Travels in
        /// the extension's report so the app can show settled faults without
        /// alarming and without losing history across processes.
        public var faults: [RelayFault] = []
        /// How many times the cellular `NWConnection` was torn down and
        /// recreated because it sat in `.waiting` past
        /// `cellularWaitingTimeout` (#92) - visible so a retry that fires is
        /// provably observable rather than looking identical to one that
        /// never needed to.
        public var cellularRetries = 0
        /// How many times the WIFI LISTENER was torn down and recreated,
        /// either because it failed outright or sat stuck in `.waiting` past
        /// `cellularWaitingTimeout`. Mirrors `cellularRetries`, for the side
        /// that had NOTHING watching it until this field existed - see
        /// `listenerState(_:)`. Live 2026-09-12: a phone's router-inbound
        /// went silently stale mid-drive (an Ethernet adapter went in for
        /// CarPlay on the same phone) while `errors` stayed 0 and
        /// `cellularReady` stayed true, because neither of those has
        /// anything to do with whether the LISTENER itself is still alive -
        /// nothing before this line ever asked.
        public var listenerRetries = 0
        /// When something last ARRIVED from the router, or nil if nothing ever
        /// has. The only evidence on this struct that the far end exists:
        /// every other field is a fact about this phone, and #44 shipped a
        /// screen that said "Connected to the router" on the strength of
        /// `cellularReady` alone.
        ///
        /// A COUNT WOULD NOT BE ENOUGH. `upDatagrams` already proves something
        /// arrived at some point, and it never goes down - so once a single
        /// packet had crossed, the screen said "carrying" forever, including an
        /// hour after the router died. "Never dialled" and "dialled and
        /// stopped" are different faults with different fixes, and only a
        /// timestamp separates them.
        ///
        /// OPTIONAL ON PURPOSE, and not just because "never" needs a value. The
        /// relay runs in a separate binary from the app, so during an update an
        /// older extension can still be writing reports without this key - and
        /// the synthesized decoder does NOT apply a default for a missing key,
        /// it throws keyNotFound. Non-optional here would mean the app read no
        /// report at all for the whole upgrade window.
        public var lastRouterInboundAt: Date?

        /// When home last answered over cellular, or nil for never.
        /// `upDatagrams` never goes down, so it cannot tell a relay that
        /// carries from one whose upstream died an hour ago.
        public var lastHomeReplyAt: Date?

        /// The first packet of the router that home has not answered yet, or
        /// nil. See `LegReport.unansweredSince`.
        public var unansweredSince: Date?

        // Peer adoption also updates lastRouterInboundAt. Count actual messages
        // separately, before a budget or unavailable uplink can drop them.
        var listenerState = "starting"
        var fromRouter = 0
        var firstDatagramAt: Date?
        var lastDatagramAt: Date?
        var refusedSource: String?

        mutating func receivedRouterDatagram(at now: Date) {
            fromRouter += 1
            if firstDatagramAt == nil { firstDatagramAt = now }
            lastDatagramAt = now
        }

        mutating func refusedRouter(_ endpoint: NWEndpoint) {
            rejectedSources += 1
            switch endpoint {
            case .hostPort(.ipv4, _): refusedSource = "ipv4"
            case let .hostPort(.ipv6(address), _):
                // IPv4-mapped IPv6 has the fixed ::ffff:0:0/96 prefix.
                let mapped = address.rawValue.starts(with: [UInt8](repeating: 0, count: 10) + [255, 255])
                refusedSource = mapped ? "ipv6-mapped" : "ipv6"
            case .hostPort(.name, _): refusedSource = "name"
            default: refusedSource = "other"
            }
        }

        // Never send addresses, localized system messages or configuration.
        var relayFields: [String: Any] {
            var fields: [String: Any] = [
                "listener": listenerState, "from_router": fromRouter,
                "refused": rejectedSources, "errors": errors,
            ]
            fields["first_ms"] = firstDatagramAt.map { Int64($0.timeIntervalSince1970 * 1000) }
            fields["last_ms"] = lastDatagramAt.map { Int64($0.timeIntervalSince1970 * 1000) }
            fields["refused_source"] = refusedSource
            if let error = lastError {
                let categories = ["wifi listener restart failed", "wifi listener not usable yet",
                                  "wifi listener", "cellular retry failed", "cellular not usable yet",
                                  "cellular", "dropped upstream", "up", "down", "home receive", "router receive",
                                  "refused a non-local source"]
                fields["last_error"] = categories.first {
                    error == $0 || error.hasPrefix($0 + ":")
                } ?? "other"
            }
            return fields
        }

        public init() {}

        /// CUSTOM DECODE FOR OLDER REPORTS: `cellularRetries` (#92) is newer
        /// than this struct's other counters, so an extension binary from
        /// before this shipped writes a report with no such key - the same
        /// upgrade window `lastRouterInboundAt`'s own doc describes. The
        /// synthesized decoder does not apply a property's default for a
        /// missing key, it throws `keyNotFound`; `decodeIfPresent` is what
        /// makes an older report during that window still decode instead of
        /// the app reading no report at all.
        public init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            upDatagrams = try c.decode(Int.self, forKey: .upDatagrams)
            upBytes = try c.decode(Int.self, forKey: .upBytes)
            downDatagrams = try c.decode(Int.self, forKey: .downDatagrams)
            downBytes = try c.decode(Int.self, forKey: .downBytes)
            errors = try c.decode(Int.self, forKey: .errors)
            cellularReady = try c.decode(Bool.self, forKey: .cellularReady)
            hadCellular = try c.decodeIfPresent(Bool.self, forKey: .hadCellular) ?? cellularReady
            rejectedSources = try c.decode(Int.self, forKey: .rejectedSources)
            budgetExhausted = try c.decodeIfPresent(String.self, forKey: .budgetExhausted)
            budgetBlocked = try c.decode(Int.self, forKey: .budgetBlocked)
            lastError = try c.decodeIfPresent(String.self, forKey: .lastError)
            faults = try c.decodeIfPresent([RelayFault].self, forKey: .faults) ?? []
            cellularRetries = try c.decodeIfPresent(Int.self, forKey: .cellularRetries) ?? 0
            listenerRetries = try c.decodeIfPresent(Int.self, forKey: .listenerRetries) ?? 0
            listenerState = try c.decodeIfPresent(String.self, forKey: .listenerState) ?? "unknown"
            fromRouter = try c.decodeIfPresent(Int.self, forKey: .fromRouter) ?? 0
            firstDatagramAt = try c.decodeIfPresent(Date.self, forKey: .firstDatagramAt)
            lastDatagramAt = try c.decodeIfPresent(Date.self, forKey: .lastDatagramAt)
            refusedSource = try c.decodeIfPresent(String.self, forKey: .refusedSource)
            lastRouterInboundAt = try c.decodeIfPresent(Date.self, forKey: .lastRouterInboundAt)
            lastHomeReplyAt = try c.decodeIfPresent(Date.self, forKey: .lastHomeReplyAt)
            unansweredSince = try c.decodeIfPresent(Date.self, forKey: .unansweredSince)
        }
    }

    private let core: RelayCore

    public init(config: Config) {
        self.core = RelayCore(config: config)
    }

    public func currentStats() -> Stats {
        core.queue.sync { core.currentStats(at: Date()) }
    }

    public func start(onChange: @escaping @Sendable (Stats) -> Void) throws {
        try core.queue.sync { try core.start(onChange: onChange) }
    }

    public func stop() {
        core.queue.sync { core.stop() }
    }

    /// Call back once, when the bytes relayed in both directions reach `total`.
    /// At once if they already have. A later call replaces an earlier one.
    func callOnce(whenBytesReach total: Int, _ call: @escaping @Sendable () -> Void) {
        core.queue.sync { core.callOnce(whenBytesReach: total, call) }
    }

    internal func testCount(up: Int, down: Int) {
        core.queue.sync { core.count(up: up, down: down) }
    }

    /// Exposed for the UI and for tests: how much of the cap is spent.
    public func budgetLedger() -> BudgetLedger {
        core.queue.sync { core.ledger }
    }

    // MARK: - test seams
    //
    // The socket paths cannot be driven off-device, and the gate is only
    // meaningful if it can be shown to REFUSE. These drive the REAL upstream
    // path, so a missing guard shows up as a datagram that was forwarded
    // rather than as a policy quietly disagreeing with itself.

    public func testSpend(bytes: Int) {
        core.queue.sync { core.testSpend(bytes: bytes) }
    }

    public func testForwardUpstream(_ data: Data) {
        core.queue.sync { core.forwardToHome(data) }
    }

    internal func testForwardUpstream(_ data: Data, at now: Date) {
        core.queue.sync { core.forwardToHome(data, now: now) }
    }

    internal func testSetOnChange(_ handler: @escaping @Sendable (Stats) -> Void) {
        core.queue.sync { core.setOnChange(handler) }
    }

    internal func testCurrentStats(at now: Date) -> Stats {
        core.queue.sync { core.currentStats(at: now) }
    }

    internal func testCellularState(_ state: NWConnection.State, at now: Date) {
        core.queue.sync { core.cellularState(state, now: now) }
    }

    /// `NWListener.State` itself needs no device - it is a plain enum, not a
    /// live socket - so this drives `listenerState(_:)` directly rather than
    /// standing up a real listener, the same way `testForwardUpstream` drives
    /// the forwarding path without a real socket underneath it.
    public func testListenerState(_ state: NWListener.State) {
        core.queue.sync { core.listenerState(state, now: Date()) }
    }

    internal func testListenerState(_ state: NWListener.State, at now: Date) {
        core.queue.sync { core.listenerState(state, now: now) }
    }

    internal func testRefuseRouter(_ endpoint: NWEndpoint, at now: Date = Date()) {
        core.queue.sync { core.refuseRouter(endpoint, now: now) }
    }

    /// Drives the actual restart `retryListenerIfStillStuck` performs, once,
    /// without waiting the real `cellularWaitingTimeout` for the generation
    /// gate to allow it - that gate is `CellularWaitingRetry`'s own job and
    /// is already fully covered by `CellularWaitingRetryTests`. This proves
    /// only what `restartListener()` itself does: increments the counter
    /// exactly once and attempts a fresh bind, regardless of whether that
    /// bind succeeds in whatever environment the test runs in.
    public func testRestartListener() {
        core.queue.sync { core.restartListener() }
    }
}

/// Serial-queue core for `CellularRelay`.
///
/// All mutable state and every `NWConnection` / `NWListener` callback execute
/// on `queue`, eliminating per-packet `Task` allocations and actor hops on the
/// forwarding hot path.
private final class RelayCore: @unchecked Sendable {
    let queue = DispatchQueue(label: "app.zippie.companion.cellular-relay", qos: .userInitiated)

    private let config: CellularRelay.Config
    private var listener: NWListener?
    private var cellular: NWConnection?
    /// Where to send replies. Learned from the first inbound datagram rather
    /// than configured, because the router's source port is ephemeral and can
    /// change when it restarts - the same roaming trick the home transport uses.
    private var routerPeer: NWConnection?
    /// When the adopted router last actually sent something. Drives the
    /// takeover window in adoptRouter.
    private var lastRouterActivity = Date.distantPast
    /// Counts BOTH directions against the cap. Counting only upstream would
    /// leave the download half of a bonded session unmetered, which on a phone
    /// is the larger half.
    var ledger: BudgetLedger
    var stats = CellularRelay.Stats()
    private var faults = RelayFaults()
    private var onChange: (@Sendable (CellularRelay.Stats) -> Void)?
    /// Ends an idle leg's slow beat (#911). Nil while the leg is in use.
    private var bytesWatch: (total: Int, call: @Sendable () -> Void)?
    /// The pure half of #92's fix - see that type for why it is separate.
    private var waitingRetry = CellularWaitingRetry()
    /// The SAME pure gate, a second instance, for the wifi listener - see
    /// `listenerState(_:)`. `CellularWaitingRetry` is generic arithmetic on a
    /// timestamp and a generation counter; nothing about it is specific to
    /// the cellular connection it was named for.
    private var listenerWaitingRetry = CellularWaitingRetry()

    /// Rate-limit state for repeating packet-loop drop/send errors so a
    /// cellular outage does not fire `onChange` on every datagram.
    private var lastNoteAt: Date = .distantPast
    private var lastNoteSource: FaultSource?
    private var lastNoteText: String?

    /// How long a stuck `.waiting` cellular connection is tolerated before
    /// giving up on Network.framework's own automatic recovery and forcing a
    /// fresh `NWConnection`.
    private static let cellularWaitingTimeout: TimeInterval = 45

    /// Minimum interval between repeated `publish()` notifications for the
    /// same packet-loop error message (matches Android's `RENOTE_MS`).
    private static let renoteInterval: TimeInterval = 30

    init(config: CellularRelay.Config) {
        self.config = config
        self.ledger = BudgetLedger(budget: config.budget)
    }

    func setOnChange(_ handler: @escaping @Sendable (CellularRelay.Stats) -> Void) {
        onChange = handler
    }

    func start(onChange: @escaping @Sendable (CellularRelay.Stats) -> Void) throws {
        self.onChange = onChange
        try startCellular()
        try startListener()
    }

    func stop() {
        listener?.cancel(); listener = nil
        cellular?.cancel(); cellular = nil
        routerPeer?.cancel(); routerPeer = nil
        stats.cellularReady = false
        // Invalidate, not just clear: a retry already scheduled before this
        // stop must not restart a relay that was deliberately shut down.
        waitingRetry.invalidate()
        listenerWaitingRetry.invalidate()
        publish()
    }

    func testSpend(bytes: Int) {
        ledger.record(bytes: UInt64(bytes))
    }

    // MARK: - cellular side

    private func startCellular() throws {
        let params = NWParameters.udp
        // The line the whole design rests on. Without it the relay would send
        // back out wifi, which would be a loop rather than a second path -
        // traffic would leave by the same interface it arrived on and the
        // "bond" would be one link wearing two hats.
        params.requiredInterfaceType = .cellular

        let conn = NWConnection(
            host: NWEndpoint.Host(config.homeHost),
            port: NWEndpoint.Port(rawValue: config.homePort)!,
            using: params
        )
        conn.stateUpdateHandler = { [weak self, weak conn] state in
            guard let self, let conn, self.cellular === conn else { return }
            self.cellularState(state)
        }
        conn.start(queue: queue)
        cellular = conn
        receiveFromHome(conn)
    }

    func cellularState(_ state: NWConnection.State, now: Date = Date()) {
        switch state {
        case .ready:
            stats.markCellularReady()
            faults.cleared(.cellular)
            waitingRetry.leftWaiting()
        case let .failed(e):
            stats.cellularReady = false
            faults.failed(.cellular, message: "cellular: \(e.localizedDescription)", at: now)
            stats.errors += 1
            // A failed connection never comes back by itself.
            let generation = waitingRetry.enteredWaiting(now: now)
            scheduleWaitingRetry(generation: generation)
        case let .waiting(reason):
            stats.cellularReady = false
            faults.failed(.cellular,
                          message: "cellular not usable yet: " + CellularRelay.describe(reason),
                          at: now)
            let generation = waitingRetry.enteredWaiting(now: now)
            scheduleWaitingRetry(generation: generation)
        default:
            break
        }
        publish(at: now)
    }

    private func scheduleWaitingRetry(generation: Int) {
        queue.asyncAfter(deadline: .now() + Self.cellularWaitingTimeout) { [weak self] in
            self?.retryCellularIfStillStuck(generation: generation)
        }
    }

    private func retryCellularIfStillStuck(generation: Int) {
        let now = Date()
        guard waitingRetry.shouldRetry(scheduledFor: generation, now: now,
                                        timeout: Self.cellularWaitingTimeout)
        else { return }
        stats.cellularRetries += 1
        cellular?.cancel()
        do {
            try startCellular()
        } catch {
            faults.failed(.cellular, message: "cellular retry failed: \(error.localizedDescription)", at: now)
            publish(at: now)
        }
    }

    // MARK: - wifi listener health

    func listenerState(_ state: NWListener.State, now: Date = Date()) {
        switch state {
        case .ready:
            stats.listenerState = "ready"
            faults.cleared(.listener)
            listenerWaitingRetry.leftWaiting()
        case let .failed(e):
            stats.listenerState = "failed"
            stats.errors += 1
            faults.failed(.listener, message: "wifi listener: \(e.localizedDescription)", at: now)
            listenerWaitingRetry.leftWaiting()
        case let .waiting(reason):
            stats.listenerState = "waiting"
            faults.failed(.listener,
                          message: "wifi listener not usable yet: " + CellularRelay.describe(reason),
                          at: now)
            let generation = listenerWaitingRetry.enteredWaiting(now: now)
            scheduleListenerWaitingRetry(generation: generation)
        case .cancelled:
            stats.listenerState = "cancelled"
        default:
            break
        }
        publish(at: now)
    }

    private func scheduleListenerWaitingRetry(generation: Int) {
        queue.asyncAfter(deadline: .now() + Self.cellularWaitingTimeout) { [weak self] in
            self?.retryListenerIfStillStuck(generation: generation)
        }
    }

    private func retryListenerIfStillStuck(generation: Int) {
        guard listenerWaitingRetry.shouldRetry(scheduledFor: generation, now: Date(),
                                               timeout: Self.cellularWaitingTimeout)
        else { return }
        restartListener()
    }

    func restartListener() {
        stats.listenerRetries += 1
        listener?.cancel()
        listener = nil
        do {
            try startListener()
        } catch {
            let now = Date()
            stats.listenerState = "failed"
            faults.failed(.listener,
                          message: "wifi listener restart failed: \(error.localizedDescription)",
                          at: now)
            publish(at: now)
        }
    }

    private func receiveFromHome(_ conn: NWConnection) {
        conn.receiveMessage { [weak self] data, _, _, error in
            guard let self, self.cellular === conn else { return }
            if let data, !data.isEmpty {
                self.faults.worked(.cellReceive)
                self.forwardToRouter(data)
            }
            guard let error else {
                self.receiveFromHome(conn)
                return
            }
            self.noteRateLimited(source: .cellReceive,
                                 error: "home receive: \(error.localizedDescription)")
            // Not at once: an error that stays would come back without end.
            self.queue.asyncAfter(deadline: .now() + CellularRelay.receiveAgainAfter) { [weak self] in
                guard let self, CellularRelay.canStillReceive(conn.state) else { return }
                self.receiveFromHome(conn)
            }
        }
    }

    // MARK: - wifi side

    private func startListener() throws {
        let params = NWParameters.udp
        // SINGLE-RELAY INVARIANT. Only one listener may own this port: with
        // endpoint reuse on, a second relay instance binds happily and the two
        // split the router's flow between them, silently. With it off, a second
        // bind is refused, that listener enters .failed, and the conflict is
        // surfaced in this relay's own stats (errors / lastError) rather than
        // being mistaken for a working leg.
        params.allowLocalEndpointReuse = false
        let l = try NWListener(using: params,
                               on: NWEndpoint.Port(rawValue: config.listenPort)!)
        l.newConnectionHandler = { [weak self] conn in
            guard let self else { return }
            conn.stateUpdateHandler = { _ in }
            conn.start(queue: self.queue)
            self.adoptRouter(conn)
        }
        stats.listenerState = "starting"
        l.stateUpdateHandler = { [weak self, weak l] state in
            guard let self, let l, self.listener === l else { return }
            self.listenerState(state)
        }
        l.start(queue: queue)
        listener = l
    }

    private func adoptRouter(_ conn: NWConnection) {
        let now = Date()
        guard CellularRelay.canAdoptRouter(conn.endpoint, current: routerPeer?.endpoint,
                                           idle: now.timeIntervalSince(lastRouterActivity)) else {
            refuseRouter(conn.endpoint, now: now)
            conn.cancel()
            return
        }
        routerPeer?.cancel()
        routerPeer = conn
        noteRouterActivity(at: now)
        // Published here, once per adoption rather than per datagram: this is
        // the first moment the app can be told the router exists at all, and
        // the heartbeat only flushes what the last publish recorded.
        publish(at: now)
        receiveFromRouter(conn)
    }

    func refuseRouter(_ endpoint: NWEndpoint, now: Date = Date()) {
        stats.refusedRouter(endpoint)
        if !CellularRelay.isLocalEndpoint(endpoint) {
            faults.failed(.routerSource, message: "refused a non-local source", at: now)
        }
        publish(at: now)
    }

    private func noteRouterActivity(at now: Date = Date()) {
        lastRouterActivity = now
        stats.unansweredSince = LegReport.unansweredSince(
            stats.unansweredSince, lastInbound: stats.lastRouterInboundAt, now: now)
        stats.lastRouterInboundAt = now
    }

    private func receiveFromRouter(_ conn: NWConnection) {
        conn.receiveMessage { [weak self] data, _, _, error in
            // Cancellation can still deliver queued data or an error from the old port.
            guard let self, self.routerPeer === conn else { return }
            if let data, !data.isEmpty {
                let now = Date()
                self.noteRouterActivity(at: now)
                self.stats.receivedRouterDatagram(at: now)
                self.faults.receivedRouterDatagram()
                self.forwardToHome(data, now: now)
            }
            guard let error else {
                self.receiveFromRouter(conn)
                return
            }
            self.noteRateLimited(source: .lanReceive,
                                 error: "router receive: \(error.localizedDescription)")
            // Not at once: an error that stays would come back without end.
            self.queue.asyncAfter(deadline: .now() + CellularRelay.receiveAgainAfter) { [weak self] in
                guard let self, CellularRelay.canStillReceive(conn.state) else { return }
                self.receiveFromRouter(conn)
            }
        }
    }

    // MARK: - forwarding

    /// True while the relay may still spend cellular. Checked on the way UP,
    /// which is the only direction we can actually refuse: once home has sent
    /// something down, the bytes are already paid for.
    private func withinBudget(now: Date = Date()) -> Bool {
        // Kept, not only asked: a used limit records nothing, so a corrected
        // clock would otherwise never reach the counter.
        ledger.rollover(now: now)
        let verdict = ledger.verdict(now: now)
        if verdict.isAllowed {
            if stats.budgetExhausted != nil {
                // A rollover re-opened the tap; say so rather than leaving the
                // old message sitting there describing a state that has ended.
                stats.budgetExhausted = nil
                publish()
            }
            return true
        }
        if stats.budgetExhausted != verdict.reason {
            stats.budgetExhausted = verdict.reason
            publish()
        }
        return false
    }

    func forwardToHome(_ data: Data, now: Date = Date()) {
        // THE CAP IS ENFORCED, NOT DISPLAYED. A budget that only warns is what
        // produces a surprise bill, and the phone is the one place in this
        // system where the data is metered and someone else pays for it.
        guard withinBudget(now: now) else {
            stats.budgetBlocked += 1
            return
        }
        guard let cellular, stats.cellularReady else {
            // Dropped on purpose rather than queued. A relay that buffers while
            // its uplink is down delivers a burst of stale packets when it
            // recovers, which is worse for a reordering transport than the loss.
            noteRateLimited(source: .cellSend, error: "dropped upstream: cellular not ready", now: now)
            return
        }
        cellular.send(content: data, completion: .contentProcessed { [weak self] error in
            guard let self else { return }
            if let error {
                guard self.cellular === cellular else { return }
                self.noteRateLimited(source: .cellSend, error: "up: \(error.localizedDescription)")
            } else {
                self.count(up: data.count, currentPeer: self.cellular === cellular)
            }
        })
    }

    private func forwardToRouter(_ data: Data) {
        stats.lastHomeReplyAt = Date()
        stats.unansweredSince = nil
        guard let routerPeer else { return }
        routerPeer.send(content: data, completion: .contentProcessed { [weak self] error in
            guard let self else { return }
            if let error {
                guard self.routerPeer === routerPeer else { return }
                self.noteRateLimited(source: .lanSend, error: "down: \(error.localizedDescription)")
            } else {
                // Successful sends still consume budget across a port change.
                self.count(down: data.count, currentPeer: self.routerPeer === routerPeer)
            }
        })
    }

    func callOnce(whenBytesReach total: Int, _ call: @escaping @Sendable () -> Void) {
        bytesWatch = (total, call)
        checkBytesWatch()
    }

    private func checkBytesWatch() {
        guard let watch = bytesWatch, stats.upBytes + stats.downBytes >= watch.total else { return }
        bytesWatch = nil
        watch.call()
    }

    func count(up: Int? = nil, down: Int? = nil, currentPeer: Bool = true) {
        if let up {
            stats.upDatagrams += 1
            stats.upBytes += up
            if currentPeer { faults.sentDatagram(upstream: true) }
        }
        if let down {
            stats.downDatagrams += 1
            stats.downBytes += down
            if currentPeer { faults.sentDatagram(upstream: false) }
        }
        // BOTH directions count against the cap. The carrier bills for the
        // download too, and on a phone that is the larger half - metering only
        // what we sent would undercount a bonded session by most of its volume.
        ledger.record(bytes: UInt64((up ?? 0) + (down ?? 0)))
        checkBytesWatch()
    }

    private func noteRateLimited(source: FaultSource, error: String, now: Date = Date()) {
        stats.errors += 1
        faults.failed(source, message: error, at: now)
        let elapsed = now.timeIntervalSince(lastNoteAt)
        if source == lastNoteSource && error == lastNoteText && elapsed >= 0 && elapsed < Self.renoteInterval {
            return
        }
        lastNoteSource = source
        lastNoteText = error
        lastNoteAt = now
        publish(at: now)
    }

    func currentStats(at now: Date) -> CellularRelay.Stats {
        var snapshot = stats
        snapshot.faults = faults.snapshot(at: now)
        snapshot.lastError = RelayFaults.current(snapshot.faults)
        return snapshot
    }

    private func publish(at now: Date = Date()) {
        onChange?(currentStats(at: now))
    }
}

extension CellularRelay {
    /// Why Network.framework is holding this connection, in words that name
    /// the actual fault rather than a list of suspects.
    ///
    /// Deliberately `static` and non-private: it is the only seam through
    /// which a test can pin this mapping, because `NWConnection` state
    /// delivery needs a device and a live radio.
    static func describe(_ error: NWError) -> String {
        switch error {
        case let .posix(code):
            switch code {
            case .ENETDOWN:     return "the cellular interface is down"
            case .ENETUNREACH:  return "no route over cellular"
            case .EHOSTUNREACH: return "the home end is unreachable over cellular"
            case .ETIMEDOUT:    return "cellular timed out reaching the home end"
            case .EPERM, .EACCES:
                return "cellular is not permitted for this process "
                     + "(check Settings > Cellular and Low Data Mode)"
            default:            return "cellular error \(code.rawValue)"
            }
        case let .dns(code):
            // The one this design invites: with requiredInterfaceType set,
            // the HOSTNAME has to resolve over cellular too, so a home host
            // that only resolves through the router's resolver never comes
            // up here - and looks exactly like "no signal".
            return "cannot resolve the home host over cellular (DNS \(code))"
        case let .tls(code):
            return "TLS refused over cellular (\(code))"
        @unknown default:
            return error.localizedDescription
        }
    }

    /// How long a side waits after an error on receive before it reads again.
    public static let receiveAgainAfter: TimeInterval = 0.2

    /// One lost datagram is an error too, for example while home restarts, and
    /// the connection lives on. Only one that has ended is not read again.
    public static func canStillReceive(_ state: NWConnection.State) -> Bool {
        switch state {
        case .cancelled, .failed:
            return false
        default:
            return true
        }
    }

    /// The router can reopen its socket immediately. Only a different address
    /// must wait for five seconds of silence from the current router.
    static func canAdoptRouter(_ candidate: NWEndpoint, current: NWEndpoint?, idle: TimeInterval) -> Bool {
        guard isLocalEndpoint(candidate), case let .hostPort(host, _) = candidate else { return false }
        guard let current else { return true }
        guard case let .hostPort(previous, _) = current else { return false }
        return host == previous || idle >= 5
    }

    /// True for link-local and RFC1918 sources - the only places the router can
    /// legitimately be. Deliberately strict: CGNAT (100.64/10) is excluded even
    /// though a carrier could hand it out, because the ROUTER is never reached
    /// over carrier space, and that range is shared with the tailnet.
    static func isLocalEndpoint(_ endpoint: NWEndpoint) -> Bool {
        guard case let .hostPort(host, _) = endpoint else { return false }
        guard case let .ipv4(addr) = host else { return false }
        let b = addr.rawValue
        guard b.count == 4 else { return false }
        switch (b[0], b[1]) {
        case (10, _):                       return true   // RFC1918 /8
        case (192, 168):                    return true   // RFC1918 /16
        case (172, 16...31):                return true   // RFC1918 /12
        case (169, 254):                    return true   // link-local /16
        case (127, _):                      return true   // loopback, for tests
        default:                            return false
        }
    }
}
