import Foundation
import Network
import NetworkExtension
import ZippieCompanionKit
import os

#if canImport(Zippie)
import Zippie
#endif

/// Client mode: this phone's OWN traffic, bonded over wifi and cellular to home.
///
/// THE OPPOSITE OF THE RELAY. The contributor path forwards the travel router's
/// frames and captures nothing of this device's traffic - that is why the
/// tunnel it installs is inert (`includedRoutes = []`). Here the tunnel is the
/// point: routed packets are read off `packetFlow`, handed to the Go datapath,
/// sprayed across whichever links are up, and reassembled at home. When every
/// path stops answering, the routes are released until a keepalive replies.
///
/// WHAT PROTECTS IT. The datapath frames are sealed (AES-256-GCM, see seal.go)
/// because the phone is originating its own IP packets across hotel wifi and a
/// carrier network. The relay never needed that - what it carried was already
/// WireGuard ciphertext - and getting this wrong would have been a downgrade
/// dressed up as a new feature.
///
/// THE LOOPBACK HOP. Packets reach the datapath through a UDP socket on
/// 127.0.0.1 rather than a direct function call. That is not laziness: it is the
/// SAME interface the travel router's WireGuard uses, so the phone exercises the
/// code path that has been carrying real traffic for months instead of a second
/// one written for it. The cost is one loopback send per packet.
@available(iOS 16.0, *)
final class ClientTunnel {

    private static let log = Logger(subsystem: "app.zippie.companion.tunnel",
                                    category: "client")

    /// The phone's address inside the tunnel.
    ///
    /// A /32 in a range home owns. It is NOT negotiated - there is no control
    /// protocol yet - so it comes from the pairing configuration and home is
    /// told the same value. A mismatch means home cannot route replies back,
    /// which is why it is configured in one place rather than defaulted here.
    private let config: ClientConfig
    private let packetFlow: NEPacketTunnelFlow

    // BEHIND THE GUARD, not merely used behind it. The type itself comes from
    // the gomobile framework, so a build without it must not even name the
    // property - otherwise the whole extension fails to compile rather than
    // degrading to "client mode unavailable".
    #if canImport(Zippie)
    private var datapath: MobileClient?
    #endif
    private var socket: NWConnection?
    private let queue = DispatchQueue(label: "app.zippie.client", qos: .userInitiated)
    private var running = false
    private var probeTimer: DispatchSourceTimer?
    private var recovery = ClientRouteRecovery()
    private var appliedRouteState = ClientRouteRecovery.State.capturing
    private var applyingRoutes = false
    var applyRouteState: ((ClientRouteRecovery.State, @escaping (Error?) -> Void) -> Void)?
    /// A full tunnel: told when its routes have moved.
    var routeStateChanged: ((ClientRouteRecovery.State) -> Void)?
    /// Told when home answers, and when it has fallen silent.
    var homeStateChanged: ((ClientRouteRecovery.State) -> Void)?

    // MARK: - path observation (#64) and rebuild (#65)

    /// Watches the SAME thing `start()` reads once at startup - whether an
    /// interface exists, is up, and what it is - but continuously, so an
    /// Ethernet adapter arriving or leaving mid-drive is a recorded
    /// transition rather than silence, and drives `rebuildLegs()` below.
    private let pathMonitor = NWPathMonitor()
    private var lastPathSnapshot: PathSnapshot?
    /// What `start()` actually admitted, or what the last rebuild left
    /// admitted - kept for the path monitor's status classification.
    private var admission = LegAdmission.none
    /// Every link the datapath currently has a socket for, keyed by the
    /// `pathID`s `rebuildLegs()` last told it about. NOT the same as
    /// `config.repinned(using:)`'s output: that is what SHOULD exist right
    /// now, this is what the datapath was actually, successfully told -
    /// a link whose `AddLink` failed is left out on purpose, so the next
    /// path event retries it rather than never touching it again.
    private var pinnedLinks: [ClientConfig.Link] = []

    init(config: ClientConfig, packetFlow: NEPacketTunnelFlow) {
        self.config = config
        self.packetFlow = packetFlow
    }

    // MARK: - settings

