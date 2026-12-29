import Foundation

/// Tells the router this phone is here, and keeps saying so.
///
/// WHY THIS REPLACES A CONFIG ENTRY. The router used to carry a static leg for
/// each phone: a name and a fixed address in zippie.toml. A phone is not a
/// fixed address. It moves on DHCP, it leaves, it comes back, and the entry
/// stayed - so the router kept dialling an address a phone held once, sprayed
/// megabytes into it, and reported the leg as healthy because a configured leg
/// passes the shallow checks.
///
/// An announcement is a LEASE. It expires. A phone that goes into a tunnel or
/// runs out of battery stops renewing and its leg goes away on its own, which
/// is the property a config file can never have.
///
/// RENEWED FROM THE EXTENSION, NOT THE APP. The relay runs in a Network
/// Extension precisely so it survives the app being closed; announcing from
/// the app would mean the leg expiring the moment someone locked their phone
/// while it was still relaying.
public actor LegAnnouncer {

    public struct Config: Sendable {
        /// The router's console on the LAN. Announcing over the tailnet would
        /// be announcing to a router we are not on the network of.
        public let consoleHost: String
        public let token: String
        /// The router's key for this leg. Stable across address changes - it is
        /// what makes a moved phone an update rather than a second leg.
        public let name: String
        public let label: String
        public let listenPort: UInt16

        public init(consoleHost: String, token: String, name: String,
                    label: String, listenPort: UInt16) {
            self.consoleHost = consoleHost
            self.token = token
            self.name = name
            self.label = label
            self.listenPort = listenPort
        }

        public var issue: RelayAnnouncementIssue? {
            if token.trimmed().isEmpty { return .missingToken }
            if consoleHost.trimmed().isEmpty { return .missingConsole }
            if name.trimmed().isEmpty { return .missingIdentity }
            if listenPort == 0 { return .missingPort }
            return nil
        }

        public var isUsable: Bool { issue == nil }
    }

    /// The router caps a lease at 300s and defaults to 45s. Renewing at a third
    /// of that means two consecutive failures - a lock screen, a bad radio
    /// moment - do not drop the leg.
    public static let leaseSeconds: Double = 45
    public static let renewInterval: Double = 15

    public enum Outcome: Sendable, Equatable {
        case announced(leaseRemaining: Double)
        case refused(String)
        case unreachable(String)
    }

    private let session: URLSession
    /// How long one renewal waits. A `let` set here rather than the static
    /// alone, so a test can run ten minutes' worth of renewals in two seconds
    /// (#911). Production takes the default, which is the static.
    private let renewInterval: Double
    private var renewTask: Task<Void, Never>?

    public init(session: URLSession = .shared,
                renewInterval: Double = LegAnnouncer.renewInterval) {
        self.session = session
        self.renewInterval = renewInterval
    }

    /// One announcement. `address` is this phone's own LAN address; nil means
    /// we are not on a local network and there is nothing to announce.
    ///
    /// `ispName` is the provider behind this phone's cellular uplink, when one
    /// is known. It is optional on the wire and display-only on the router. It
    /// is passed in rather than looked up here, so an announcement never waits
    /// on DNS: the caller hands over whatever is cached at that moment.
    public func announce(_ config: Config, address: String?, ispName: String? = nil,
                         stats: CellularRelay.Stats? = nil) async -> Outcome {
        guard config.isUsable else { return .refused("announcer is not configured") }
        guard let address, !address.isEmpty else {
            // NOT AN ERROR. Off a local network there is no address the router
            // could dial, and announcing a wrong one is worse than silence.
            return .refused("no local address to announce")
        }
        var body: [String: Any] = [
            "name": config.name,
            "host": address,
            "port": Int(config.listenPort),
            "label": config.label,
            "lease_s": Self.leaseSeconds,
        ]
        // A name the router would refuse is dropped, never sent: the router
        // rejects the WHOLE announce for a bad `isp_name`, and losing a display
        // label must not cost the lease.
        if let name = IspDns.normalizedName(ispName) {
            body["isp_name"] = name
        }
        body["relay_stats"] = stats?.relayFields
        // Sent only when there are stats to derive it from, so an announce
        // without them is what it was and an older router never sees the key.
        if let stats { body["leg_report"] = LegReport.from(stats).json }
        return await post("/api/legs/announce", body, config)
    }

    /// An explicit goodbye, so a phone that stops relaying on purpose does not
    /// linger for a whole lease. `report` says why, for the router to keep and
    /// the hub to show. It never makes a leg.
    @discardableResult
    public func withdraw(_ config: Config, report: LegReport? = nil) async -> Outcome {
        guard config.isUsable else { return .refused("announcer is not configured") }
        var body: [String: Any] = ["name": config.name]
        if let report { body["leg_report"] = report.json }
        return await post("/api/legs/withdraw", body, config)
    }

    private func post(_ path: String, _ body: [String: Any], _ config: Config) async -> Outcome {
        guard let url = URL(string: "https://\(config.consoleHost)\(path)"),
              let data = try? JSONSerialization.data(withJSONObject: body) else {
            return .refused("could not build the request")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.httpBody = data
        req.setValue("Bearer \(config.token)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // Short. On the router's own LAN this is a sub-millisecond request, and
        // anywhere else it should fail fast rather than hold the relay's queue.
        req.timeoutInterval = 4

        do {
            let (payload, response) = try await ConsoleTransport.data(for: req, session: session)
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            guard code == 200 else {
                // The router's own words. It says exactly which field it
                // refused, and inventing a friendlier message would lose that.
                let detail = (try? JSONSerialization.jsonObject(with: payload))
                    .flatMap { ($0 as? [String: Any])?["error"] as? String }
                return .refused(detail ?? "HTTP \(code)")
            }
            let lease = (try? JSONSerialization.jsonObject(with: payload))
                .flatMap { ($0 as? [String: Any])?["lease_s"] as? Double }
            return .announced(leaseRemaining: lease ?? Self.leaseSeconds)
        } catch {
            return .unreachable(error.localizedDescription)
        }
    }

    // MARK: - keeping the lease alive

    /// Announce now, then keep renewing until stopped.
    ///
    /// `ispName` is read once per renewal and must return from memory: it is
    /// called on the renewal path, so a closure that waited on DNS would delay
    /// the 15 second cadence. `IspResolver.name()` is exactly that.
    public func start(_ config: Config, address: @escaping @Sendable () -> String?,
                      ispName: @escaping @Sendable () -> String? = { nil },
                      stats: @escaping @Sendable () async -> CellularRelay.Stats? = { nil },
                      report: (@Sendable (Outcome) -> Void)? = nil) {
        renewTask?.cancel()
        renewTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                let outcome = await self.announce(config, address: address(), ispName: ispName(),
                                                  stats: await stats())
                report?(outcome)
                try? await Task.sleep(nanoseconds: UInt64(max(0, self.renewInterval) * 1_000_000_000))
            }
        }
    }

    /// How long a stopping relay waits for its goodbye. On the router's LAN
    /// the answer takes milliseconds. A router that is gone never answers, and
    /// the system is waiting for the extension to finish.
    public static let goodbyeLimit: TimeInterval = 2

    /// Stop renewing, and say goodbye. RETURNS WHEN THE GOODBYE IS DONE or the
    /// limit is up, so the caller can hold the process open for it. Sent from
    /// a task nobody waited for, it was lost whenever the system ended the
    /// extension first.
    public func stop(_ config: Config, report: LegReport? = nil,
                     within limit: TimeInterval = LegAnnouncer.goodbyeLimit) async {
        renewTask?.cancel()
        renewTask = nil
        await withTaskGroup(of: Void.self) { group in
            group.addTask { _ = await self.withdraw(config, report: report) }
            group.addTask { try? await Task.sleep(nanoseconds: UInt64(limit * 1_000_000_000)) }
            await group.next()
            // Cancels the request, or the sleep, whichever is left.
            group.cancelAll()
        }
    }
}
