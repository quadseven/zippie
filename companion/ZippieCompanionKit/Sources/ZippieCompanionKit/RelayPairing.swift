import Foundation

/// The only saved values a setup code may propose. The credential is always
/// supplied separately and is never a property of the form.
public struct RelayPairing {
    private let host: String
    private let pin: String
    private let remote: String

    public init(host: String, pin: String, remote: String) {
        self.host = host.trimmingCharacters(in: .whitespacesAndNewlines)
        self.pin = pin.trimmingCharacters(in: .whitespacesAndNewlines)
        self.remote = remote.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    public func needsToken(saved: ConsoleSettings, hasToken: Bool) -> Bool {
        !hasToken || host.isEmpty || saved.lanHost != host || saved.pin != pin
            || saved.remoteURL != remote
    }

    public enum Failure: LocalizedError {
        case invalidHost, invalidPin, invalidRemote, missingToken, storage

        public var errorDescription: String? {
            switch self {
            case .invalidHost: return "Enter the router’s private address and HTTPS port."
            case .invalidPin: return "Check the LAN pin against your router’s setup record."
            case .invalidRemote: return "Enter an HTTPS status URL or leave it blank."
            case .missingToken: return "Paste the write token for this router."
            case .storage: return "The write token could not be stored on this phone. Try again."
            }
        }
    }

    /// The tunnel reads both stores when it creates the profile.
    public func confirm(saved: ConsoleSettings, entry: String, hasToken: Bool,
                        saveToken: (String) -> Bool, start: () -> Void) throws {
        guard ConsoleSettings.validLANHost(host) != nil else { throw Failure.invalidHost }
        guard pin.isEmpty || ConsoleSettings.validPin(pin) else { throw Failure.invalidPin }
        guard remote.isEmpty || ConsoleSettings.validRemoteURL(remote) != nil else {
            throw Failure.invalidRemote
        }
        let token = entry.trimmingCharacters(in: .whitespacesAndNewlines)
        if token.isEmpty {
            guard !needsToken(saved: saved, hasToken: hasToken) else { throw Failure.missingToken }
        } else {
            guard saveToken(token) else { throw Failure.storage }
        }
        saved.pin = pin
        saved.lanHost = host
        saved.remoteURL = remote
        start()
    }
}
