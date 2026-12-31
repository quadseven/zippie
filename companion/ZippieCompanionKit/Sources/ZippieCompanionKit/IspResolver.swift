import Foundation
import Network

/// One DNS exchange over ONE route, as the resolver needs it: a name and a
/// record type in, the answer values out.
///
/// A protocol rather than a direct `NWConnection` call so the resolution rules
/// (which query comes first, what is cached, when a name is cleared) are
/// provable in a plain test with a fake, with no radio. The real route is
/// `CellularDnsRoute`.
///
/// An implementation must return within a bounded time, and an empty array
/// means "nothing answered". It never throws: a timeout, a dead radio and a
/// refused bind all mean the same thing here, no name this round.
public protocol IspRoute: Sendable {
    func query(name: String, type: UInt16) async -> [String]
}

/// DNS over the CELLULAR interface, and nothing else.
///
/// WHY NOT THE SYSTEM RESOLVER. The system resolver follows the default route,
/// which on a phone sitting on the zippie router's Wi-Fi is the router's own
/// uplink: it would name the router's ISP, not the carrier this relay leg
/// actually egresses through. `NWParameters.requiredInterfaceType` is the one
/// public knob that pins a connection to the cellular radio (the same reason
/// `CellularProbe` uses it), so the query is a hand-built UDP packet sent over
/// an `NWConnection` that can only use cellular.
///
/// THE RESOLVER IS A NUMBER. The query goes to the same OpenDNS address the
/// router side uses, and `myip.opendns.com` answered by it is this phone's
/// public address as the carrier presents it. No Apple DNS stack, no HTTP client,
/// no HTTP geolocation service.
///
/// A FRESH CONNECTION PER QUERY. A refresh is a handful of queries a minute
/// apart, and a long-lived socket would have to be rebuilt whenever the cellular
/// path changed anyway. A connected UDP `NWConnection` only receives from the
/// endpoint it was opened to, so a reply from anywhere else never arrives; the
/// parser still checks the id and the question.
public struct CellularDnsRoute: IspRoute {
    public static let resolverAddress = "208.67.222.222"
    public static let resolverPort: UInt16 = 53

    public let timeoutSeconds: Double

    private static let queue = DispatchQueue(label: "app.zippie.companion.isp-dns")

    public init(timeoutSeconds: Double = 1.5) {
        self.timeoutSeconds = timeoutSeconds
    }

    /// The connection parameters for every query. Exposed so a test can prove
    /// the route is pinned to cellular without opening a socket.
    ///
    /// `requiredInterfaceType` is the pin. The prohibited list is belt and
    /// braces: if a future SDK ever treated the requirement as a preference, a
    /// query still could not leave over Wi-Fi or Ethernet, where it would name
    /// the wrong provider and report it as the phone's.
    public static func parameters() -> NWParameters {
        let params = NWParameters.udp
        params.requiredInterfaceType = .cellular
        params.prohibitedInterfaceTypes = [.wifi, .wiredEthernet, .loopback]
        return params
    }

    public func query(name: String, type: UInt16) async -> [String] {
        let id = UInt16.random(in: 0...UInt16.max)
        guard let request = try? IspDns.query(id: id, name: name, type: type),
              let port = NWEndpoint.Port(rawValue: Self.resolverPort)
        else { return [] }
        let connection = NWConnection(
            host: NWEndpoint.Host(Self.resolverAddress),
            port: port,
            using: Self.parameters()
        )
        let timeout = timeoutSeconds

        let reply: [UInt8]? = await withCheckedContinuation { (continuation: CheckedContinuation<[UInt8]?, Never>) in
            let finished = Locked(false)
            let finish: @Sendable ([UInt8]?) -> Void = { bytes in
                // Resumed exactly once: the timeout races the callbacks.
                guard finished.exchange(true) == false else { return }
                connection.cancel()
                continuation.resume(returning: bytes)
            }

            connection.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    connection.send(content: Data(request), completion: .contentProcessed { error in
                        if error != nil { finish(nil) }
                    })
                    connection.receiveMessage { data, _, _, error in
                        if error != nil {
                            finish(nil)
                        } else {
                            finish(data.map { [UInt8]($0) })
                        }
                    }
                case .waiting, .failed, .cancelled:
                    // `.waiting` with a required interface means that
                    // interface is not usable right now (cellular is off, or
                    // in airplane mode). No name this round, not a fallback.
                    finish(nil)
                default:
                    break
                }
            }
            connection.start(queue: Self.queue)
            Self.queue.asyncAfter(deadline: .now() + timeout) { finish(nil) }
        }

        guard let reply else { return [] }
        return IspDns.answers(reply, expectedID: id, name: name, type: type)
    }
}

