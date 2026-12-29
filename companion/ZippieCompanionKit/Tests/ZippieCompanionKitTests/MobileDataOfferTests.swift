import XCTest
@testable import ZippieCompanionKit

/// When a phone with no mobile data stops offering its relay (#911).
///
/// The rule is a pure value: the system's own word about mobile data goes in,
/// an effect comes out, and time is a number the caller supplies. Nothing here
/// knows about a clock, a timer or a radio, so every gap below is exact rather
/// than approximately what a phone would have done.
final class MobileDataOfferTests: XCTestCase {

    private func offer() -> MobileDataOffer { MobileDataOffer() }

    /// Offered at 0, lost at 0, rested at 60 - the shortest path to `.resting`.
    private func rested() -> MobileDataOffer {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        _ = rule.mobileData(false, at: 0, homeReplies: 0)
        _ = rule.holdExpired(at: MobileDataOffer.hold)
        return rule
    }

    // MARK: - before the system has said anything

    func testStartsWithNoWordFromTheSystemAndNoTimer() {
        let rule = offer()
        XCTAssertEqual(rule.phase, .starting)
        XCTAssertNil(rule.holdEnds(at: 0))
        XCTAssertEqual(rule.holdExpired(at: 0), .none)
        XCTAssertTrue(rule.keepsLeg)
        XCTAssertFalse(rule.isResting)
    }

    func testTheFirstAvailableMessageOffersWithoutRestartingAnything() {
        var rule = offer()
        XCTAssertEqual(rule.mobileData(true, at: 0, homeReplies: 0), .none)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertEqual(rule.mobileData(true, at: 5, homeReplies: 0), .none)
        XCTAssertEqual(rule.phase, .offering)
    }

    // MARK: - the hold

