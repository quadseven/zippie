import Foundation

/// A relay the person starts and stops by hand from the Relay screen.
public protocol ForegroundRelay: Sendable {
    func start() async throws
    func stop() async
}

extension CellularRelay: ForegroundRelay {
    /// The shared foreground poll reads the counters, so no callback is needed.
    public func start() throws {
        try start { _ in }
    }
}

/// Where the hand-started relay lives while it runs, and whether a start or a
/// stop is under way.
@MainActor
public protocol ForegroundRelaySlot: AnyObject {
    associatedtype Relay: ForegroundRelay
    var foregroundChanging: Bool { get set }
    var foregroundRelay: Relay? { get set }
}

@MainActor
public extension ForegroundRelaySlot {
    /// One tap: stops the relay when one runs, else starts the one `makeRelay`
    /// returns, or nothing when it returns nil. Throws when the start failed,
    /// after the relay was stopped and the slot emptied.
    ///
    /// A second tap can arrive at any `await` in here. The slot is reserved
    /// before the first one and released after the last, so that tap returns
    /// without a change. Without the reservation two taps start two relays, and
    /// the first one runs on with nothing left that could stop it.
    func toggleForeground(makeRelay: @MainActor () -> Relay?) async throws {
        guard !foregroundChanging else { return }
        foregroundChanging = true
        defer { foregroundChanging = false }
        if let relay = foregroundRelay {
            await relay.stop()
            foregroundRelay = nil
            return
        }
        guard let relay = makeRelay() else { return }
        foregroundRelay = relay
        do {
            try await relay.start()
        } catch {
            await relay.stop()
            foregroundRelay = nil
            throw error
        }
    }
}