/// Names the provider behind the cellular uplink, off the announce path.
///
/// WHY IT IS ASYNCHRONOUS. The announce renewal is a 15 second lease clock
/// (`LegAnnouncer.renewInterval`); DNS can take a second or more, or fail
/// slowly. `name()` is read by the announce loop and never blocks, and every
/// lookup runs on this resolver's own task. A slow or dead resolver therefore
/// costs at most a missing name, never a late renewal.
///
/// INDEPENDENT OF RENEWAL. The refresh loop is its own `Task` and knows nothing
/// about the announcer, so a failed renewal cannot stop discovery and a failed
/// lookup cannot delay a renewal.
///
/// CACHED BY PUBLIC IP, AND CLEARED WHEN THAT IS NO LONGER TRUE. The provider
/// behind an address does not change, so one lookup per public IP is enough
/// (a name is only cached when a lookup produced one). A changed public IP, a
/// lost cellular route or a failed public-IP query clears the reported name at
/// once, rather than announcing yesterday's provider on today's uplink.
public final class IspResolver: @unchecked Sendable {
    /// The name that answers with the caller's public IPv4 address.
    public static let publicIPName = "myip.opendns.com"

    /// How often the public IP is re-read. One cheap query; the provider
    /// lookups only run for an address not seen before.
    public static let defaultRefreshInterval: Double = 60

    /// The same while the leg is idle and has a name (#911). A new mobile
    /// network is asked at once, see `networkChanged()`.
    public static let defaultIdleRefreshInterval: Double = 900

    /// A query that has not answered by then is given up on, so one dead
    /// resolver cannot pin a refresh for longer than a few seconds.
    public static let defaultQueryDeadline: Double = 2

    private let route: IspRoute
    private let queryDeadline: Double
    private let refreshInterval: Double
    private let idleRefreshInterval: Double

    private let lock = NSLock()
    private var cache: [String: String] = [:]
    private var currentIP: String?
    private var currentName: String?
    private var loop: Task<Void, Never>?
    private var idle = false

    public init(route: IspRoute,
                queryDeadline: Double = IspResolver.defaultQueryDeadline,
                refreshInterval: Double = IspResolver.defaultRefreshInterval,
                idleRefreshInterval: Double = IspResolver.defaultIdleRefreshInterval) {
        self.route = route
        self.queryDeadline = queryDeadline
        self.refreshInterval = refreshInterval
        self.idleRefreshInterval = idleRefreshInterval
    }

    /// The provider name for the current public IP, or nil. Reads memory only:
    /// it never does DNS, so it is safe to call from the announce loop.
    public func name() -> String? {
        lock.lock()
        defer { lock.unlock() }
        return currentName
    }

    /// Resolve now, then keep refreshing until `stop()`.
    public func start() {
        lock.lock()
        defer { lock.unlock() }
        startLocked()
    }

