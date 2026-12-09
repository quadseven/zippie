import Foundation

/// The public IP of this phone on an interface, the provider name resolved for
/// it, and where the name came from.
public struct ISPIdentity: Sendable, Equatable {
    public let publicIP: String
    public let name: String
    /// "reverse_dns" or "team_cymru".
    public let source: String
}

/// Resolves a display-only ISP name over a named interface, caches positive
/// results by public IP, and refreshes on its own timer.
///
/// DNS runs off the announce path: `ispName` returns the cached value without
/// performing a lookup, so a slow or failed DNS lookup never delays the
/// announce cadence. A lookup failure or an IP change clears the stale name.
public final class ISPIdentityResolver {
    /// The interface to resolve over (for example "pdp_ip0").
    public let interface: String
    public let dns: DNSClient

    private let queue = DispatchQueue(
        label: "app.zippie.companion.ISPIdentityResolver")
    private var cache: [String: ISPIdentity] = [:]
    private var currentIP: String? = nil
    private var refreshTask: Task<Void, Never>? = nil

    /// The latest resolved provider name for the current public IP, or nil.
    /// Reading this never performs DNS: it returns the cached value.
    public var ispName: String? {
        queue.sync {
            guard let ip = currentIP else { return nil }
            return cache[ip]?.name
        }
    }

    /// The source of the current name, or nil.
    public var ispSource: String? {
        queue.sync {
            guard let ip = currentIP else { return nil }
            return cache[ip]?.source
        }
    }

    public init(interface: String, dns: DNSClient? = nil) {
        self.interface = interface
        self.dns = dns ?? DNSClient()
    }

    /// Resolve once and update the cached name. DNS runs off the announce
    /// path; callers read `ispName` without waiting.
    public func refresh() async {
        let cached = queue.sync { cache }
        let outcome = await Self.resolve(interface: interface, dns: dns, cache: cached)
        queue.sync {
            switch outcome {
            case .resolved(let ip, let identity):
                cache[ip] = identity
                currentIP = ip
            case .failed(let ip):
                // A lookup failure clears the stale name for the current IP.
                currentIP = ip
                if let ip { cache.removeValue(forKey: ip) }
            }
        }
    }

    /// Start refreshing on a background timer, independent of the announce
    /// cadence. The first refresh happens immediately.
    public func start(interval: TimeInterval = 300.0) {
        stop()
        refreshTask = Task {
            while !Task.isCancelled {
                await self.refresh()
                do {
                    try await Task.sleep(
                        nanoseconds: UInt64(interval * 1_000_000_000))
                } catch {
                    break
                }
            }
        }
    }

    public func stop() {
        refreshTask?.cancel()
        refreshTask = nil
    }

    // MARK: - resolution

    private enum ResolveOutcome {
        case resolved(ip: String, identity: ISPIdentity)
        case failed(ip: String?)
    }

    private static func resolve(
        interface: String,
        dns: DNSClient,
        cache: [String: ISPIdentity]
    ) async -> ResolveOutcome {
        do {
            let answers = try dns.query(interface: interface, name: "myip.opendns.com", type: .a)
            guard let publicIP = answers.first(where: { isIPv4($0) }) else {
                return .failed(ip: nil)
            }
            // Cache hit: the name for this IP is already known.
            if let cached = cache[publicIP] {
                return .resolved(ip: publicIP, identity: cached)
            }
            // 1. Reverse DNS first.
            if let name = reverseDNSProviderName(
                dns: dns, interface: interface, publicIP: publicIP) {
                return .resolved(
                    ip: publicIP,
                    identity: ISPIdentity(publicIP: publicIP, name: name, source: "reverse_dns"))
            }
            // 2. Team Cymru TXT fallback.
            if let name = teamCymruProviderName(
                dns: dns, interface: interface, publicIP: publicIP) {
                return .resolved(
                    ip: publicIP,
                    identity: ISPIdentity(publicIP: publicIP, name: name, source: "team_cymru"))
            }
            return .failed(ip: publicIP)
        } catch {
            return .failed(ip: nil)
        }
    }

    /// The OpenDNS name that answers with the caller's public IPv4 address.
    private static let publicIPName = "myip.opendns.com"

    /// Reverse DNS (PTR) for `publicIP`, reduced to a provider name.
    private static func reverseDNSProviderName(
        dns: DNSClient, interface: String, publicIP: String
    ) -> String? {
        let reverseName = publicIP.split(separator: ".").reversed().joined(separator: ".")
            + ".in-addr.arpa"
        do {
            let answers = try dns.query(interface: interface, name: reverseName, type: .ptr)
            for answer in answers {
                if let name = providerFromPtr(answer) { return name }
            }
        } catch { return nil }
        return nil
    }

