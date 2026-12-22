import XCTest
@testable import ZippieCompanionKit

/// A relay with no saved wifi name has no Disconnect rule, so nothing in the
/// system stops it away from the router. It has to end itself (#691).
final class RouterPresenceTests: XCTestCase {

    private func relay(names: [String] = [], console: String = "192.0.2.7:8788") -> RelayConfiguration {
        var c = RelayConfiguration(homeHost: "home.invalid", routerSSIDs: names)
        c.consoleHost = console
        c.consolePinned = true
        return c
    }

    func testItEndsAfterTenMinutesOfMissedChecksAndNotBefore() async {
        XCTAssertEqual(RouterPresence.checkInterval * Double(RouterPresence.missesBeforeEnding), 600)

        let presence = RouterPresence()
        for check in 1..<RouterPresence.missesBeforeEnding {
            let ends = await presence.record(answered: false)
            XCTAssertFalse(ends, "it ended after \(check) misses")
        }
        let ends = await presence.record(answered: false)
        XCTAssertTrue(ends, "it would hold a cellular socket open on somebody else's wifi")
    }

    /// The router's agent restarts, and a phone wakes before its wifi does.
    /// Neither is leaving.
    func testOneAnswerStartsTheCountAgain() async {
        let presence = RouterPresence()
        for _ in 1..<RouterPresence.missesBeforeEnding { _ = await presence.record(answered: false) }
        var ends = await presence.record(answered: true)
        XCTAssertFalse(ends)
        for _ in 1..<RouterPresence.missesBeforeEnding {
            ends = await presence.record(answered: false)
            XCTAssertFalse(ends)
        }
        ends = await presence.record(answered: false)
        XCTAssertTrue(ends)
    }

    /// With a name saved the system's own Disconnect rule does this job. With
    /// no console there is nothing to ask, and ending on no evidence would
    /// stop a static relay every ten minutes.
    func testItWatchesOnlyARelayThatNothingElseWouldStop() {
        XCTAssertTrue(RouterPresence.applies(to: relay()))
        XCTAssertFalse(RouterPresence.applies(to: relay(names: ["TravelRouter"])))
        XCTAssertFalse(RouterPresence.applies(to: relay(console: "")))
    }

    /// A cancelled tunnel comes back only if a Connect rule matches. A name
    /// matches by itself. The console rule matches only while it answers, so
    /// cancelling while it is silent would take the relay away for good.
    func testAStuckRelayIsCancelledOnlyWhenSomethingWouldBringItBack() async {
        let presence = RouterPresence()
        var back = await presence.wouldReconnect(relay())
        XCTAssertFalse(back, "nothing has shown that the console answers")

        _ = await presence.record(answered: true)
        back = await presence.wouldReconnect(relay())
        XCTAssertTrue(back)

        _ = await presence.record(answered: false)
        back = await presence.wouldReconnect(relay())
        XCTAssertFalse(back, "the router's agent is restarting, and the probe would fail")

        back = await presence.wouldReconnect(relay(names: ["TravelRouter"]))
        XCTAssertTrue(back, "a saved name needs no answer")
    }

    /// ANY REPLY COUNTS, INCLUDING A REFUSAL. The status code comes after the
    /// certificate was accepted, so a 503 is still the router.
    func testAnyReplyOverTheTrustedConnectionIsAnAnswerAndAFailureIsNot() async {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubProtocol.self]
        let session = URLSession(configuration: cfg)
        defer { StubProtocol.handler = nil }

        var asked: [String] = []
        StubProtocol.handler = { asked.append($0.url?.absoluteString ?? ""); return (503, Data()) }
        var answered = await RouterPresence.consoleAnswers("192.0.2.7:8788", session: session)
        XCTAssertTrue(answered)
        XCTAssertEqual(asked, ["https://192.0.2.7:8788/api/status"],
                       "the relay must judge by the trusted connection, not by the plain probe")

        StubProtocol.handler = { _ in (0, Data()) }
        answered = await RouterPresence.consoleAnswers("192.0.2.7:8788", session: session)
        XCTAssertFalse(answered)

        answered = await RouterPresence.consoleAnswers("", session: session)
        XCTAssertFalse(answered)
    }
}
