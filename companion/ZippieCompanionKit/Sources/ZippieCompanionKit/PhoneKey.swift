import CryptoKit
import Foundation
import Security

/// The frame key this phone and home agree on. Home's half is `HomePairKey` in
/// `travel/datapath-go/zippie/pairkey.go`, and both are tested against the same
/// value from OpenSSL.
public enum PairKey {
    private static let salt = Data("zippie/pair/v1".utf8)

    /// HKDF-SHA256 over the agreed secret, with the client id and both public
    /// keys (uncompressed points, the phone's first) mixed in.
    public static func derive(secret: Data, clientID: UInt32,
                              phonePublic: Data, homePublic: Data) -> Data {
        var info = withUnsafeBytes(of: clientID.bigEndian) { Data($0) }
        info.append(phonePublic)
        info.append(homePublic)
        let key = HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: secret),
                                         salt: salt, info: info, outputByteCount: 32)
        return key.withUnsafeBytes { Data($0) }
    }
}

/// This phone's own key. The secure hardware made it and never gives it out:
/// what the Keychain stores is a handle that works on this phone alone.
public struct PhoneKey {
    private let key: SecureEnclave.P256.KeyAgreement.PrivateKey

    /// The public half, as home's client list wants it. Not a secret.
    public var publicCode: String { key.publicKey.x963Representation.base64EncodedString() }

    public func frameKey(for access: PrivateAccess) throws -> Data {
        let home = try P256.KeyAgreement.PublicKey(x963Representation: access.homePublicKey)
        let secret = try key.sharedSecretFromKeyAgreement(with: home)
        return PairKey.derive(secret: secret.withUnsafeBytes { Data($0) },
                              clientID: access.clientID,
                              phonePublic: key.publicKey.x963Representation,
                              homePublic: access.homePublicKey)
    }

    public enum Failure: LocalizedError, Equatable {
        case noSecureHardware
        case missing
        case corrupt
        case keychain(OSStatus)

        /// The Keychain is closed until the first unlock after a restart. Any
        /// other failure stays, however long one waits.
        public var endsWithTheFirstUnlock: Bool { self == .keychain(errSecInteractionNotAllowed) }

        public var errorDescription: String? {
            switch self {
            case .keychain(errSecInteractionNotAllowed):
                return "This phone has to be unlocked once after its restart."
            case .noSecureHardware: return "This device cannot keep a key in secure hardware."
            case .missing: return "This phone has no key yet. Open Zippie and add the setup code again."
            case .corrupt: return "This phone's key is damaged. Open Zippie and add the setup code again."
            case let .keychain(status): return "The phone's key could not be read or stored (\(status))."
            }
        }
    }

    // MARK: - the Keychain

    /// Shared with the tunnel through the app group, so the key itself is never
    /// written into the VPN profile. Never synced, never restored elsewhere.
    private static var item: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: "app.zippie.companion.phone-key",
            kSecAttrAccount as String: "pair-v1",
            kSecAttrAccessGroup as String: RelayConfiguration.appGroupIdentifier,
        ]
    }

    /// Reads this phone's key. The tunnel runs behind a locked screen, so the
    /// key is readable from the first unlock after a restart.
    public static func load() throws -> PhoneKey {
        var query = item
        query[kSecReturnData as String] = true
        var found: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &found)
        if status == errSecItemNotFound { throw Failure.missing }
        guard status == errSecSuccess, let handle = found as? Data else {
            throw Failure.keychain(status)
        }
        do {
            return PhoneKey(key: try .init(dataRepresentation: handle))
        } catch {
            // A stored handle that will not open is damaged, or came from
            // other hardware. Waiting never mends it, so it must not speak
            // the unlock tongue, and CryptoKit's raw error must not escape.
            throw Failure.corrupt
        }
    }

    /// The key this phone has, or a new one when it has none. A damaged one is
    /// not remade here: that is the person's own scan alone, `loadOrHeal()`.
    /// Any other failure is reported: a second key would silently undo the
    /// pairing.
    public static func loadOrCreate() throws -> PhoneKey {
        do {
            return try load()
        } catch Failure.missing {
            return try makeNewKey()
        }
    }

    /// The person's own scan or typed code, the only place a key may be remade:
    /// a damaged handle never mends by waiting, so the dead handle is dropped
    /// and a new key made for home to hear. The tunnel calls load(), never
    /// either of these, so nothing remakes a key on its own.
    public static func loadOrHeal() throws -> PhoneKey {
        do {
            return try load()
        } catch Failure.missing {
            return try makeNewKey()
        } catch Failure.corrupt {
            SecItemDelete(item as CFDictionary)
            return try makeNewKey()
        }
    }

    /// A new key for a phone that has none, or whose damaged one was just dropped.
    private static func makeNewKey() throws -> PhoneKey {
        guard SecureEnclave.isAvailable else { throw Failure.noSecureHardware }
        guard let access = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, .privateKeyUsage, nil) else {
            throw Failure.noSecureHardware
        }
        let key = try SecureEnclave.P256.KeyAgreement.PrivateKey(accessControl: access)
        var attributes = item
        attributes[kSecValueData as String] = key.dataRepresentation
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(attributes as CFDictionary, nil)
        guard status == errSecSuccess else { throw Failure.keychain(status) }
        return PhoneKey(key: key)
    }
}
