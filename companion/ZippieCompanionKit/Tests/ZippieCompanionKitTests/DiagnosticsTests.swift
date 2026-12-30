import XCTest
@testable import ZippieCompanionKit

/// Every test here is a fault this estate actually had on 2026-08-11, and each
/// one was invisible from the phone at the time. The screen exists so the next
/// one does not need psql and kubectl logs to explain.
final class DiagnosticsTests: XCTestCase {

    // MARK: - not checked is a third state

    func testNotCheckedIsNeitherGoodNorBad() {
        let rows = Diagnostics().rows()
        let mdm = rows.first { $0.label == "MDM" }!
        XCTAssertEqual(mdm.value, "not checked")
        XCTAssertEqual(mdm.tone, .unknown,
                       "an unmeasured row rendered as good lies; as bad it teaches the reader to ignore red")
    }

    // MARK: - the fault that started it

    func testLeavingTheRouterIsReportedAsLosingTheTailnet() {
        let d = Diagnostics(mdm: .failed(.noRoute), tailnet: .unreachable(.noRoute))
        XCTAssertEqual(d.headline, "Cannot reach the tailnet")
        let row = d.rows().first { $0.label == "Tailnet" }!
        XCTAssertEqual(row.tone, .bad)
        XCTAssertEqual(row.hint, "install Tailscale on this phone to fix it everywhere",
                       "the screen should name the fix, not just the fault")
    }

    /// The distinction the whole type exists for.
    func testViaRouterIsNotGreenAndSaysItWillNotSurviveLeaving() {
        let d = Diagnostics(tailnet: .viaRouter(host: "travel-router"))
        let row = d.rows().first { $0.label == "Tailnet" }!
        XCTAssertEqual(row.value, "via travel-router")
        XCTAssertNotEqual(row.tone, .good,
                          "reachable-only-here must not look identical to reachable-anywhere")
        XCTAssertEqual(row.hint, "only on this network - leaving it loses the MDM")
        XCTAssertFalse(d.tailnet.survivesLeavingThisNetwork)
    }

    func testDirectTailnetSurvivesLeavingTheNetwork() {
        let d = Diagnostics(tailnet: .direct(nodeName: "pixel-6a"))
        XCTAssertTrue(d.tailnet.survivesLeavingThisNetwork)
        let row = d.rows().first { $0.label == "Tailnet" }!
        XCTAssertEqual(row.tone, .good)
        XCTAssertEqual(row.hint, "this phone is pixel-6a")
    }

    // MARK: - the derivation bug, found live 2026-09-12

    /// THE ONE THAT MATTERS. Every shipped build has a blank mdmHost (#156: no
    /// default is ever embedded), so `d.mdm` is ALWAYS `.notChecked` in
    /// practice - which means the old `d.mdm.isOK ? .direct : .unreachable`
    /// derivation reported "Cannot reach the tailnet" on every phone without
    /// its own Tailscale, regardless of whether the router's forwarding
    /// actually worked. Confirmed live: an iPhone on the travel router's wifi,
    /// with a real bonded tunnel carrying traffic, showed this exact screen.
    func testNoMdmHostConfiguredReadsAsNotCheckedNotUnreachable() {
        let path = TailnetPath.derive(ownAddress: nil, mdm: .notChecked, routerHost: "travel-router")
        XCTAssertEqual(path, .notChecked, "an unattempted probe was reported as a definite failure")
    }

    /// The other half of the same bug: a phone with its OWN real Tailscale
    /// client was reported as unreachable whenever the (unrelated, unrun) MDM
    /// probe had not succeeded - which, per the above, is every build.
    func testOwnTailscaleAddressIsSufficientProofRegardlessOfTheMdmProbe() {
        XCTAssertEqual(
            TailnetPath.derive(ownAddress: "pixel-6a-own-tailscale", mdm: .notChecked, routerHost: "travel-router"),
            .direct(nodeName: "pixel-6a-own-tailscale"),
            "this phone's own tailnet address is proof on its own; it must not need a second, unrelated probe to also succeed"
        )
        XCTAssertEqual(
            TailnetPath.derive(ownAddress: "pixel-6a-own-tailscale", mdm: .failed(.timedOut(seconds: 12)), routerHost: "travel-router"),
            .direct(nodeName: "pixel-6a-own-tailscale")
        )
    }

