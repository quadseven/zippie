import Foundation

/// Route policy for a client whose home datapath stops answering probes.
public struct ClientRouteRecovery {
    private struct Snapshot: Decodable {
        struct Path: Decodable {
            let rxAge: Double?
            let rtt: Double?

            enum CodingKeys: String, CodingKey {
                case rxAge = "rx_age_s"
                case rtt = "rtt_ms"
            }
        }

        let paths: [String: Path]
    }

    public enum State: String, Equatable {
        case capturing
        case released
    }

    /// Probes run every two seconds. Five consecutive seconds without a fresh
    /// answer starts the outage; ten seconds of outage releases the routes.
    public static let unreachableInterval: TimeInterval = 10
    public static let freshReplyAge: TimeInterval = 5

    public private(set) var state: State = .capturing
    private var unreachableSince: TimeInterval?
    private var homeAnswers = false
    private var lastReport: State?

    public init() {}

    public var shouldCapture: Bool { state == .capturing }

    @discardableResult
    public mutating func observe(statsJSON: String,
                                 uptime now: TimeInterval = ProcessInfo.processInfo.systemUptime) throws -> State {
        let snapshot = try JSONDecoder().decode(Snapshot.self, from: Data(statsJSON.utf8))
        // `rx_age_s` alone cannot say that home answers: a new leg starts with a
        // fresh one. A round trip exists only after an answer on that leg.
        homeAnswers = snapshot.paths.values.contains {
            guard let age = $0.rxAge, $0.rtt != nil else { return false }
            return age >= 0 && age <= Self.freshReplyAge
        }
        if snapshot.paths.values.contains(where: {
            guard let age = $0.rxAge else { return false }
            return age >= 0 && age <= Self.freshReplyAge
        }) {
            unreachableSince = nil
            state = .capturing
            return state
        }
        if let since = unreachableSince {
            if now - since >= Self.unreachableInterval {
                state = .released
            }
        } else {
            unreachableSince = now
        }
        return state
    }

    /// What the last observation changed for a person: home answers, or it has
    /// been silent for the whole interval. Nil when nothing did, and while a leg
    /// is too new to tell.
    public mutating func reportChange() -> State? {
        let now: State? = homeAnswers ? .capturing : (state == .released ? .released : nil)
        guard let now, now != lastReport else { return nil }
        lastReport = now
        return now
    }
}

/// The provider is the only writer; the app reads this on its existing tick.
public enum ClientProtectionStore {
    private static let key = "clientProtectionReleased"

    public static func write(_ state: ClientRouteRecovery.State, to defaults: UserDefaults) {
        defaults.set(state == .released, forKey: key)
    }

    public static func isReleased(from defaults: UserDefaults) -> Bool {
        defaults.bool(forKey: key)
    }

    public static func clear(from defaults: UserDefaults) {
        defaults.removeObject(forKey: key)
    }
}
