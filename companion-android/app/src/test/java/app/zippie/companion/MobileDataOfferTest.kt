package app.zippie.companion

import app.zippie.companion.MobileDataOffer.Effect
import app.zippie.companion.MobileDataOffer.Phase
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * quadseven/zippie#911: a phone with no mobile data does not offer its relay.
 *
 * The rule is pure and takes the clock as an argument, so every sentence of the
 * ticket's shared rule is provable here without a radio: a short gap keeps the
 * leg, a gap as long as the hold withdraws it once, ten minutes without mobile
 * data is one withdrawal and then silence with no timer, and only the system's
 * own word that mobile data is back makes the phone offer itself again.
 *
 * `now` is seconds on a clock that keeps running while the phone sleeps; the
 * wiring is what chooses that clock, and MobileDataWiringTest is what proves it
 * chose one.
 */
class MobileDataOfferTest {

    private val hold = MobileDataOffer.HOLD_SECONDS

    @Test
    fun `the hold is the sixty seconds the ticket names`() {
        assertEquals(60.0, MobileDataOffer.HOLD_SECONDS, 0.0)
    }

    @Test
    fun `before the system has said anything there is no timer and nothing is withdrawn`() {
        val offer = MobileDataOffer()
        assertEquals(Phase.STARTING, offer.phase)
        assertNull("a timer is owed before any message", offer.holdEnds(0.0))
        assertEquals(Effect.NONE, offer.holdExpired(10_000.0))
        assertTrue(offer.keepsLeg)
        assertFalse(offer.isResting)
    }

    @Test
    fun `the first word that mobile data is there offers and asks for nothing`() {
        val offer = MobileDataOffer()
        assertEquals(Effect.NONE, offer.mobileData(true, now = 10.0, homeReplies = 0))
        assertEquals(Phase.OFFERING, offer.phase)
        assertTrue(offer.keepsLeg)
        assertNull(offer.holdEnds(10.0))
    }