    func testMdmProbeSucceedingProvesViaRouter() {
        XCTAssertEqual(
            TailnetPath.derive(ownAddress: nil, mdm: .ok(detail: nil), routerHost: "travel-router"),
            .viaRouter(host: "travel-router")
        )
    }

    func testMdmProbeGenuinelyFailingIsUnreachable() {
        XCTAssertEqual(
            TailnetPath.derive(ownAddress: nil, mdm: .failed(.timedOut(seconds: 12)), routerHost: "travel-router"),
            .unreachable(.noRoute)
        )
    }

    // MARK: - the silent 401

    func testARefusedAnnounceSaysWhyAndWhatToDo() {
        let d = Diagnostics(lastAnnounce: .failed(.refused(reason: "bad or missing bearer token")))
        XCTAssertEqual(d.headline,
                       "The router refused this phone - refused: bad or missing bearer token")
        let row = d.rows().first { $0.label == "Last announce" }!
        XCTAssertEqual(row.tone, .bad)
        XCTAssertEqual(row.hint, "store the router's write token in this app")
    }

    func testStandingByIsNotShownWhenTheRouterIsActuallyRefusing() {
        // The exact wrong sentence: the phone said "Standing by" for hours
        // while every announce it made was answered 401.
        let d = Diagnostics(carrying: false,
                            lastAnnounce: .failed(.refused(reason: "bad or missing bearer token")))
        XCTAssertNotEqual(d.headline, "Standing by")
    }

    // MARK: - the DHCP fault

    func testNoResolverIsReportedAboveTheSymptomsItCauses() {
        // MDM is also unreachable, but DNS is the cause and must lead.
        let d = Diagnostics(mdm: .failed(.timedOut(seconds: 12)),
                            captive: .failed(.noResolverOffered))
        XCTAssertEqual(d.headline, "This network has no DNS",
                       "reporting the symptom above the cause is how a DNS fault read as a wifi fault")
    }

    func testAMissingDhcpResolverIsSaidOutLoudInTheNetworkRow() {
        let d = Diagnostics(ssid: "MAIN", dhcpResolver: .none)
        let row = d.rows().first { $0.label == "Network" }!
        XCTAssertEqual(row.hint, "this network offered no DNS server")
        XCTAssertEqual(row.tone, .bad)
    }

    /// The distinction that a plain optional could not express. iOS exposes no
    /// public API for the DHCP resolver, so "unknown" must not render as the
    /// serious fault "none" - a red row on a healthy phone teaches people to
    /// stop reading the screen.
    func testAnUnknownResolverIsNotReportedAsAMissingOne() {
        let d = Diagnostics(ssid: "MAIN", dhcpResolver: .unknown)
        let row = d.rows().first { $0.label == "Network" }!
        XCTAssertNil(row.hint)
        XCTAssertNotEqual(row.tone, .bad,
                          "a platform that will not say is not a network fault")
    }

    func testAPresentResolverIsNamed() {
        let d = Diagnostics(ssid: "TravelRouter", dhcpResolver: .address("10.99.0.1"))
        let row = d.rows().first { $0.label == "Network" }!
        XCTAssertEqual(row.value, "TravelRouter")
        XCTAssertEqual(row.hint, "DNS from DHCP: 10.99.0.1")
    }

    // MARK: - failure kinds are named, not "failed"

    func testEachFailureKindSaysSomethingDifferent() {
        let kinds: [DiagnosticFailure] = [
            .noResolverOffered, .nameNotResolved("mdm.invalid"),
            .timedOut(seconds: 12), .tls("bad cert"), .http(status: 401),
            .refused(reason: "nope"), .noRoute,
        ]
        let summaries = Set(kinds.map(\.summary))
        XCTAssertEqual(summaries.count, kinds.count,
                       "two failure kinds sharing a sentence makes the screen useless")
        XCTAssertTrue(DiagnosticFailure.http(status: 401).summary.contains("401"),
                      "a 401 and a 404 send you to different places, so the status must survive")
    }

    // MARK: - staleness

    func testAnOldMeasurementSaysHowOldAndAsksForARefresh() {
        let now = Date()
        let d = Diagnostics(measuredAt: now.addingTimeInterval(-300))
        let row = d.rows(now: now).first { $0.label == "Measured" }!
        XCTAssertEqual(row.value, "300s ago")
        XCTAssertEqual(row.hint, "tap refresh - these may have moved")
    }