    func testLosingMobileDataHoldsTheLegForTheHold() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        XCTAssertEqual(rule.mobileData(false, at: 10, homeReplies: 0), .none)
        XCTAssertEqual(rule.phase, .holding)
        XCTAssertEqual(rule.holdEnds(at: 10), MobileDataOffer.hold)
        XCTAssertEqual(rule.holdEnds(at: 30), 40)
        XCTAssertTrue(rule.keepsLeg)
        // A second message saying the same thing changes nothing.
        XCTAssertEqual(rule.mobileData(false, at: 20, homeReplies: 0), .none)
        XCTAssertEqual(rule.holdEnds(at: 20), 50)
    }

    func testComingBackBeforeTheHoldEndsKeepsTheLeg() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        _ = rule.mobileData(false, at: 0, homeReplies: 0)
        XCTAssertEqual(rule.holdExpired(at: 59), .none)
        XCTAssertEqual(rule.mobileData(true, at: 59, homeReplies: 0), .none)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertTrue(rule.keepsLeg)
        // Nothing is holding any more, so there is nothing left to expire.
        XCTAssertEqual(rule.holdExpired(at: 600), .none)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertNil(rule.holdEnds(at: 600))
    }

    func testAGapOfTheWholeHoldRestsExactlyOnce() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        _ = rule.mobileData(false, at: 0, homeReplies: 0)
        XCTAssertEqual(rule.holdExpired(at: 59.9), .none)
        XCTAssertEqual(rule.holdExpired(at: 60), .rest)
        XCTAssertEqual(rule.phase, .resting)
        XCTAssertTrue(rule.isResting)
        XCTAssertFalse(rule.keepsLeg)
        XCTAssertEqual(rule.holdExpired(at: 61), .none)
        XCTAssertEqual(rule.holdExpired(at: 600), .none)
        XCTAssertEqual(rule.phase, .resting)
    }

    /// The hold's timer sleeps on a clock the phone's own sleep can hold back,
    /// so the message that wakes the phone may be the first thing to find the
    /// hold expired. The gap was longer than the hold: the leg goes, once.
    func testAMessageThatFindsTheHoldOverRestsBeforeAnythingElse() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        _ = rule.mobileData(false, at: 1_000, homeReplies: 0)
        XCTAssertEqual(rule.mobileData(true, at: 1_000 + MobileDataOffer.hold + 5, homeReplies: 0), .rest)
        XCTAssertTrue(rule.isResting)
        XCTAssertEqual(rule.mobileData(false, at: 1_000 + MobileDataOffer.hold + 6, homeReplies: 0), .none)
        // And the same message, read again, is the system's word that mobile
        // data is back: the phone offers itself again.
        XCTAssertEqual(rule.mobileData(true, at: 1_000 + MobileDataOffer.hold + 6, homeReplies: 0), .offer)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertTrue(rule.keepsLeg)
    }

    /// The same for a message that says nothing new. A second "lost" after the
    /// hold has run out withdraws the leg rather than leaving it to a timer
    /// that may never wake.
    func testALossThatFindsTheHoldOverRestsToo() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        _ = rule.mobileData(false, at: 1_000, homeReplies: 0)
        XCTAssertEqual(rule.mobileData(false, at: 1_000 + MobileDataOffer.hold - 1, homeReplies: 0), .none)
        XCTAssertEqual(rule.mobileData(false, at: 1_000 + MobileDataOffer.hold, homeReplies: 0), .rest)
        XCTAssertEqual(rule.mobileData(false, at: 1_000 + MobileDataOffer.hold + 1, homeReplies: 0), .none)
        XCTAssertTrue(rule.isResting)
        XCTAssertNil(rule.holdEnds(at: 1_000 + MobileDataOffer.hold + 1))
    }

    /// What is already owed counts: a gap that ends past what is left of the
    /// hold is longer than the hold, and a message that finds it so rests.
    func testAMessageThatFindsAnOwedHoldOverRests() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 3)
        _ = rule.mobileData(false, at: 30, homeReplies: 3)
        // Back after 15 s with no answer from home: 15 s is owed, 45 s are left.
        _ = rule.mobileData(true, at: 45, homeReplies: 3)
        _ = rule.mobileData(false, at: 60, homeReplies: 3)
        XCTAssertEqual(rule.mobileData(false, at: 104, homeReplies: 3), .none)
        XCTAssertEqual(rule.mobileData(true, at: 105, homeReplies: 3), .rest)
        XCTAssertEqual(rule.mobileData(true, at: 105, homeReplies: 3), .offer)
        XCTAssertEqual(rule.phase, .offering)
    }

    func testTenMinutesWithoutMobileDataRestsOnceAndStaysThere() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 0)
        var rests = 0
        var offers = 0
        for second in stride(from: 0, through: 600, by: 5) {
            let t = TimeInterval(second)
            // What the wiring does: the rule on every message, and the hold
            // timer waking at whatever it was armed for.
            let message = rule.mobileData(false, at: t, homeReplies: 0)
            let timer = rule.holdExpired(at: t)
            for effect in [message, timer] {
                if effect == .rest { rests += 1 }
                if effect == .offer { offers += 1 }
            }
        }
        XCTAssertEqual(rests, 1)
        XCTAssertEqual(offers, 0)
        XCTAssertEqual(rule.phase, .resting)
        XCTAssertNil(rule.holdEnds(at: 600))
    }

    // MARK: - rejoins that were never answered

    /// A phone that rejoins and is never answered has not come back; the time
    /// it spent without mobile data is still owed, so two silent gaps add up to
    /// the hold rather than buying two of them.
    func testASecondSilentRejoinIsAddedToTheFirst() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 3)
        _ = rule.mobileData(false, at: 30, homeReplies: 3)
        // Back after 15 s. Home has not answered since the join, so 15 s is owed.
        XCTAssertEqual(rule.mobileData(true, at: 45, homeReplies: 3), .none)
        rule.homeReplies(3)
        _ = rule.mobileData(false, at: 60, homeReplies: 3)
        XCTAssertEqual(rule.holdEnds(at: 60), 45)
        XCTAssertEqual(rule.holdExpired(at: 104), .none)
        XCTAssertEqual(rule.holdExpired(at: 105), .rest)
    }

    func testAFreshAnswerFromHomeEmptiesTheWait() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 3)
        _ = rule.mobileData(false, at: 30, homeReplies: 3)
        _ = rule.mobileData(true, at: 45, homeReplies: 4)
        // One fresh answer after the rejoin - a count ABOVE the one read at
        // the join, because the join count was already counted: the phone is
        // carrying again.
        rule.homeReplies(5)
        _ = rule.mobileData(false, at: 60, homeReplies: 5)
        XCTAssertEqual(rule.holdEnds(at: 60), 60)
        XCTAssertEqual(rule.holdExpired(at: 119), .none)
        XCTAssertEqual(rule.holdExpired(at: 120), .rest)
    }

    func testAnAnswerCountAtOrBelowTheJoinCountEmptiesNothing() {
        var rule = offer()
        _ = rule.mobileData(true, at: 0, homeReplies: 7)
        _ = rule.mobileData(false, at: 30, homeReplies: 7)
        _ = rule.mobileData(true, at: 45, homeReplies: 7)
        rule.homeReplies(7)
        rule.homeReplies(6)
        _ = rule.mobileData(false, at: 50, homeReplies: 7)
        // Only in `.offering`, so a count read while holding empties nothing.
        rule.homeReplies(99)
        XCTAssertEqual(rule.holdEnds(at: 50), 45)
        XCTAssertEqual(rule.holdExpired(at: 94), .none)
        XCTAssertEqual(rule.holdExpired(at: 95), .rest)
    }

    // MARK: - resting

    func testRestingIgnoresEverythingButMobileDataComingBack() {
        var rule = rested()
        XCTAssertEqual(rule.holdExpired(at: 120), .none)
        XCTAssertEqual(rule.mobileData(false, at: 120, homeReplies: 0), .none)
        XCTAssertEqual(rule.holdExpired(at: 600), .none)
        XCTAssertEqual(rule.phase, .resting)
        XCTAssertNil(rule.holdEnds(at: 600))
        XCTAssertEqual(rule.mobileData(true, at: 600, homeReplies: 0), .offer)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertEqual(rule.mobileData(true, at: 601, homeReplies: 0), .none)
    }

    func testAfterAnOfferANewGapKeepsTheLeg() {
        var rule = rested()
        XCTAssertEqual(rule.mobileData(true, at: 600, homeReplies: 9), .offer)
        XCTAssertEqual(rule.mobileData(false, at: 610, homeReplies: 9), .none)
        XCTAssertEqual(rule.holdExpired(at: 640), .none)
        XCTAssertEqual(rule.mobileData(true, at: 640, homeReplies: 9), .none)
        XCTAssertTrue(rule.keepsLeg)
        XCTAssertEqual(rule.phase, .offering)
        XCTAssertNil(rule.holdEnds(at: 640))
    }

    // MARK: - a clock that moved backwards

    func testAClockThatWentBackwardsNeverRests() {
        var rule = offer()
        _ = rule.mobileData(true, at: 100, homeReplies: 0)
        _ = rule.mobileData(false, at: 100, homeReplies: 0)
        XCTAssertEqual(rule.holdExpired(at: 50), .none)
        XCTAssertEqual(rule.holdEnds(at: 50), 110)
        // A rejoin read on the same backwards clock owes nothing.
        XCTAssertEqual(rule.mobileData(true, at: 50, homeReplies: 0), .none)
        _ = rule.mobileData(false, at: 60, homeReplies: 0)
        XCTAssertEqual(rule.holdEnds(at: 60), 60)
        XCTAssertEqual(rule.holdExpired(at: 119), .none)
        XCTAssertEqual(rule.holdExpired(at: 120), .rest)
    }
}