    /// Team Cymru origin ASN lookup followed by the AS-to-provider TXT lookup.
    private static func teamCymruProviderName(
        dns: DNSClient, interface: String, publicIP: String
    ) -> String? {
        let originQuery = publicIP.split(separator: ".").reversed().joined(separator: ".")
            + ".origin.asn.cymru.com"
        do {
            let originAnswers = try dns.query(interface: interface, name: originQuery, type: .txt)
            var queriedAsns: Set<String> = []
            for answer in originAnswers {
                guard let asn = originAsn(answer, expectedIP: publicIP),
                      !queriedAsns.contains(asn) else { continue }
                queriedAsns.insert(asn)
                do {
                    let asnAnswers = try dns.query(
                        interface: interface,
                        name: "AS\(asn).asn.cymru.com", type: .txt)
                    for asnAnswer in asnAnswers {
                        if let name = providerFromCymru(asnAnswer, expectedAsn: asn) {
                            return name
                        }
                    }
                } catch { continue }
            }
        } catch { return nil }
        return nil
    }

    // MARK: - name derivation

    private static let multiLabelSuffixes: Set<String> = [
        "co.uk", "com.au", "co.jp", "co.nz", "co.za", "com.br", "com.mx", "com.sg", "com.tr",
    ]
    private static let genericProviderTokens: Set<String> = [
        "co", "com", "edu", "gov", "net", "org",
    ]
    private static let cymruNullTokens: Set<String> = ["unknown", "n/a", "none"]

    /// Derives a display provider name from a reverse-DNS hostname.
    ///
    /// For `customer.provider.example.com` the provider is `provider`.
    private static func providerFromPtr(_ hostname: String) -> String? {
        let labels = hostname.trimmingCharacters(in: CharacterSet(charactersIn: "."))
            .lowercased().split(separator: ".")
        guard labels.count >= 2 else { return nil }
        let last = labels[labels.count - 1]
        guard last != "arpa" && last != "localhost" && last != "local" else { return nil }
        let suffix = labels[labels.count - 2] + "." + last
        let providerIndex = multiLabelSuffixes.contains(suffix) && labels.count >= 3
            ? labels.count - 3 : labels.count - 2
        var provider = labels[providerIndex]
        if genericProviderTokens.contains(String(provider)) { return nil }
        provider = provider.replacingOccurrences(of: "_", with: "-")
        provider = provider.trimmingCharacters(in: CharacterSet(charactersIn: "-"))
        guard !provider.isEmpty,
            provider.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-") })
        else { return nil }
        return String(provider).capitalized
    }

    /// Splits a Team Cymru TXT record into its pipe-separated fields.
    private static func cymruFields(_ record: String, expectedCount: Int) -> [String]? {
        let fields = record.split(separator: "|").map {
            $0.trimmingCharacters(in: .whitespaces)
                .trimmingCharacters(in: CharacterSet(charactersIn: "\""))
        }
        guard fields.count == expectedCount else { return nil }
        return fields.map(String.init)
    }

    private static func validCymruMetadata(country: String, registry: String,
                                           allocationDate: String) -> Bool {
        guard country.count == 2, country.allSatisfy({ $0.isASCII && $0.isLetter }),
            !registry.isEmpty else { return false }
        return validISODate(allocationDate)
    }

    private static func validISODate(_ s: String) -> Bool {
        let parts = s.split(separator: "-")
        guard parts.count == 3 else { return false }
        guard parts[0].count == 4, parts[1].count == 2, parts[2].count == 2 else { return false }
        return parts.allSatisfy { $0.allSatisfy({ $0.isNumber }) }
    }

    /// The origin ASN for `expectedIP`, or nil when the record does not vouch
    /// for it.
    private static func originAsn(_ record: String, expectedIP: String) -> String? {
        guard let fields = cymruFields(record, 5) else { return nil }
        let asn = fields[0], network = fields[1], country = fields[2]
        let registry = fields[3], allocationDate = fields[4]
        guard asn.allSatisfy({ $0.isNumber }),
            validCymruMetadata(country: country, registry: registry,
                               allocationDate: allocationDate)
        else { return nil }
        guard ipv4InCIDR(expectedIP, network) else { return nil }
        return asn
    }

    /// The provider name from an `AS<asn>.asn.cymru.com` TXT record.
    private static func providerFromCymru(_ record: String, expectedAsn: String) -> String? {
        guard let fields = cymruFields(record, 5) else { return nil }
        let asn = fields[0], country = fields[1], registry = fields[2]
        let allocationDate = fields[3], provider = fields[4]
        guard asn == expectedAsn, asn.allSatisfy({ $0.isNumber }),
            validCymruMetadata(country: country, registry: registry,
                               allocationDate: allocationDate)
        else { return nil }
        let trimmed = provider
        guard !trimmed.isEmpty,
            !cymruNullTokens.contains(trimmed.lowercased()),
            trimmed.count <= 64,
            trimmed.allSatisfy({ $0.isASCII && $0.isPrintable })
        else { return nil }
        return trimmed
    }
}