    func testAFreshMeasurementDoesNotNagg() {
        let now = Date()
        let d = Diagnostics(measuredAt: now.addingTimeInterval(-2))
        let row = d.rows(now: now).first { $0.label == "Measured" }!
        XCTAssertEqual(row.value, "just now")
        XCTAssertNil(row.hint)
    }

    func testAStaleCheckInIsRedAndSaysSo() {
        let now = Date()
        let d = Diagnostics(lastCheckIn: now.addingTimeInterval(-3600))
        let row = d.rows(now: now).first { $0.label == "Last check-in" }!
        XCTAssertEqual(row.tone, .bad)
        XCTAssertEqual(row.value, "60 min ago")
    }

    // MARK: - the happy path still reads well

    func testCarryingSaysCarrying() {
        let d = Diagnostics(legName: "iphone", carrying: true,
                            lastAnnounce: .ok(detail: nil),
                            mdm: .ok(detail: nil),
                            tailnet: .direct(nodeName: "iphone"))
        XCTAssertEqual(d.headline, "Carrying")
        let bond = d.rows().first { $0.label == "Bond" }!
        XCTAssertEqual(bond.tone, .good)
        XCTAssertEqual(bond.hint, "known to the router as iphone")
    }

    func testReachableOnlyHereIsItsOwnHeadline() {
        let d = Diagnostics(mdm: .ok(detail: nil), tailnet: .viaRouter(host: "travel-router"))
        XCTAssertEqual(d.headline, "Reachable, but only on this network")
    }

    func testByteFormattingIsReadable() {
        XCTAssertEqual(Diagnostics.humanBytes(512), "512 B")
        XCTAssertEqual(Diagnostics.humanBytes(2048), "2.0 KB")
        XCTAssertEqual(Diagnostics.humanBytes(16_818_685), "16 MB")
    }

    // MARK: - carrying matches RelayVerdict (#710)

    /// Diagnostics must say "carrying" for the exact same verdict the Relay
    /// screen calls Carrying, and for no other.
    func testDiagnosticsCarryingMatchesEveryRelayVerdict() throws {
        for verdict in RelayVerdict.allCasesForCopyReview {
            let d = Diagnostics().withRelay(verdict: verdict, legName: "relay-3f9a")
            let bond = try XCTUnwrap(d.rows().first { $0.label == "Bond" })
            XCTAssertEqual(bond.hint, "known to the router as relay-3f9a")
            if verdict == .carrying {
                XCTAssertEqual(verdict.headline, "Carrying")
                XCTAssertEqual(d.headline, "Carrying")
                XCTAssertEqual(bond.value, "carrying")
                XCTAssertEqual(bond.tone, .good)
            } else {
                XCTAssertNotEqual(verdict.headline, "Carrying",
                                  "\(verdict) shares the Carrying headline")
                XCTAssertEqual(bond.value, "not carrying",
                               "\(verdict) must not read as carrying in Diagnostics")
                XCTAssertEqual(bond.tone, .unknown)
            }
        }
    }

