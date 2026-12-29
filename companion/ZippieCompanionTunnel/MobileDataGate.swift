import Foundation
import ZippieCompanionKit

/// One writer for `MobileDataOffer`, the one hold timer it needs, and one
/// place where what it decides is carried out (#911).
///
/// THREE THINGS HAVE TO BE TRUE OF THIS, AND NONE OF THEM IS THE RULE ITSELF.
///
///   - The rule is a value, so two writers would be two rules. Every message -
///     the system's word about the cellular path, the hold timer waking, the
///     heartbeat's count of answers from home - arrives here and is applied in
///     the order it came.
///   - Its effects change what the whole extension is running, so they are
///     carried out one at a time and never while another is under way: a rest
///     and an offer interleaved would leave half of each.
///   - The way down waits for whatever is already under way. `shutdown` is a
///     step in the same queue, so a rest that is half done finishes before the
///     tunnel tears the rest down, and nothing is queued behind it.
///
/// The clock is `ContinuousClock`, which keeps running while the phone sleeps.
/// A gap has to be measured as the time it really was, and a clock that
/// stopped for the night would make every gap look short. Only the difference
/// between two readings is ever used; the rule takes a number of seconds and
/// knows nothing about where it came from.
actor MobileDataGate {

    /// What the gate hands the provider to carry out, one at a time.
    enum Step: Sendable {
        /// Withdraw the leg and stop everything that sends or ticks.
        case rest
        /// Start it all again.
        case offer
        /// A barrier, not work: the tunnel is going down. It is queued so that
        /// a rest or an offer already under way finishes first; the caller
        /// does its own teardown once this returns, and nothing runs after it.
        case shutdown
    }

    private let relay: CellularRelay
    private let perform: @Sendable (Step) async -> Void

    private var rule = MobileDataOffer()
    private var holdTask: Task<Void, Never>?
    private var waiting: [Step] = []
    private var draining = false
    /// Callers waiting for the queue to empty, resumed by whoever empties it.
    private var idleWaiters: [CheckedContinuation<Void, Never>] = []
    private var stopped = false

    private let clock = ContinuousClock()
    private let origin = ContinuousClock().now

    init(relay: CellularRelay, perform: @escaping @Sendable (Step) async -> Void) {
        self.relay = relay
        self.perform = perform
    }

    /// The rule's clock, in seconds from an arbitrary origin.
    private func seconds() -> TimeInterval {
        (clock.now - origin) / .seconds(1)
    }

    // MARK: - messages

    /// The system's own word about mobile data. It is a message and not a
    /// poll: the monitor stays registered while the phone rests, and one of
    /// these is the only thing that ends a rest.
    func mobileData(_ available: Bool) async {
        guard !stopped else { return }
        let replies = await relay.currentStats().downDatagrams
        guard !stopped else { return }
        let effect = rule.mobileData(available, at: seconds(), homeReplies: replies)
        syncHold()
        await enqueue(effect)
        // The message that found the hold over may be the one that says
        // mobile data is back. The gap was longer than the hold, so the leg
        // goes first; the same message, read once more, is what makes the
        // phone offer itself again. It is queued behind the rest, like every
        // other step, so the two can never overlap.
        if effect == .rest, available, !stopped {
            let again = rule.mobileData(true, at: seconds(), homeReplies: replies)
            syncHold()
            await enqueue(again)
        }
    }

    /// What the heartbeat read of the relay's count of answers from home. Only
    /// means anything while the phone is offering, and the rule decides that.
    func homeReplies(_ count: Int) {
        guard !stopped else { return }
        rule.homeReplies(count)
    }

    /// The tunnel is going down. Nothing more is accepted, and this returns
    /// when whatever was already under way has finished.
    func shutdown() async {
        stopped = true
        holdTask?.cancel()
        holdTask = nil
        waiting.append(.shutdown)
        await drain()
        // `drain` returns at once when somebody else is already carrying a
        // step out. That step, and the barrier behind it, still have to
        // finish before this returns, so wait for the queue to empty.
        guard draining else { return }
        await withCheckedContinuation { (resume: CheckedContinuation<Void, Never>) in
            idleWaiters.append(resume)
        }
    }

    // MARK: - the hold

    /// Keep the one timer in step with the rule: armed while it is holding,
    /// gone the moment it is not. A second message saying the same thing
    /// leaves the hold that is already running alone.
    private func syncHold() {
        if rule.phase == .holding {
            if holdTask == nil { armHold() }
        } else {
            cancelHold()
        }
    }

    private func cancelHold() {
        holdTask?.cancel()
        holdTask = nil
    }

    /// One sleep until the hold ends. Nothing repeats: after resting there is
    /// no timer at all, and a hold that has not expired is simply armed again
    /// for what is left of it.
    private func armHold() {
        let remaining = rule.holdEnds(at: seconds()) ?? 0
        let deadline = clock.now.advanced(by: .seconds(remaining))
        // Detached so the sleep and the wake belong to nobody but this timer:
        // the task that happened to deliver a path message is not the one that
        // should be cancelled when the phone's mobile data comes back.
        holdTask = Task.detached { [weak self] in
            try? await Task.sleep(until: deadline, clock: ContinuousClock())
            guard !Task.isCancelled else { return }
            await self?.holdExpired()
        }
    }

    private func holdExpired() async {
        holdTask = nil
        guard !stopped else { return }
        let effect = rule.holdExpired(at: seconds())
        syncHold()
        await enqueue(effect)
    }

    // MARK: - carrying out

    private func enqueue(_ effect: MobileDataOffer.Effect) async {
        switch effect {
        case .none:  return
        case .rest:  waiting.append(.rest)
        case .offer: waiting.append(.offer)
        }
        await drain()
    }

    /// One step at a time, in order. A caller that arrives while another is
    /// under way leaves its step in the queue and returns; the one already
    /// draining picks it up, so two effects can never overlap.
    private func drain() async {
        guard !draining else { return }
        draining = true
        while !waiting.isEmpty {
            let step = waiting.removeFirst()
            await perform(step)
        }
        draining = false
        let waiters = idleWaiters
        idleWaiters.removeAll()
        for resume in waiters { resume.resume(returning: ()) }
    }
}
