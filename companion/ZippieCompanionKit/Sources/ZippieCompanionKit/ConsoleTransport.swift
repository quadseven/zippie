import CryptoKit
import Foundation
import Security

/// The LAN listener can use a self-signed P-256 certificate. Never extend
/// its trust to the tailnet, to redirects, or to other URLSession users.
public enum ConsoleTransport {
    public static func data(for request: URLRequest, session: URLSession = .shared) async throws -> (Data, URLResponse) {
        guard let store = UserDefaults(suiteName: RelayConfiguration.appGroupIdentifier) else {
            throw URLError(.cannotReadFromFile)
        }
        let settings = ConsoleSettings(store: store)
        guard let url = request.url, let host = url.host,
              let local = settings.candidates.first(where: { $0.isLocal }),
              let endpoint = URL(string: local.url), host == endpoint.host,
              (url.port ?? 443) == endpoint.port, !settings.pin.isEmpty else {
            return try await session.data(for: request)
        }
        let pin = settings.pin
        guard url.scheme == "https", ConsoleSettings.validPin(pin) else {
            throw URLError(.serverCertificateUntrusted)
        }
        let delegate = ConsoleTrust(host: host, pin: pin)
        let pinned = URLSession(configuration: .ephemeral, delegate: delegate, delegateQueue: nil)
        defer { pinned.finishTasksAndInvalidate() }
        return try await pinned.data(for: request)
    }
}

private final class ConsoleTrust: NSObject, URLSessionTaskDelegate {
    let host: String
    let pin: String

    init(host: String, pin: String) {
        self.host = host
        self.pin = pin
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        guard space.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              space.host.caseInsensitiveCompare(host) == .orderedSame,
              let trust = space.serverTrust,
              let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
              let leaf = chain.first, let key = SecCertificateCopyKey(leaf),
              let point = SecKeyCopyExternalRepresentation(key, nil) as Data?,
              let publicKey = try? P256.Signing.PublicKey(x963Representation: point),
              Data(SHA256.hash(data: publicKey.derRepresentation)).base64EncodedString() == pin,
              SecTrustSetPolicies(trust, SecPolicyCreateSSL(true, host as CFString)) == errSecSuccess,
              SecTrustSetAnchorCertificates(trust, [leaf] as CFArray) == errSecSuccess,
              SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess,
              SecTrustEvaluateWithError(trust, nil) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}