    func testDiagnosticsAndRelayVerdictAgreeFromTheSameReport() throws {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        var carryingStats = CellularRelay.Stats()
        carryingStats.cellularReady = true
        carryingStats.upDatagrams = 12
        carryingStats.lastRouterInboundAt = now.addingTimeInterval(-1)
        let fresh = RelayStatus(stats: carryingStats, updatedAt: now)

        let carryingVerdict = RelayVerdict.evaluate(run: .running, report: fresh, now: now)
        let carryingDiag = Diagnostics().withRelay(verdict: carryingVerdict, legName: "relay-3f9a")
        XCTAssertEqual(carryingVerdict.headline, "Carrying")
        XCTAssertEqual(carryingDiag.headline, "Carrying")
        XCTAssertEqual(try XCTUnwrap(carryingDiag.rows(now: now).first { $0.label == "Bond" }),
                       DiagnosticRow(label: "Bond", value: "carrying", tone: .good,
                                     hint: "known to the router as relay-3f9a"))

        // Any condition that stops the Relay screen from saying Carrying also
        // turns the Diagnostics Bond row off.
        var idleStats = CellularRelay.Stats()
        idleStats.cellularReady = true
        let unmeasured = RelayStatus(stats: idleStats, updatedAt: now)
        let nonCarryingVerdicts: [(String, RelayVerdict)] = [
            ("relay is off", RelayVerdict.evaluate(run: .off, report: fresh, now: now)),
            ("report is stale", RelayVerdict.evaluate(run: .running, report: fresh,
                                                      now: now.addingTimeInterval(60))),
            ("router sees nothing", RelayVerdict.evaluate(run: .running, report: fresh, now: now,
                                                          routerSeesNothing: true)),
            // A missing token costs the headline only when the extension
            // proves nothing: the measured count is the whole proof (#880),
            // so no token with nothing measured still reads No token.
            ("missing token, nothing measured",
             RelayVerdict.evaluate(run: .running, report: unmeasured, now: now, hasToken: false)),
        ]
        for (why, verdict) in nonCarryingVerdicts {
            let d = Diagnostics().withRelay(verdict: verdict, legName: "relay-3f9a")
            let bond = try XCTUnwrap(d.rows(now: now).first { $0.label == "Bond" })
            XCTAssertEqual(bond.value, "not carrying", why)
        }

        // The other half of the same rule: measured forwarding carries the
        // headline with no token at all, and Diagnostics reads it as carrying.
        let tokenless = RelayVerdict.evaluate(run: .running, report: fresh, now: now,
                                              hasToken: false)
        XCTAssertEqual(tokenless, .carrying)
        let tokenlessDiag = Diagnostics().withRelay(verdict: tokenless, legName: "relay-3f9a")
        XCTAssertEqual(tokenlessDiag.headline, "Carrying")
        XCTAssertEqual(try XCTUnwrap(tokenlessDiag.rows(now: now).first { $0.label == "Bond" }),
                       DiagnosticRow(label: "Bond", value: "carrying", tone: .good,
                                     hint: "known to the router as relay-3f9a"))
    }

    func testWithRelayPreservesOtherMeasurementsAndIgnoresBlankLegName() throws {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let measured = Diagnostics(
            mdm: .ok(detail: nil),
            tailnet: .direct(nodeName: "iphone"),
            ssid: "Guest",
            measuredAt: now
        )
        let applied = measured.withRelay(verdict: .carrying, legName: "relay-3f9a")
        XCTAssertEqual(applied.ssid, "Guest")
        XCTAssertEqual(applied.mdm, .ok(detail: nil))
        XCTAssertEqual(applied.tailnet, .direct(nodeName: "iphone"))
        XCTAssertEqual(applied.measuredAt, now)
        XCTAssertTrue(applied.carrying)
        XCTAssertEqual(applied.legName, "relay-3f9a")

        let unnamed = Diagnostics().withRelay(verdict: .carrying, legName: "   ")
        XCTAssertNil(unnamed.legName)
        XCTAssertNil(try XCTUnwrap(unnamed.rows(now: now).first { $0.label == "Bond" }).hint)
    }
}

/// The range check that decides "this phone is on the tailnet".
///
/// Lives in the Kit precisely so these cases exist: an off-by-one octet would
/// classify a hotel's 100.130.4.5 as a tailnet address and the screen would
/// confidently report direct tailnet access on a phone that has none.
final class TailnetAddressTests: XCTestCase {
    func testTheCgnatRangeIsRecognised() {
        XCTAssertTrue(TailnetAddress.isTailnetV4("100.64.0.1"))
        XCTAssertTrue(TailnetAddress.isTailnetV4("100.127.255.254"))
        XCTAssertTrue(TailnetAddress.isTailnetV4("100.64.100.2"))
    }

    func testAddressesJustOutsideTheRangeAreRejected() {
        XCTAssertFalse(TailnetAddress.isTailnetV4("100.63.255.255"), "below 100.64")
        XCTAssertFalse(TailnetAddress.isTailnetV4("100.128.0.1"),
                       "100.128/9 is ordinary public space, not CGNAT")
    }

    func testUnrelatedAddressesAreRejected() {
        for ip in ["192.168.98.1", "10.99.0.1", "192.0.2.2", "", "100", "not.an.ip.x"] { // leak-guard-allow: made-up LAN address
            XCTAssertFalse(TailnetAddress.isTailnetV4(ip), "\(ip) is not a tailnet address")
        }
    }

    /// Zippie's own packet tunnel is also a utun. The range check is the only
    /// thing keeping the two apart, so it is not incidental.
    func testZippiesOwnTunnelAddressIsNotMistakenForTailscale() {
        XCTAssertFalse(TailnetAddress.isTailnetV4("192.0.2.2"))
    }
}
