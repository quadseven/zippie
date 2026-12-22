import Foundation
import NetworkExtension

/// The owner pressed Stop, in the app or in the system settings.
///
/// STORED, BECAUSE IT CANNOT BE WORKED OUT LATER (#691). A stopped relay and
/// one that lost its rules leave the same profile behind: installed and not
/// armed. The app repairs the second and must leave the first alone.
public enum RelayOwnerStop {
    static let key = "relayStoppedByOwner"

    public static func record(to defaults: UserDefaults) { defaults.set(true, forKey: key) }
    public static func clear(from defaults: UserDefaults) { defaults.removeObject(forKey: key) }
    public static func isRecorded(in defaults: UserDefaults) -> Bool { defaults.bool(forKey: key) }
}

/// Whether the app should repair its saved VPN profile, and with what.
///
/// The system keeps the rules it was last given. A new build, another VPN or a
/// lost setting leaves a profile that cannot start the relay, and nothing but
/// the app can put that right.
public enum RelayRearm {
    case leave(LeaveReason)
    case rearm(TunnelProfile, Fault)

    public enum LeaveReason: String, Sendable, Equatable {
        case notInstalled
        case stoppedByOwner
        /// Before the first unlock after a restart, the shared store reads as
        /// empty. An owner's Stop would read as absent too.
        case settingsUnreadable
        case notARelay
        /// Enabling this profile switches the other VPN off. A person who taps
        /// Start has chosen that. A background repair has not.
        case otherVPNActive
        case nothingToArm
        case current
    }

    public enum Fault: String, Sendable, Equatable {
        case disabled, notArmed, outdatedRules
    }

    /// The name of the outcome, for the log.
    public var name: String {
        switch self {
        case let .leave(why): return "left alone: \(why.rawValue)"
        case let .rearm(_, fault): return "repairing: \(fault.rawValue)"
        }
    }

    public static func decide(manager: NETunnelProviderManager?,
                              defaults: UserDefaults?,
                              otherVPNActive: Bool) -> RelayRearm {
        guard let manager else { return .leave(.notInstalled) }
        guard let defaults, RelayConfiguration.stored(in: defaults) != nil else {
            return .leave(.settingsUnreadable)
        }
        if RelayOwnerStop.isRecorded(in: defaults) { return .leave(.stoppedByOwner) }

        // THE SAVED PROFILE IS THE BASE, not the settings form. It carries the
        // token and the leg name, and a locked phone cannot read the Keychain
        // to replace them.
        let proto = manager.protocolConfiguration as? NETunnelProviderProtocol
        guard case .contribute(var config, _) = TunnelPlan.installed(
            providerConfiguration: proto?.providerConfiguration, appGroupRelay: nil) else {
            return .leave(.notARelay)
        }
        let console = ConsoleSettings(store: defaults)
        if !console.lanHost.isEmpty {
            config.consoleHost = console.lanHost
            config.consolePinned = !console.pin.isEmpty
        }

        guard let profile = TunnelProfile(plan: .contribute(config, why: .noProximityEvidenceYet)),
              profile.onDemandRules != nil else { return .leave(.nothingToArm) }

        if !manager.isEnabled {
            return otherVPNActive ? .leave(.otherVPNActive) : .rearm(profile, .disabled)
        }
        if !manager.isOnDemandEnabled { return .rearm(profile, .notArmed) }
        if !profile.rulesMatch(manager) { return .rearm(profile, .outdatedRules) }
        return .leave(.current)
    }
}

/// Whether some other app's VPN is carrying this phone's traffic.
///
/// Asked only while this app's own profile is disabled, so a tunnel interface
/// with an address is never this app's. The system keeps tunnel interfaces of
/// its own up, with no IPv4 address. A VPN that uses only IPv6 is not seen.
public enum OtherVPN {
    public static func isActive(_ interfaces: [InterfaceSnapshot]) -> Bool {
        interfaces.contains { interface in
            interface.isUp && interface.hasIPv4
                && ["utun", "ipsec", "ppp"].contains { interface.name.hasPrefix($0) }
        }
    }
}

/// The background refresh that runs the repair with nobody holding the phone.
///
/// OPPORTUNISTIC. The system decides when it runs, and never runs it after a
/// force-quit. It shortens the wait after an update and guarantees nothing.
public enum RelayRefresh {
    /// Info.plist lists the same identifier, built from the bundle id so a
    /// self-built app with its own prefix is permitted too.
    public static let suffix = "relay-refresh"
    public static let interval: TimeInterval = 60 * 60

    public static func identifier(
        bundleIdentifier: String? = Bundle.main.bundleIdentifier
    ) -> String {
        "\(bundleIdentifier ?? "app.zippie.companion").\(suffix)"
    }
}
