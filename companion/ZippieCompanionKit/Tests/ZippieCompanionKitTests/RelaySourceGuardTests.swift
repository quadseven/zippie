import Network
import XCTest
@testable import ZippieCompanionKit

/// The relay is a DUMB HOP by design - it never parses a frame, so it cannot
/// authenticate what it carries. Restricting WHO may talk to it is the only
/// layer available, and these pin it.
///
/// Both holes below were live in the shipped build until 2026-08-05, found by
/// a commit security review.
final class RelaySourceGuardTests: XCTestCase {

    private func endpoint(_ ip: String, _ port: UInt16 = 51999) -> NWEndpoint {
        .hostPort(host: .ipv4(IPv4Address(ip)!), port: NWEndpoint.Port(rawValue: port)!)
    }

    func testOnlyTheSameLocalAddressCanChangePortsBeforeFiveSeconds() {
        let live = endpoint("127.0.0.1", 40000)
        let restarted = endpoint("127.0.0.1", 40001)
        let other = endpoint("127.0.0.2", 40001)
        XCTAssertTrue(CellularRelay.canAdoptRouter(restarted, current: live, idle: 0))
        XCTAssertFalse(CellularRelay.canAdoptRouter(other, current: live, idle: 4.999))
        XCTAssertTrue(CellularRelay.canAdoptRouter(other, current: live, idle: 5))
        XCTAssertFalse(CellularRelay.canAdoptRouter(endpoint("203.0.113.1"), current: live, idle: 6))
    }