    /// The lock is held.
    private func startLocked() {
        loop?.cancel()
        loop = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.refresh()
                try? await Task.sleep(nanoseconds: UInt64(self.pause() * 1_000_000_000))
            }
        }
    }

    /// Without a name the ordinary interval holds, idle or not.
    private func pause() -> Double {
        lock.lock()
        defer { lock.unlock() }
        return idle && currentName != nil ? idleRefreshInterval : refreshInterval
    }

    /// Whether the leg is idle. Back in use, the lookup that a long pause put
    /// off is made at once.
    public func setIdle(_ value: Bool) {
        lock.lock()
        defer { lock.unlock() }
        guard value != idle else { return }
        idle = value
        if !value, loop != nil { startLocked() }
    }

    /// The system reports a change of the mobile network. In use the next
    /// lookup is at most a minute away and nothing changes; an idle leg asks
    /// now instead of in a quarter of an hour.
    public func networkChanged() {
        lock.lock()
        defer { lock.unlock() }
        if idle, loop != nil { startLocked() }
    }

    /// Stop refreshing and forget the name: a stopped relay reports nothing.
    public func stop() {
        lock.lock()
        loop?.cancel()
        loop = nil
        idle = false
        currentIP = nil
        currentName = nil
        lock.unlock()
    }

    /// One discovery round. Public so a test can drive it without a timer.
    public func refresh() async {
        guard let publicIP = IspDns.firstIPv4(await ask(Self.publicIPName, IspDns.typeA)) else {
            // No public IP means no cellular route (or no answer). Whatever
            // name was shown belonged to an uplink we can no longer see.
            update(ip: nil, name: nil, cacheIt: false)
            return
        }
        if let cached = cachedName(for: publicIP) {
            update(ip: publicIP, name: cached, cacheIt: false)
            return
        }
        // An address we have not named: drop the old name BEFORE the lookups,
        // so a slow lookup never leaves the previous provider on a new IP.
        update(ip: publicIP, name: nil, cacheIt: false)

        var resolved = await reverseDNS(publicIP)
        if resolved == nil {
            resolved = await teamCymru(publicIP)
        }
        update(ip: publicIP, name: resolved, cacheIt: resolved != nil)
    }

    // MARK: - state

    private func cachedName(for ip: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        return cache[ip]
    }

    private func update(ip: String?, name: String?, cacheIt: Bool) {
        lock.lock()
        defer { lock.unlock() }
        // A refresh that was stopped or replaced while it ran must not write a
        // name over what came after it.
        guard !Task.isCancelled else { return }
        currentIP = ip
        currentName = name
        if cacheIt, let ip, let name { cache[ip] = name }
    }

    // MARK: - lookups

    /// PTR first: one query, and it usually carries the brand already.
    private func reverseDNS(_ publicIP: String) async -> String? {
        let name = IspDns.reversed(publicIP, suffix: "in-addr.arpa")
        for answer in await ask(name, IspDns.typePTR) {
            if let provider = IspDns.providerFromPtr(answer) { return provider }
        }
        return nil
    }

    /// The Team Cymru fallback: the origin record names the ASN for this
    /// address, and the ASN record names its holder. Both records are validated
    /// against the address and ASN asked for, so a resolver that answers with
    /// somebody else's data yields no name.
    private func teamCymru(_ publicIP: String) async -> String? {
        let origin = IspDns.reversed(publicIP, suffix: "origin.asn.cymru.com")
        var queried = Set<String>()
        for answer in await ask(origin, IspDns.typeTXT) {
            guard let asn = IspDns.originASN(answer, expectedIP: publicIP),
                  queried.insert(asn).inserted else { continue }
            for asnAnswer in await ask("AS\(asn).asn.cymru.com", IspDns.typeTXT) {
                if let provider = IspDns.providerFromCymru(asnAnswer, expectedASN: asn) {
                    return provider
                }
            }
        }
        return nil
    }

    /// One query with a hard deadline. The route's own timeout is the normal
    /// bound; this is the second one, so a route that misbehaves still cannot
    /// hold a refresh. Whichever finishes first wins and the other is cancelled.
    private func ask(_ name: String, _ type: UInt16) async -> [String] {
        let route = self.route
        let deadline = queryDeadline
        return await withTaskGroup(of: [String]?.self) { group in
            group.addTask { await route.query(name: name, type: type) }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(deadline * 1_000_000_000))
                return nil
            }
            let first = await group.next() ?? nil
            group.cancelAll()
            return first ?? []
        }
    }
}
