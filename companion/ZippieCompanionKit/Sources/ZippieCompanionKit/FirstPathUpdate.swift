import Foundation

/// A path monitor is a stream. The request for the current network needs only
/// the first result. The lock covers the flag, never the caller's continuation.
public final class FirstPathUpdate: @unchecked Sendable {
    private let lock = NSLock()
    private var answered = false

    public init() {}

    public func take() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard !answered else { return false }
        answered = true
        return true
    }
}