    func testOnlyRecoveredRouterErrorsSettleOnInboundTraffic() {
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)
        let settled = t0.addingTimeInterval(RelayFaults.settleInterval)
        for (source, message) in [(FaultSource.lanReceive, "router receive: cancelled"),
                                  (FaultSource.routerSource, "refused a non-local source")] {
            var faults = RelayFaults()
            faults.failed(source, message: message, at: t0)
            faults.receivedRouterDatagram()
            XCTAssertEqual(RelayFaults.current(faults.snapshot(at: t0.addingTimeInterval(1))), message)
            XCTAssertNil(RelayFaults.current(faults.snapshot(at: settled)))
        }
        var faults = RelayFaults()
        faults.failed(.cellular, message: "cellular: offline", at: t0)
        faults.receivedRouterDatagram()
        XCTAssertEqual(RelayFaults.current(faults.snapshot(at: settled)), "cellular: offline")
    }

    func testSuccessfulSendsSettleOnlyTheirOwnDirection() {
        let t0 = Date(timeIntervalSince1970: 1_700_000_000)
        let settled = t0.addingTimeInterval(RelayFaults.settleInterval)
        var downFaults = RelayFaults()
        downFaults.failed(.lanSend, message: "down: unavailable", at: t0)
        downFaults.sentDatagram(upstream: true)
        XCTAssertEqual(RelayFaults.current(downFaults.snapshot(at: settled)), "down: unavailable")
        downFaults.sentDatagram(upstream: false)
        XCTAssertEqual(RelayFaults.current(downFaults.snapshot(at: t0.addingTimeInterval(1))), "down: unavailable")
        XCTAssertNil(RelayFaults.current(downFaults.snapshot(at: settled)))

        for message in ["up: unavailable", "dropped upstream: cellular not ready"] {
            var upFaults = RelayFaults()
            upFaults.failed(.cellSend, message: message, at: t0)
            upFaults.sentDatagram(upstream: false)
            XCTAssertEqual(RelayFaults.current(upFaults.snapshot(at: settled)), message)
            upFaults.sentDatagram(upstream: true)
            XCTAssertEqual(RelayFaults.current(upFaults.snapshot(at: t0.addingTimeInterval(1))), message)
            XCTAssertNil(RelayFaults.current(upFaults.snapshot(at: settled)))
        }
    }

    /// OPEN RELAY. On any wifi the phone joins, a stranger could send a
    /// datagram and have it forwarded over the user's CELLULAR to the home
    /// endpoint - their bytes, your data plan, your home transport.
    func testAPublicSourceIsNotAPlausibleRouter() {
        for ip in ["8.8.8.8", "1.1.1.1", "203.0.113.9", "100.64.100.1"] {
            XCTAssertFalse(
                CellularRelay.isLocalEndpoint(endpoint(ip)),
                "\(ip) was accepted as a router; the relay would forward a "
                    + "stranger's traffic over the user's cellular")
        }
    }

    /// 100.64.0.0/10 is excluded deliberately even though a carrier may hand it
    /// out: the ROUTER is never reached over carrier space, and that range is
    /// shared with the tailnet (ADR 0022).
    func testCarrierCgnatIsExcluded() {
        XCTAssertFalse(CellularRelay.isLocalEndpoint(endpoint("100.64.0.1")))
        XCTAssertFalse(CellularRelay.isLocalEndpoint(endpoint("100.127.255.254")))
    }

    func testLanSourcesAreAccepted() {
        for ip in ["10.99.0.1", "192.168.99.1", "172.16.0.1", "172.31.255.254", // leak-guard-allow: made up, the test needs a private one
                   "169.254.1.1", "127.0.0.1"] {
            XCTAssertTrue(
                CellularRelay.isLocalEndpoint(endpoint(ip)),
                "\(ip) is a plausible router address and was refused")
        }
    }

    /// The boundaries of 172.16.0.0/12 are the ones people get wrong.
    func testTheAwkwardPrivateRangeBoundaries() {
        XCTAssertFalse(CellularRelay.isLocalEndpoint(endpoint("172.15.255.255")))
        XCTAssertTrue(CellularRelay.isLocalEndpoint(endpoint("172.16.0.0")))
        XCTAssertTrue(CellularRelay.isLocalEndpoint(endpoint("172.31.255.255")))
        XCTAssertFalse(CellularRelay.isLocalEndpoint(endpoint("172.32.0.0")))
    }

    func testNonIpv4EndpointsAreRefused() {
        XCTAssertFalse(CellularRelay.isLocalEndpoint(.service(
            name: "x", type: "_x._udp", domain: "local", interface: nil)))
    }

    private func refusedRelay() -> CellularRelay {
        CellularRelay(config: .init(listenPort: 51_901, homeHost: "127.0.0.1",
                                    budget: DataBudget(dailyBytes: 1, monthlyBytes: 1)))
    }

    private func refuse(_ relay: CellularRelay, _ ip: String, at now: Date) async -> CellularRelay.Stats {
        await relay.testRefuseRouter(endpoint(ip), at: now)
        return await relay.testCurrentStats(at: now)
    }

    /// The refused count the relay screen shows rises only for senders that
    /// are not the router (#734). A public source is refused and named, and
    /// because it is not even local it also raises the fault the screen
    /// carries as an error - a stranger's datagram is an intrusion, not a
    /// network quirk. (That the fault stays despite cellular becoming ready
    /// again is RelayFaultsTests' `testCellularBecomingReadyDoesNotClear...`.)
    func testARefusedPublicSenderRaisesTheShownCountAndTheFault() async {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let stats = await refuse(refusedRelay(), "203.0.113.7", at: now)
        XCTAssertEqual(stats.rejectedSources, 1)
        XCTAssertEqual(stats.refusedSource, "ipv4")
        XCTAssertEqual(stats.lastError, "refused a non-local source")
    }

    /// A plausible local source that tries to take a live router's place is
    /// counted - it is still not the router - but raises no fault: a second
    /// device on the LAN is a quirk to watch, not an intrusion to alarm over.
    /// The refusal side of "the router's own address takes over at once"
    /// without a count is the listener test's `rejectedSources == 0` in
    /// CellularRelayListenerHealthTests.
    func testARefusedPlausibleLocalSenderRaisesTheCountButNotTheFault() async {
        let now = Date(timeIntervalSince1970: 1_700_000_000)
        let stats = await refuse(refusedRelay(), "169.254.1.1", at: now)
        XCTAssertEqual(stats.rejectedSources, 1)
        XCTAssertEqual(stats.refusedSource, "ipv4")
        XCTAssertNil(stats.lastError)
    }
}