    @Test
    fun `losing mobile data holds the leg and owes one timer of the hold`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        assertEquals(Effect.NONE, offer.mobileData(false, now = 100.0, homeReplies = 0))
        assertEquals(Phase.HOLDING, offer.phase)
        assertTrue("a short gap keeps the leg", offer.keepsLeg)
        assertEquals(hold, offer.holdEnds(100.0)!!, 1e-9)
        assertEquals(hold - 30.0, offer.holdEnds(130.0)!!, 1e-9)
        assertEquals("the hold ended before its time", Effect.NONE, offer.holdExpired(100.0 + hold - 0.1))
        assertEquals(Phase.HOLDING, offer.phase)
    }

    @Test
    fun `a gap one second short of the hold keeps the leg`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 1_000.0, homeReplies = 0)
        assertEquals(Effect.NONE, offer.mobileData(true, now = 1_000.0 + hold - 1.0, homeReplies = 0))
        assertEquals(Phase.OFFERING, offer.phase)
        assertTrue(offer.keepsLeg)
        assertFalse(offer.isResting)
        assertNull("no timer is owed once mobile data is back", offer.holdEnds(1_059.0))
        assertEquals(Effect.NONE, offer.holdExpired(2_000.0))
    }

    @Test
    fun `a gap as long as the hold withdraws the leg once`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 1_000.0, homeReplies = 0)
        assertEquals(Effect.REST, offer.holdExpired(1_000.0 + hold))
        assertEquals(Phase.RESTING, offer.phase)
        assertFalse("the leg is withdrawn", offer.keepsLeg)
        assertTrue(offer.isResting)
        assertNull("no timer is left running", offer.holdEnds(1_000.0 + hold))
        assertEquals("a second withdrawal", Effect.NONE, offer.holdExpired(1_000.0 + hold + 1.0))
        assertEquals(Effect.NONE, offer.holdExpired(2_000.0))
    }

    @Test
    fun `a gap longer than the hold withdraws the leg once`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 1_000.0, homeReplies = 0)
        assertEquals(Effect.REST, offer.holdExpired(1_000.0 + hold + 1.0))
        assertEquals(Effect.NONE, offer.holdExpired(1_000.0 + hold + 2.0))
        assertTrue(offer.isResting)
    }

    @Test
    fun `a message that finds the hold already over withdraws before anything else`() {
        // The timer runs on a clock the phone's sleep can hold back, so the
        // message that wakes the phone may be the first thing to find the hold
        // expired. The gap was longer than the hold: the leg goes, once.
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 1_000.0, homeReplies = 0)
        assertEquals(Effect.REST, offer.mobileData(true, now = 1_000.0 + hold + 5.0, homeReplies = 0))
        assertTrue(offer.isResting)
        assertEquals(Effect.NONE, offer.mobileData(false, now = 1_000.0 + hold + 6.0, homeReplies = 0))
        // And the same message, read again, is the system's word that mobile
        // data is back: the phone offers itself again.
        assertEquals(Effect.OFFER, offer.mobileData(true, now = 1_000.0 + hold + 6.0, homeReplies = 0))
        assertEquals(Phase.OFFERING, offer.phase)
        assertTrue(offer.keepsLeg)
    }

    @Test
    fun `ten minutes without mobile data withdraw once and leave no timer`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        var rests = 0
        var offers = 0
        // One message a second, and the hold's timer on every second too, for
        // ten minutes: whatever a phone in a dead spot delivers. Both go
        // through the rule as the wiring does, so an offer here would be an
        // offer the phone made.
        for (second in 1..600) {
            val now = second.toDouble()
            for (effect in listOf(offer.mobileData(false, now, homeReplies = 0), offer.holdExpired(now))) {
                if (effect == Effect.REST) rests++
                if (effect == Effect.OFFER) offers++
            }
            if (offer.holdEnds(now) != null && second > hold + 1) {
                throw AssertionError("a timer was still owed at ${second}s")
            }
        }
        assertEquals("the leg must be withdrawn exactly once", 1, rests)
        assertEquals("a phone with no mobile data offered itself", 0, offers)
        assertEquals(Phase.RESTING, offer.phase)
        assertNull(offer.holdEnds(600.0))
        assertEquals(Effect.NONE, offer.holdExpired(601.0))
    }

    @Test
    fun `resting ignores a second loss and a late timer`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 0.0, homeReplies = 0)
        assertEquals(Effect.REST, offer.holdExpired(hold))
        for (second in 1..120) {
            assertEquals(Effect.NONE, offer.mobileData(false, hold + second, homeReplies = 0))
            assertEquals(Effect.NONE, offer.holdExpired(hold + second))
        }
        assertTrue(offer.isResting)
    }

    @Test
    fun `only the system saying mobile data is back makes the phone offer again`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 0.0, homeReplies = 0)
        offer.holdExpired(hold)
        offer.homeReplies(1_000)
        assertEquals("an answer from home is not a network message", Effect.NONE, offer.holdExpired(hold + 1.0))
        assertTrue(offer.isResting)
        assertEquals(Effect.OFFER, offer.mobileData(true, now = hold + 1.0, homeReplies = 1_000))
        assertEquals(Phase.OFFERING, offer.phase)
        assertTrue(offer.keepsLeg)
        assertFalse(offer.isResting)
    }

    @Test
    fun `silent rejoins add up and a fresh answer empties the wait`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)

        // A gap of 40s, rejoined with no answer from home.
        offer.mobileData(false, now = 10.0, homeReplies = 0)
        offer.mobileData(true, now = 50.0, homeReplies = 0)
        // A second gap: only the 20s the first one left are still there.
        offer.mobileData(false, now = 60.0, homeReplies = 0)
        assertEquals("the second gap must not get a whole new hold", 20.0, offer.holdEnds(60.0)!!, 1e-9)
        offer.mobileData(true, now = 75.0, homeReplies = 0)
        // A third gap of 5s ends the hold: 40 + 15 + 5.
        offer.mobileData(false, now = 80.0, homeReplies = 0)
        assertEquals(5.0, offer.holdEnds(80.0)!!, 1e-9)
        assertEquals(Effect.NONE, offer.holdExpired(84.0))
        assertEquals(Effect.REST, offer.holdExpired(85.0))

        // The same three gaps, with one fresh answer after the second rejoin.
        val answered = MobileDataOffer()
        answered.mobileData(true, now = 0.0, homeReplies = 0)
        answered.mobileData(false, now = 10.0, homeReplies = 0)
        answered.mobileData(true, now = 50.0, homeReplies = 0)
        answered.mobileData(false, now = 60.0, homeReplies = 0)
        answered.mobileData(true, now = 75.0, homeReplies = 0)
        answered.homeReplies(1)
        answered.mobileData(false, now = 80.0, homeReplies = 1)
        assertEquals("a fresh answer empties the wait", hold, answered.holdEnds(80.0)!!, 1e-9)
        assertEquals(Effect.NONE, answered.holdExpired(80.0 + hold - 1.0))
        assertEquals(Effect.REST, answered.holdExpired(80.0 + hold))
    }

    @Test
    fun `an answer that was already counted at the rejoin does not empty the wait`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 7)
        offer.mobileData(false, now = 10.0, homeReplies = 7)
        offer.mobileData(true, now = 50.0, homeReplies = 7)
        offer.homeReplies(7)
        offer.mobileData(false, now = 60.0, homeReplies = 7)
        assertEquals(hold - 40.0, offer.holdEnds(60.0)!!, 1e-9)
        offer.mobileData(true, now = 70.0, homeReplies = 7)
        // Only an answer that arrived AFTER the rejoin counts.
        offer.homeReplies(8)
        offer.mobileData(false, now = 80.0, homeReplies = 8)
        assertEquals(hold, offer.holdEnds(80.0)!!, 1e-9)
    }

    @Test
    fun `a clock that went backwards never rests and never shortens the wait`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 1_000.0, homeReplies = 0)
        offer.mobileData(false, now = 1_000.0, homeReplies = 0)
        assertEquals(Effect.NONE, offer.holdExpired(500.0))
        assertEquals(hold + 500.0, offer.holdEnds(500.0)!!, 1e-9)
        assertEquals(Effect.NONE, offer.mobileData(true, now = 500.0, homeReplies = 0))
        assertEquals(Phase.OFFERING, offer.phase)
        // A rejoin on a backwards clock adds nothing to what is owed.
        offer.mobileData(false, now = 600.0, homeReplies = 0)
        assertEquals(hold, offer.holdEnds(600.0)!!, 1e-9)
    }

    @Test
    fun `after resting a new short gap gets the whole hold`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(false, now = 0.0, homeReplies = 0)
        offer.holdExpired(hold)
        assertEquals(Effect.OFFER, offer.mobileData(true, now = 100.0, homeReplies = 0))
        offer.mobileData(false, now = 110.0, homeReplies = 0)
        assertEquals(hold, offer.holdEnds(110.0)!!, 1e-9)
        assertEquals(Effect.NONE, offer.mobileData(true, now = 140.0, homeReplies = 0))
        assertTrue(offer.keepsLeg)
    }

    @Test
    fun `repeating a message changes nothing`() {
        val offer = MobileDataOffer()
        offer.mobileData(true, now = 0.0, homeReplies = 0)
        offer.mobileData(true, now = 1.0, homeReplies = 0)
        offer.mobileData(true, now = 2.0, homeReplies = 0)
        assertEquals(Phase.OFFERING, offer.phase)
        offer.mobileData(false, now = 3.0, homeReplies = 0)
        offer.mobileData(false, now = 4.0, homeReplies = 0)
        assertEquals(Phase.HOLDING, offer.phase)
        // The hold is measured from the FIRST loss, not from the repeat.
        assertEquals(hold - 1.0, offer.holdEnds(4.0)!!, 1e-9)
    }
}
