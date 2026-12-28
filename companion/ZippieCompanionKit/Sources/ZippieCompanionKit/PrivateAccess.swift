import CryptoKit
import Foundation

/// Private pages through this app's own tunnel, while the Tailscale app is off.
///
/// The tunnel carries nothing but the addresses named here, beside the relay or
/// on its own. Home decides what this phone may reach; this only says where home
/// is and what to send there. It holds no secret: the phone's key stays in
/// `PhoneKey`.
///
/// Read from a setup code, a JSON object an administrator hands over:
///
///     {"zippie_private": 1, "client_id": 7, "home_key": "<base64>",
///      "host": "home.example", "port": 51920,
///      "address": "<this phone's address>", "entries": ["<private address>"]}
public struct PrivateAccess: Sendable, Equatable {
    public let clientID: UInt32
    /// Home's public key, an uncompressed P-256 point.
    public let homePublicKey: Data
    public let homeHost: String
    public let homePort: UInt16
    /// This phone's address inside the tunnel. Home accepts no other from it.
    public let tunnelAddress: String
    /// The addresses the private names resolve to, one by one.
    public let entries: [String]

    private struct Code: Codable {
        let zippiePrivate: Int
        let clientId: UInt32
        let homeKey: String
        let host: String
        let port: Int
        let address: String
        let entries: [String]
    }

    static let maxEntries = 8

    /// Nil for anything that is not exactly such a code. Entries must be single
    /// private addresses, so a code cannot pull other traffic into the tunnel.
    public init?(code: String) {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let c = try? decoder.decode(Code.self, from: Data(code.utf8)),
              c.zippiePrivate == 1, c.clientId != 0,
              let key = Data(base64Encoded: c.homeKey),
              (try? P256.KeyAgreement.PublicKey(x963Representation: key)) != nil,
              let port = RelayConfiguration.port(c.port),
              !c.host.isEmpty, !c.host.contains(where: { $0.isWhitespace || $0 == ":" || $0 == "/" }),
              Self.isPrivateIPv4(c.address),
              (1...Self.maxEntries).contains(c.entries.count),
              c.entries.allSatisfy(Self.isPrivateIPv4),
              !c.entries.contains(c.address) else { return nil }
        clientID = c.clientId
        homePublicKey = key
        homeHost = c.host
        homePort = port
        tunnelAddress = c.address
        entries = c.entries
    }

    /// The same code again, for the VPN profile and the settings store.
    public var code: String {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        encoder.outputFormatting = .sortedKeys
        let c = Code(zippiePrivate: 1, clientId: clientID, homeKey: homePublicKey.base64EncodedString(),
                     host: homeHost, port: Int(homePort), address: tunnelAddress, entries: entries)
        // Strings and numbers always encode.
        return (try? encoder.encode(c)).map { String(decoding: $0, as: UTF8.self) } ?? ""
    }

    static let profileKey = "privateAccess"

    /// What the tunnel runs with, once the phone's key has been agreed with home.
    ///
    /// Both of the phone's own links are used. The names say which kind of link
    /// is meant; `ClientConfig.repinned` finds the live one.
    public func clientConfig(frameKey: Data) -> ClientConfig {
        ClientConfig(clientID: clientID,
                     keyHex: frameKey.map { String(format: "%02x", $0) }.joined(),
                     homeHost: homeHost, homePort: homePort,
                     tunnelAddress: tunnelAddress,
                     links: [
                        .init(pathID: 1, name: "wifi", device: "en0", weight: 1),
                        .init(pathID: 2, name: "cellular", device: "pdp_ip0", weight: 1),
                     ],
                     routes: entries.map { .init(address: $0, mask: "255.255.255.255") })
    }

    /// Four plain decimal numbers in a private range or the tailnet's.
    static func isPrivateIPv4(_ text: String) -> Bool {
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        let bytes = parts.compactMap { UInt8($0) }
        guard parts.count == 4, bytes.count == 4,
              bytes.map(String.init).joined(separator: ".") == text else { return false }
        switch (bytes[0], bytes[1]) {
        case (10, _), (172, 16...31), (192, 168), (100, 64...127): return true
        default: return false
        }
    }
}

/// Stored as its code, so what is read back passes the same checks.
extension PrivateAccess: Codable {
    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        guard let access = PrivateAccess(code: try container.decode(String.self)) else {
            throw DecodingError.dataCorruptedError(in: container,
                                                   debugDescription: "not a private pages code")
        }
        self = access
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(code)
    }
}

/// How the private path is doing, for the screen. The tunnel writes it, because
/// nothing else can see it.
public enum PrivateAccessStatus: Equatable {
    /// The tunnel's own process has used the phone's key. Home has not answered.
    case keyWorks
    case connected
    case homeSilent
    case failed(String)

    private static let key = "privateAccessStatus"

    public static func write(_ status: PrivateAccessStatus, to defaults: UserDefaults) {
        switch status {
        case .keyWorks: defaults.set("key", forKey: key)
        case .connected: defaults.set("connected", forKey: key)
        case .homeSilent: defaults.set("silent", forKey: key)
        case let .failed(why): defaults.set("failed:" + why, forKey: key)
        }
    }

    public static func read(from defaults: UserDefaults) -> PrivateAccessStatus? {
        guard let raw = defaults.string(forKey: key) else { return nil }
        switch raw {
        case "key": return .keyWorks
        case "connected": return .connected
        case "silent": return .homeSilent
        default:
            return raw.hasPrefix("failed:") ? .failed(String(raw.dropFirst("failed:".count))) : nil
        }
    }

    public static func clear(from defaults: UserDefaults) { defaults.removeObject(forKey: key) }

    public var sentence: String {
        switch self {
        case .keyWorks: return "This phone's key works in the background. Waiting for home."
        case .connected: return "Home answers this phone."
        case .homeSilent: return "Home does not answer this phone. Private pages may not open."
        case let .failed(why): return "Private pages could not start: \(why)"
        }
    }
}
