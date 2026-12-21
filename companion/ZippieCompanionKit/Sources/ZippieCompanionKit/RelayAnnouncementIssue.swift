/// The reason a working static relay cannot register a dynamic leg.
/// Only fixed messages cross the log and presentation boundaries.
public enum RelayAnnouncementIssue: Sendable, Equatable {
    case missingToken, missingConsole, missingIdentity, missingPort

    public var headline: String {
        switch self {
        case .missingToken: return "Not announcing: no token"
        case .missingConsole: return "Not announcing: no router console"
        case .missingIdentity: return "Not announcing: no phone identity"
        case .missingPort: return "Not announcing: no listen port"
        }
    }

    public var detail: String {
        switch self {
        case .missingToken:
            return "Stop relaying. In Pair this phone, paste the router write token and tap Pair and start. "
                + "If the token is already stored, restart the relay to use it."
        case .missingConsole:
            return "Stop relaying and check the router console address. Scan the router QR code or enter the settings by hand, then start again."
        case .missingIdentity:
            return "Stop and restart the relay. If this persists, check that the app and tunnel share the same app group."
        case .missingPort:
            return "Stop relaying, enter the phone’s listen port and start again."
        }
    }
}
