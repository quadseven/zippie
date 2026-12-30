import Foundation

/// Whether the contributor tunnel should start itself, and where.
///
/// THE GAP THIS CLOSES. Phase 2 shipped with on-demand off, so a jetsammed
/// extension stayed dead until someone opened the app - "background" without
/// "resilient". Turning it on unconditionally is worse: the tunnel would run
/// all day far from the router, holding a cellular socket open for a bond that
/// cannot hear it, spending battery and metered data on nothing.
///
/// So a saved name scopes the rule. On that wifi the tunnel starts itself;
/// everywhere else it stays down. With no name saved, `TunnelProfile` asks the
/// router's console instead, and `RouterPresence` ends the relay away from it.
/// That is also the contribute/client mode boundary from ADR 0022, which is not
/// a coincidence - the same fact (are we on the router's network?) decides both.
///
/// Kept as plain data in the shared package rather than built inline in the
/// app so it can be unit tested: a rule that silently never matches is
/// indistinguishable from on-demand being off.
///
/// THIS USED TO SAY the NetworkExtension types that consume it "cannot be
/// constructed off-device", which is why the rules themselves were assembled in
/// `TunnelController` where nothing could test them. MEASURED 2026-08-10 on
/// macOS 26 / Swift 6.3: `NEOnDemandRuleConnect`, `NEOnDemandRuleDisconnect`,
/// `NETunnelProviderProtocol` and `NETunnelProviderManager` all construct and
/// mutate under a plain `swift test`. Only the preference load and save need a
/// device. `TunnelProfile` builds the real rules from this policy and
/// `TunnelProfileTests` asserts on them.
///
/// THE PHASE-2 RISK: LOCAL-NETWORK PERMISSION UNKNOWN
/// If the contributor tunnel is started automatically by `NEOnDemandRuleConnect`
/// while the local-network permission is unknown (for example, on a fresh
/// install before the user has ever launched the containing app to trigger the
/// prompt), iOS suppresses permission dialogs in app extensions. The extension
/// cannot prompt the user for `NSLocalNetworkUsageDescription`. Consequently,
/// the UDP listener on Wi-Fi cannot receive frames from the travel router (or
/// fails to bind), leaving the relay deaf until the user opens the containing
/// app in the foreground to approve the grant. Once granted, subsequent
/// on-demand restarts in the background function normally.
public struct OnDemandPolicy: Sendable, Equatable {
    /// Every SSID broadcast by the router. Empty means "no rule".
    public let routerSSIDs: [String]

    public init(routerSSID: String) {
        self.init(routerSSIDs: [routerSSID])
    }

    public init(routerSSIDs: [String]) {
        self.routerSSIDs = RelayConfiguration.normalizedRouterSSIDs(routerSSIDs)
    }

    /// On-demand is only safe once we know WHICH network to scope it to.
    ///
    /// With no SSID the honest choice is to leave the tunnel manual. The
    /// alternative - a rule that matches everything - is the unconditional
    /// behaviour this exists to avoid, and it would arrive silently as a
    /// side effect of an empty settings field.
    public var isEnabled: Bool { !routerSSIDs.isEmpty }

    public var connectSSIDs: [String] { routerSSIDs }

    /// True when the phone is on a network where the tunnel should be running.
    /// Used for the UI's "why is this not connected?" answer, which is
    /// otherwise the hardest question the app has to answer.
    public func shouldRun(onSSID current: String?) -> Bool {
        guard isEnabled, let current, !current.isEmpty else { return false }
        return routerSSIDs.contains(current)
    }

    /// A human-readable reason, because "disconnected" with no explanation is
    /// what sends someone to the logs.
    ///
    /// NO NAME DOES NOT MEAN NO WIFI. The app has no entitlement to read the
    /// current name, so nil is what a phone on the router's own wifi reports.
    ///
    /// - Parameter asksConsole: whether a console address is set, so the
    ///   relay can also start wherever that console answers.
    public func explain(currentSSID: String?, asksConsole: Bool) -> String {
        guard isEnabled else {
            return asksConsole
                ? "The relay starts by itself where the router's console answers. Wifi names are optional."
                : "Set the router's wifi names to let the tunnel start itself."
        }
        let expected = routerSSIDs.joined(separator: " or ")
        let elsewhere = asksConsole ? ", and where the router's console answers" : ""
        guard let ssid = currentSSID, !ssid.isEmpty else {
            return "The relay starts by itself on \(expected)\(elsewhere). "
                 + "The app cannot read which wifi this phone is on."
        }
        if routerSSIDs.contains(ssid) { return "On \(ssid) - contributing." }
        return asksConsole
            ? "On \(ssid), not \(expected). The relay runs here only if the router's console answers."
            : "On \(ssid), not \(expected) - the tunnel stays down here."
    }
}
