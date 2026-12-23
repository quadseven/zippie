import Foundation
import NetworkExtension

/// Why this phone's relay is not running, in the fixed words of the shared
/// leg-report vocabulary (docs/leg-report/schema.json).
///
/// ONLY REASONS THAT CAN BE SENT. A report needs the console and its write
/// token, over the phone's local network. A phone that is not paired, or that
/// is refused local network access, can reach neither, so it cannot say so and
/// has no word here. The router's own port check covers those phones.
public enum RelayStopReason: String, Sendable, Equatable, CaseIterable {
    case stoppedByOwner = "stopped_by_owner"
    case otherVPNActive = "other_vpn_active"
    case wifiChanged = "wifi_changed"
    case configurationChanged = "configuration_changed"
    case relayFailed = "relay_failed"
    case stoppedBySystem = "stopped_by_system"

    /// The system's reason for stopping the extension, as one of our words.
    public init(_ reason: NEProviderStopReason) {
        switch reason {
        case .userInitiated:
            self = .stoppedByOwner
        // Enabling another VPN disables this one, and the system then says
        // that the configuration was disabled.
        case .superceded, .configurationDisabled:
            self = .otherVPNActive
        case .noNetworkAvailable, .unrecoverableNetworkChange:
            self = .wifiChanged
        case .configurationFailed, .configurationRemoved:
            self = .configurationChanged
        case .providerFailed, .connectionFailed, .authenticationCanceled:
            self = .relayFailed
        default:
            // Sleep, an app update, a user switch, and whatever a later
            // release adds.
            self = .stoppedBySystem
        }
    }
}

extension LegReport {
    /// What a relay says on its goodbye. Never sent on an announce.
    public static func stopped(_ why: RelayStopReason) -> LegReport {
        .init(state: "stopped", reason: why.rawValue)
    }
}

/// What the app does when it finds itself at the router and the relay down.
public enum RelayStart: Sendable, Equatable {
    case start
    /// It cannot or must not start the relay, and tells the router why.
    case report(RelayStopReason)
    case nothing

    /// The floor between two tries. The console is asked every few seconds
    /// while the app is open, and a relay that will not start should not be
    /// started, or reported, each time.
    public static let retryInterval: TimeInterval = 5 * 60

    /// - Parameter atRouter: the console answered on its LAN address, over the
    ///   app's trusted connection.
    public static func decide(installed: Bool, running: Bool, atRouter: Bool,
                              ownerStopped: Bool, otherVPNActive: Bool,
                              lastTriedAt: Date?, now: Date = Date()) -> RelayStart {
        guard installed, !running, atRouter else { return .nothing }
        if let lastTriedAt {
            let since = now.timeIntervalSince(lastTriedAt)
            // A clock that went back must not hold this off for good.
            if since >= 0, since < retryInterval { return .nothing }
        }
        if ownerStopped { return .report(.stoppedByOwner) }
        if otherVPNActive { return .report(.otherVPNActive) }
        return .start
    }

    /// Whether a relay that was asked to start comes up within `limit`.
    ///
    /// - Returns: nil when the waiting itself was cancelled, as the system does
    ///   to a background refresh that runs out of time. That says nothing about
    ///   the relay. A cancelled sleep returns at once, so going on would ask
    ///   without a pause until the limit.
    @MainActor
    public static func comesUp(within limit: TimeInterval = 15, askingEvery pause: TimeInterval = 0.5,
                               isUp: @MainActor () -> Bool) async -> Bool? {
        let deadline = Date().addingTimeInterval(limit)
        while !isUp() {
            guard Date() < deadline else { return false }
            do {
                try await Task.sleep(nanoseconds: UInt64(pause * 1_000_000_000))
            } catch {
                return nil
            }
        }
        return true
    }
}
