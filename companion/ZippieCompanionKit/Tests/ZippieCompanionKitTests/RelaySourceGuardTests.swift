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

    func testOnlyRecoveredRouterErrorsClearOnInboundTraffic() {
        var stats = CellularRelay.Stats()
        for message in ["router receive: cancelled", "refused a non-local source"] {
            stats.lastError = message
            stats.receivedRouterDatagram(at: Date())
            XCTAssertNil(stats.lastError)
        }
        stats.lastError = "cellular: offline"
        stats.receivedRouterDatagram(at: Date())
        XCTAssertEqual(stats.lastError, "cellular: offline")
    }

    func testSuccessfulSendsClearOnlyTheirOwnDirection() {
        var stats = CellularRelay.Stats()
        stats.lastError = "down: unavailable"
        stats.sentDatagram(upstream: true)
        XCTAssertEqual(stats.lastError, "down: unavailable")
        stats.sentDatagram(upstream: false)
        XCTAssertNil(stats.lastError)
        for message in ["up: unavailable", "dropped upstream: cellular not ready"] {
            stats.lastError = message
            stats.sentDatagram(upstream: false)
            XCTAssertEqual(stats.lastError, message)
            stats.sentDatagram(upstream: true)
            XCTAssertNil(stats.lastError)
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
        for ip in ["10.99.0.1", "192.168.8.1", "172.16.0.1", "172.31.255.254",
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
}