    /// A released tunnel retains its interface but captures no phone traffic.
    /// With the two-second probe cadence, routes are released within twelve
    /// seconds of startup silence or seventeen seconds after the last reply,
    /// plus the time iOS takes to apply the new settings.
    static func networkSettings(_ config: ClientConfig,
                                state: ClientRouteRecovery.State) -> NEPacketTunnelNetworkSettings {
        let s = NEPacketTunnelNetworkSettings(tunnelRemoteAddress: config.tunnelRemoteAddress)

        let ipv4 = NEIPv4Settings(addresses: [config.tunnelAddress],
                                  subnetMasks: ["255.255.255.255"])
        // ONLY WHAT THE CONFIG ASKS FOR. This used to be an unconditional
        // default route, which on iOS is not merely "capture everything" - it
        // is "capture everything INSTEAD OF Tailscale", because the OS runs one
        // packet tunnel at a time. A phone in client mode with a full tunnel
        // and no tailnet route cannot reach any of the user's own
        // infrastructure.
        ipv4.includedRoutes = state == .capturing ? config.routes.map {
            $0.isDefaultRoute ? NEIPv4Route.default()
                              : NEIPv4Route(destinationAddress: $0.address,
                                            subnetMask: $0.mask)
        } : []
        // The home transport's own address must NOT go through the tunnel, or
        // the datapath's packets to home would be routed into the tunnel that
        // carries them - a loop that presents as total silence.
        //
        // RELEASED excludes EVERYTHING, which covers the home address too: with
        // no included routes and the default route excluded, every packet
        // (the datapath's probes home among them) uses the phone's own
        // network, so the phone keeps internet while the bond is unreachable.
        if state == .released {
            ipv4.excludedRoutes = [NEIPv4Route.default()]
        } else if let excluded = config.homeExcludedRoute {
            ipv4.excludedRoutes = [excluded]
        }
        s.ipv4Settings = ipv4

        // DNS through the tunnel, but ONLY on a full tunnel.
        //
        // On a full tunnel, leaving the local resolver in place would send
        // every lookup out the hotel's wifi in the clear while the traffic
        // itself went home - leaking exactly the thing most worth protecting,
        // and invisibly.
        //
        // On a SPLIT tunnel, claiming every query would be wrong in the other
        // direction: the phone is still using its own network for everything
        // outside the routed ranges, and hijacking its resolver would break
        // captive portals and local discovery for no benefit.
        if state == .capturing && !config.dnsServers.isEmpty {
            let dns = NEDNSSettings(servers: config.dnsServers)
            dns.matchDomains = config.isFullTunnel ? [""] : ["ts.net"]
            s.dnsSettings = dns
        }

        // Room for the datapath header plus the AEAD nonce and tag. Too high
        // and the phone emits packets that fragment or are dropped on the
        // narrowest leg; the loss looks like a flaky carrier rather than an
        // MTU mistake.
        s.mtu = NSNumber(value: config.mtu)
        return s
    }

    // MARK: - lifecycle

    func start() throws {
        #if canImport(Zippie)
        // PIN THE LEGS TO INTERFACES THAT EXIST RIGHT NOW, BEFORE ANYTHING IS
        // ALLOCATED (#48).
        //
        // `Link.device` is a string that was correct when it was written down.
        // iOS does not promise those names: cellular is `pdp_ip0` through
        // `pdp_ipN` depending on how many contexts the modem brought up, and
        // `en0` is wifi only until a USB-C ethernet adapter arrives as `en2`.
        // The Go side turns the name into a socket with `net.InterfaceByName`
        // plus `IP_BOUND_IF`, so a stale name is an `AddLink` error - which
        // this function used to log and carry on past, coming up with a VPN
        // badge and no path home. A leg that cannot be pinned is DROPPED, never
        // carried through unpinned, because an unpinned socket leaves by
        // whichever interface wins the default route and two of those are one
        // path wearing two names.
        let pinned = config.repinned(using: LiveInterfaces.resolved())
        let admission = LegAdmission.admit(pinned.links.map(\.device))
        // THE ZERO CASE WAS SILENT. No legs means every packet the OS hands us
        // goes into a socket that cannot send, which from the phone is
        // indistinguishable from a dead network.
        guard admission.isStartable else { throw ClientTunnelError.noLegs }
        Self.log.log("client legs: \(admission.summary, privacy: .public)")

        var err: NSError?
        guard let client = MobileNewClient(config.datapathJSON, &err) else {
            throw err ?? ClientTunnelError.datapathFailed("unknown")
        }
        // A client that silently fell back to cleartext would look identical
        // from here: same counters, same behaviour, traffic readable on the
        // wire. Refusing to start is the only honest response.
        guard client.sealed() else {
            throw ClientTunnelError.notSealed
        }
        datapath = client

        pinnedLinks = applyLinkAdditions(pinned.links)
        // Reflects what actually attached, not the pre-attempt resolved set -
        // the same thing `rebuildLegs()` keeps in sync from here on, so
        // startup and every later rebuild report `admission` the same way.
        self.admission = LegAdmission.admit(pinnedLinks.map(\.device))
        startPathObservation()
        client.start()

        try openLoopback(port: Int(client.localPort()))
        running = true
        startProbing()
        readFromTunnel()
        #else
        throw ClientTunnelError.datapathMissing
        #endif
    }

