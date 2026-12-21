import Foundation

/// Both the Relay form and the polling loop use the app group defaults.
/// Revalidate on read because older versions stored unchecked strings.
public struct ConsoleSettings {
    public struct Candidate: Sendable, Equatable {
        public let url: String
        public let isLocal: Bool
    }

    private let store: UserDefaults

    public init(store: UserDefaults) {
        self.store = store
    }

    // Parse literals without resolving a name. In particular, a prefix such
    // as "fd" alone cannot establish that a URL authority is a private IPv6 IP.
    static func isPrivateHostLiteral(_ host: String) -> Bool {
        let h = host.lowercased()
        if h == "localhost" { return true }
        var v4 = in_addr()
        if inet_pton(AF_INET, h, &v4) == 1 {
            let ip = UInt32(bigEndian: v4.s_addr)
            return [10, 127].contains(ip >> 24) || ip >> 20 == 0xac1 ||
                ip >> 16 == 0xc0a8 || ip >> 16 == 0xa9fe
        }
        let literal = h.hasPrefix("[") && h.hasSuffix("]") ? String(h.dropFirst().dropLast()) : h
        var v6 = in6_addr()
        guard inet_pton(AF_INET6, literal, &v6) == 1 else { return false }
        return withUnsafeBytes(of: v6) { bytes in
            bytes[0] & 0xfe == 0xfc ||
                (bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80) ||
                (bytes.dropLast().allSatisfy { $0 == 0 } && bytes[15] == 1)
        }
    }

    static func validLANHost(_ value: String?) -> String? {
        guard let raw = value?.trimmingCharacters(in: .whitespacesAndNewlines),
              let parts = URLComponents(string: "https://" + raw),
              let host = parts.host, isPrivateHostLiteral(host),
              parts.user == nil, parts.password == nil, parts.path.isEmpty,
              parts.query == nil, parts.fragment == nil,
              let port = parts.port, (1...65535).contains(port),
              parts.url != nil else { return nil }
        return raw
    }

    public var lanHost: String {
        get { Self.validLANHost(store.string(forKey: "consoleLANHost")) ?? "" }
        nonmutating set {
            if let host = Self.validLANHost(newValue) {
                store.set(host, forKey: "consoleLANHost")
            } else if newValue.isEmpty {
                store.removeObject(forKey: "consoleLANHost")
            }
        }
    }

    public static func validRemoteURL(_ value: String?) -> String? {
        guard let raw = value?.trimmingCharacters(in: .whitespacesAndNewlines),
              let parts = URLComponents(string: raw),
              parts.scheme?.lowercased() == "https", parts.host?.isEmpty == false,
              parts.user == nil, parts.password == nil, parts.url != nil,
              (1...65535).contains(parts.port ?? 443) else { return nil }
        return raw
    }

    public var remoteURL: String {
        get { Self.validRemoteURL(store.string(forKey: "consoleURL")) ?? "" }
        nonmutating set {
            if let url = Self.validRemoteURL(newValue) {
                store.set(url, forKey: "consoleURL")
            } else if newValue.isEmpty {
                store.removeObject(forKey: "consoleURL")
            }
        }
    }

    /// Only the LAN response can establish proximity to the router.
    public var candidates: [Candidate] {
        var result: [Candidate] = []
        let host = lanHost
        if !host.isEmpty {
            result.append(Candidate(url: "https://\(host)/api/status", isLocal: true))
        }
        let remote = remoteURL
        if !remote.isEmpty, remote != result.first?.url {
            result.append(Candidate(url: remote, isLocal: false))
        }
        return result
    }

    public static func validPin(_ value: String) -> Bool {
        guard let bytes = Data(base64Encoded: value), bytes.count == 32 else { return false }
        return bytes.base64EncodedString() == value
    }

    public var pin: String {
        get { store.string(forKey: "consoleSpkiSha256") ?? "" }
        nonmutating set { store.set(newValue, forKey: "consoleSpkiSha256") }
    }

    /// A scan fills the form for review. It cannot install a write token.
    public struct Bootstrap: Decodable {
        private let version: Int
        public let consoleLanHost: String
        public let consoleUrl: String?
        public let consoleSpkiSha256: String
        public let homeHost: String
        public let homePort: UInt16
        public let listenPort: UInt16
        public let routerSSIDs: [String]?

        public init?(_ payload: String) {
            guard let decoded = try? JSONDecoder().decode(Self.self, from: Data(payload.utf8)),
                  decoded.version == 1, decoded.homePort > 0, decoded.listenPort > 0,
                  !decoded.homeHost.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  ConsoleSettings.validLANHost(decoded.consoleLanHost) != nil,
                  ConsoleSettings.validPin(decoded.consoleSpkiSha256),
                  (decoded.consoleUrl ?? "").isEmpty || ConsoleSettings.validRemoteURL(decoded.consoleUrl) != nil
            else { return nil }
            self = decoded
        }

        /// An older code can retain the reviewed names for the same router.
        /// A different router needs its own scope, and an explicit empty list
        /// clears the scope even when the router is unchanged.
        public func rejoinNetworks(existing: [String], sameRouter: Bool) -> [String] {
            RelayConfiguration.normalizedRouterSSIDs(routerSSIDs ?? (sameRouter ? existing : []))
        }
    }
}
