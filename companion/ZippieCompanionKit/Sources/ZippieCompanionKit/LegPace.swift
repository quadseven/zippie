import Foundation

/// How fast the relay's heartbeat runs: every 2 seconds in use, every 10 when
/// the leg is idle (#911).
///
/// IDLE IS A VOLUME, NOT SILENCE. A leg is never silent: the router asks every
/// leg twice a second and checks delivery every 15 seconds, about 16 KB a
/// minute at rest. So a leg is idle when fewer than `idleBelowBytes` went
/// through it in the last `window`, both directions together. A call is far
/// above that.
///
/// The same numbers as `LegPace` in the Android app. The rule is written in the
/// ticket. Pure: it takes a clock reading and a count, and starts nothing.
public struct LegPace: Sendable {
    public static let window: TimeInterval = 60
    public static let idleBelowBytes = 64 * 1024
    public static let idleBeat: TimeInterval = 10
    /// How long a leg that came back into use stays at the fast beat. Without
    /// it, traffic around the limit would switch the pace every minute.
    public static let busyHold: TimeInterval = 300

    private var samples: [(at: TimeInterval, bytes: Int)] = []
    private var notBefore: TimeInterval?

    public private(set) var isIdle = false
    /// The running total that ends the slow beat. Nil at the fast one.
    public private(set) var busyAtBytes: Int?

    public init() {}

    /// The pause until the next beat, and what the report says about itself.
    public var every: TimeInterval { isIdle ? Self.idleBeat : RelayStatus.heartbeatInterval }

    /// One beat: `totalBytes` is the relay's running count at `now`, on a clock
    /// that keeps running while the phone sleeps.
    ///
    /// A relay is not idle before it has been watched for a whole window.
    public mutating func beat(at now: TimeInterval, totalBytes: Int) {
        if let last = samples.last, now < last.at || totalBytes < last.bytes {
            samples.removeAll()
            notBefore = nil
        }
        samples.append((at: now, bytes: totalBytes))
        // The first sample is the newest one that is at least a window old.
        while samples.count > 1, now - samples[1].at >= Self.window { samples.removeFirst() }
        let from = samples[0]
        let quiet = totalBytes - from.bytes < Self.idleBelowBytes
        if isIdle, !quiet { notBefore = now + Self.busyHold }
        isIdle = quiet && now - from.at >= Self.window && now >= (notBefore ?? now)
        busyAtBytes = isIdle ? from.bytes + Self.idleBelowBytes : nil
    }
}

extension CellularRelay {
    /// The pause between two beats. It ends early when the relay's count
    /// reaches `busyAtBytes`, and when the task that waits is cancelled.
    public func pause(for seconds: TimeInterval, orUntilBytes busyAtBytes: Int?) async {
        let nap = Task { _ = try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000)) }
        if let busyAtBytes { callOnce(whenBytesReach: busyAtBytes) { nap.cancel() } }
        await withTaskCancellationHandler { await nap.value } onCancel: { nap.cancel() }
    }
}
