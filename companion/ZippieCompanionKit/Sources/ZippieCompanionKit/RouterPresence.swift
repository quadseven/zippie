import Foundation

/// Whether the router is still here, for a relay that nothing else would stop.
///
/// WHY THE RELAY HAS TO ASK (#691). With a wifi name saved, the system stops
/// the tunnel on any other wifi. With no name there is no Disconnect rule,
/// because one would also stop the relay on the router's own network each time
/// the console probe failed. So the relay ends itself when the router has been
/// gone for a while, or it would hold a cellular socket open on somebody
/// else's wifi all day.
///
/// ONLY THE TRUSTED CONNECTION COUNTS. The probe that started the relay is
/// plain HTTP and any device can answer it. This asks over `ConsoleTransport`,
/// which accepts only the pinned certificate, or a publicly trusted one when
/// there is no pin.
///
/// CHECKS ARE COUNTED, NOT CLOCK TIME. A phone sleeps, and its clock moves. On
/// waking, "ten minutes since the last answer" is true of a phone that never
/// left the router's network. Ten checks that ran and failed are not.
public actor RouterPresence {
    public static let checkInterval: TimeInterval = 60
    /// Ten minutes of checks. Long enough to outlast a restart of the router's
    /// agent, because the system may not probe again until the network changes.
    public static let missesBeforeEnding = 10

    private var misses = 0
    private var answeredLastCheck = false

    public init() {}

    /// Record one check. True when the relay should end.
    public func record(answered: Bool) -> Bool {
        answeredLastCheck = answered
        misses = answered ? 0 : misses + 1
        return misses >= Self.missesBeforeEnding
    }

    /// Whether an on-demand rule would bring this tunnel back if it were
    /// cancelled now. A saved name matches by itself. The console probe
    /// matches only while the console answers.
    public func wouldReconnect(_ config: RelayConfiguration) -> Bool {
        OnDemandPolicy(routerSSIDs: config.routerSSIDs).isEnabled || answeredLastCheck
    }

    /// False when the system's own rules already stop this relay, and when
    /// there is no console to ask.
    public static func applies(to config: RelayConfiguration) -> Bool {
        !OnDemandPolicy(routerSSIDs: config.routerSSIDs).isEnabled
            && TunnelProfile.consoleProbeURL(config.consoleHost) != nil
    }

    /// One check. ANY reply counts, because a status code of any kind arrives
    /// only after the certificate was accepted.
    public static func consoleAnswers(_ consoleHost: String,
                                      session: URLSession = .shared) async -> Bool {
        guard let url = TunnelProfile.consoleProbeURL(consoleHost) else { return false }
        var request = URLRequest(url: url)
        request.timeoutInterval = 4
        request.cachePolicy = .reloadIgnoringLocalCacheData
        do {
            _ = try await ConsoleTransport.data(for: request, session: session)
            return true
        } catch {
            // Every failure is the same answer here: the router was not
            // reached. The caller logs the outcome.
            return false
        }
    }
}
