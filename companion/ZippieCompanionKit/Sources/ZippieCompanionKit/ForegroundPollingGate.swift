import Foundation

/// Tracks whether the companion UI is in the foreground (`.active`) and emits
/// edge transitions so callers pause polling and peer discovery when leaving
/// the foreground and resume with an immediate refresh on return.
public struct ForegroundPollingGate: Sendable {
    public enum Transition: Equatable, Sendable {
        case resume
        case pause
        case unchanged
    }

    public private(set) var isActive: Bool = false

    public init() {}

    public mutating func transition(isActive next: Bool) -> Transition {
        guard next != isActive else { return .unchanged }
        isActive = next
        return next ? .resume : .pause
    }
}

/// Caches the local LAN IPv4 lookup (`getifaddrs`) so 1 Hz UI rebuilds reuse
/// the last addresses and only re-enumerate network interfaces on the slower
/// console poll cadence or when invalidated by a network path change.
public struct LocalAddressCache: Sendable {
    public let refreshInterval: TimeInterval
    public private(set) var cachedIPv4s: [String] = []
    private var lastRefreshedAt: Date?

    public init(refreshInterval: TimeInterval = 5) {
        self.refreshInterval = refreshInterval
    }

    public mutating func current(at now: Date, resolve: () -> [String]) -> [String] {
        if let last = lastRefreshedAt {
            let elapsed = now.timeIntervalSince(last)
            if elapsed >= 0, elapsed < refreshInterval {
                return cachedIPv4s
            }
        }
        cachedIPv4s = resolve()
        lastRefreshedAt = now
        return cachedIPv4s
    }

    public mutating func invalidate() {
        lastRefreshedAt = nil
    }
}