    func stop() {
        running = false
        probeTimer?.cancel()
        probeTimer = nil
        pathMonitor.cancel()
        socket?.cancel()
        socket = nil
        #if canImport(Zippie)
        datapath?.stop()
        datapath = nil
        #endif
    }

    private func startProbing() {
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now(), repeating: .seconds(2))
        timer.setEventHandler { [weak self] in self?.probeHome() }
        probeTimer = timer
        timer.resume()
    }

    private func probeHome() {
        guard running else { return }
        #if canImport(Zippie)
        datapath?.sendKeepalives()
        let stats = datapath?.statsJSON() ?? "{}"
        #else
        let stats = "{}"
        #endif
        let desired: ClientRouteRecovery.State
        do {
            desired = try recovery.observe(statsJSON: stats)
        } catch {
            Self.log.error("client reachability stats invalid: \(error.localizedDescription, privacy: .public)")
            return
        }
        if let change = recovery.reportChange() { homeStateChanged?(change) }
        // Otherwise the routes stay, whatever home does.
        guard config.releasesRoutesWhenHomeIsSilent else { return }
        guard desired != appliedRouteState, !applyingRoutes else { return }
        guard let applyRouteState else {
            Self.log.error("client route change has no settings handler")
            return
        }
        applyingRoutes = true
        applyRouteState(desired) { [weak self] error in
            self?.queue.async {
                guard let self else { return }
                self.applyingRoutes = false
                guard self.running else { return }
                if let error {
                    Self.log.error("client route change failed: \(error.localizedDescription, privacy: .public)")
                } else {
                    self.appliedRouteState = desired
                    self.routeStateChanged?(desired)
                    Self.log.log("client routes: \(desired.rawValue, privacy: .public)")
                }
            }
        }
    }

    // MARK: - path observation (#64) and rebuild (#65)

    private func startPathObservation() {
        pathMonitor.pathUpdateHandler = { [weak self] path in
            self?.observed(path)
        }
        // `queue` ON PURPOSE, the same one socket reads already run on: it
        // already serializes every mutation this class makes to
        // `datapath`/`pinnedLinks`/`admission`, and a second, independent
        // queue for the path monitor would be the one place in this file
        // racing everywhere else.
        pathMonitor.start(queue: queue)
    }

    /// Runs on `queue` for every update `NWPathMonitor` delivers, including
    /// the first one - which is why `PathObserver.transitions` and `.status`
    /// both treat a nil previous snapshot as a baseline rather than
    /// manufacturing a transition out of the tunnel simply starting up.
    private func observed(_ path: Network.NWPath) {
        let current = PathSnapshot.from(path)
        let previous = lastPathSnapshot
        let changes = PathObserver.transitions(from: previous, to: current)
        lastPathSnapshot = current
        guard !changes.isEmpty else { return }

        rebuildLegs()

        // Computed AFTER rebuilding, from the `admission` rebuildLegs() just
        // updated - the outcome of the attempt, not the pre-rebuild guess.
        let status = PathObserver.status(previous: previous, current: current, legs: admission)

        // BOUNDED, deliberately: interface name and type, a satisfied bit, and
        // a status word. No address, no route, no byte of user traffic - the
        // same discipline `PathInterfaceSnapshot` enforces by never carrying
        // more than that in the first place.
        Self.log.log("""
            path changed: \(String(describing: changes), privacy: .public) \
            status=\(String(describing: status), privacy: .public) \
            interfaces=\(current.interfaces.map(\.name).joined(separator: ","), privacy: .public)
            """)
    }

    #if canImport(Zippie)
    /// Repins from the CURRENT OS state - not from `PathSnapshot`, which only
    /// proves something changed, not what the datapath should bind to next.
    /// `LiveInterfaces` plus `ClientConfig.repinned(using:)` is the tested
    /// source for that, the same one `start()` used once (#48); this calls
    /// it again on every observed path change instead of only at startup.
    private func rebuildLegs() {
        let resolved = config.repinned(using: LiveInterfaces.resolved())
        let plan = ClientConfig.rebuildPlan(from: pinnedLinks, to: resolved.links)
        guard !plan.isEmpty else { return }

        for pathID in plan.toRemove {
            datapath?.removeLink(pathID)
            Self.log.info("client leg removed: path \(pathID, privacy: .public)")
        }
        let added = applyLinkAdditions(plan.toAdd)

        // Everything currently resolved that was NOT part of this plan's
        // additions was already pinned correctly and needed no Go call -
        // carry it forward untouched. Anything in `plan.toAdd` that failed
        // to attach is simply absent from both `added` and this set, which
        // is what makes the next path event retry it rather than never
        // trying again.
        let addedIDs = Set(plan.toAdd.map(\.pathID))
        let unchanged = resolved.links.filter { !addedIDs.contains($0.pathID) }
        pinnedLinks = unchanged + added
        admission = LegAdmission.admit(pinnedLinks.map(\.device))
    }

    /// Adds every link in `links` to the datapath, logging each outcome, and
    /// returns only the ones that actually attached.
    private func applyLinkAdditions(_ links: [ClientConfig.Link]) -> [ClientConfig.Link] {
        var attached: [ClientConfig.Link] = []
        for link in links {
            do {
                try datapath?.addLink(link.pathID, name: link.name,
                                      device: link.device, remote: config.homeEndpoint,
                                      weight: link.weight)
                Self.log.info("client leg up: \(link.name, privacy: .public) on \(link.device, privacy: .public)")
                attached.append(link)
            } catch {
                // One leg failing is not fatal - a phone with no cellular
                // signal still has wifi - but it must be visible, because a
                // "bond" quietly running on one leg is this project's oldest
                // failure mode. The device name is no longer a suspect here:
                // it was resolved from the live interface list moments ago.
                Self.log.error("client leg \(link.name, privacy: .public) refused: \(error.localizedDescription, privacy: .public)")
            }
        }
        return attached
    }
    #else
    private func rebuildLegs() {}
    private func applyLinkAdditions(_ links: [ClientConfig.Link]) -> [ClientConfig.Link] { [] }
    #endif

    // MARK: - the two directions

    private func openLoopback(port: Int) throws {
        guard let p = NWEndpoint.Port(rawValue: UInt16(port)) else {
            throw ClientTunnelError.datapathFailed("bad local port \(port)")
        }
        let c = NWConnection(host: .ipv4(.loopback), port: p, using: .udp)
        c.stateUpdateHandler = { [weak self, weak c] state in
            switch state {
            case .ready:
                self?.nameTunnelPort(of: c)
            case let .failed(e):
                Self.log.error("loopback failed: \(e.localizedDescription, privacy: .public)")
            default:
                break
            }
        }
        c.start(queue: queue)
        socket = c
        readFromDatapath()
    }

    /// Tells the datapath which local socket is the tunnel's, so it serves no other.
    private func nameTunnelPort(of connection: NWConnection?) {
        guard case let .hostPort(_, port)? = connection?.currentPath?.localEndpoint else {
            Self.log.error("loopback has no local port")
            return
        }
        #if canImport(Zippie)
        datapath?.setTunnelPort(Int(port.rawValue))
        #endif
    }

    /// Phone -> home. Every packet the OS wants to send.
    private func readFromTunnel() {
        packetFlow.readPacketObjects { [weak self] packets in
            guard let self, self.running else { return }
            for packet in packets {
                self.socket?.send(content: packet.data, completion: .idempotent)
            }
            // Re-arm. NEPacketTunnelFlow delivers one batch per call and stops
            // if the caller does not ask again - a missing re-arm is a tunnel
            // that carries exactly one batch and then looks hung.
            self.readFromTunnel()
        }
    }

    /// Home -> phone. Reassembled packets come back over the same loopback
    /// socket the datapath heard from.
    private func readFromDatapath() {
        guard let connection = socket else { return }
        connection.receiveMessage { [weak self, weak connection] data, _, _, error in
            guard let self, let connection, self.running, self.socket === connection else { return }
            ClientDatagramReader.received(data, error: error, deliver: { packet in
                // An incorrect protocol number silently drops the packet.
                let family = (packet[0] >> 4) == 6 ? AF_INET6 : AF_INET
                self.packetFlow.writePackets([packet], withProtocols: [NSNumber(value: family)])
            }, readNext: {
                self.readFromDatapath()
            }, retry: { error in
                Self.log.error("loopback receive: \(error.localizedDescription, privacy: .private)")
                // Bound persistent errors. A stop or replacement invalidates
                // this read even if it happens during the delay.
                self.queue.asyncAfter(deadline: .now() + CellularRelay.receiveAgainAfter) { [weak self] in
                    guard let self, self.running, self.socket === connection,
                          CellularRelay.canStillReceive(connection.state) else { return }
                    self.readFromDatapath()
                }
            })
        }
    }

    func statsJSON() -> String {
        #if canImport(Zippie)
        return datapath?.statsJSON() ?? "{}"
        #else
        return "{}"
        #endif
    }
}

enum ClientTunnelError: LocalizedError {
    case datapathMissing
    case datapathFailed(String)
    case notSealed
    case noLegs

    var errorDescription: String? {
        switch self {
        case .datapathMissing:
            return "This build has no bonding datapath, so client mode cannot run."
        case let .datapathFailed(why):
            return "The datapath would not start: \(why)"
        case .notSealed:
            return "This phone has no pairing key, so its traffic would cross "
                 + "the internet unencrypted. Refusing to start."
        case .noLegs:
            return "None of this phone's configured links is up with an address, "
                 + "so the bond would carry nothing. Refusing to start."
        }
    }
}
