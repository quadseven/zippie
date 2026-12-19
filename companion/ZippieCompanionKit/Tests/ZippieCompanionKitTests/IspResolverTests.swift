import XCTest
import Network
@testable import ZippieCompanionKit

/// A route that answers from a script and records what it was asked, in order.
/// `hang` makes it never answer, the way a dead resolver behaves.
final class ScriptedRoute: IspRoute, @unchecked Sendable {
    private let lock = NSLock()
    private var script: [String: [String]] = [:]
    private var asked: [String] = []
    private var hangs: Bool

    init(hang: Bool = false) { hangs = hang }

    static func key(_ type: UInt16, _ name: String) -> String { "\(type) \(name)" }

    func answer(_ type: UInt16, _ name: String, _ values: [String]?) {
        lock.withLock { script[Self.key(type, name)] = values }
    }

    var log: [String] { lock.withLock { asked } }

    func query(name: String, type: UInt16) async -> [String] {
        let key = Self.key(type, name)
        let (hang, values) = lock.withLock { () -> (Bool, [String]) in
            asked.append(key)
            return (hangs, script[key] ?? [])
        }
        if hang {
            // Cooperative: a cancelled query ends at once, as a real one must.
            try? await Task.sleep(nanoseconds: 30_000_000_000)
            return []
        }
        return values
    }
}

final class IspResolverTests: XCTestCase {
    private let publicIP = "myip.opendns.com"
    private let ip1 = "203.0.113.9"
    private let ip2 = "203.0.113.10"

    private func ptrName(_ ip: String) -> String { IspDns.reversed(ip, suffix: "in-addr.arpa") }
    private func originName(_ ip: String) -> String { IspDns.reversed(ip, suffix: "origin.asn.cymru.com") }
    private func a() -> UInt16 { IspDns.typeA }
    private func ptr() -> UInt16 { IspDns.typePTR }
    private func txt() -> UInt16 { IspDns.typeTXT }

    private func resolver(_ route: ScriptedRoute, deadline: Double = 2) -> IspResolver {
        IspResolver(route: route, queryDeadline: deadline, refreshInterval: 3600)
    }

    private func cymru(_ route: ScriptedRoute, ip: String) {
        route.answer(txt(), originName(ip), ["64496 | 203.0.113.0/24 | US | arin | 2001-02-03"])
        route.answer(txt(), "AS64496.asn.cymru.com",
                     ["64496 | US | arin | 2001-02-03 | EXAMPLE-NET - Example Network, US"])
    }

    // MARK: - order

    func testReverseDnsRunsBeforeTeamCymruAndTeamCymruIsSkippedWhenItNamesTheProvider() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        cymru(route, ip: ip1)
        let r = resolver(route)
        await r.refresh()

        XCTAssertEqual(r.name(), "Example-Broadband")
        XCTAssertEqual(route.log, [
            ScriptedRoute.key(a(), publicIP),
            ScriptedRoute.key(ptr(), ptrName(ip1)),
        ], "Team Cymru must not be asked when reverse DNS already named the provider")
    }

    func testTeamCymruIsTheFallbackWhenReverseDnsNamesNoProvider() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["9.113.0.203.in-addr.arpa"])
        cymru(route, ip: ip1)
        let r = resolver(route)
        await r.refresh()

        XCTAssertEqual(r.name(), "EXAMPLE-NET - Example Network, US")
        XCTAssertEqual(route.log, [
            ScriptedRoute.key(a(), publicIP),
            ScriptedRoute.key(ptr(), ptrName(ip1)),
            ScriptedRoute.key(txt(), originName(ip1)),
            ScriptedRoute.key(txt(), "AS64496.asn.cymru.com"),
        ])
    }

    func testARecordAboutAnotherPrefixIsNotAName() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(txt(), originName(ip1), ["64496 | 198.51.100.0/24 | US | arin | 2001-02-03"])
        route.answer(txt(), "AS64496.asn.cymru.com",
                     ["64496 | US | arin | 2001-02-03 | EXAMPLE-NET - Example Network, US"])
        let r = resolver(route)
        await r.refresh()
        XCTAssertNil(r.name())
        XCTAssertFalse(route.log.contains(ScriptedRoute.key(txt(), "AS64496.asn.cymru.com")),
                       "an origin record that does not vouch for the address is not followed")
    }

    // MARK: - cache

    func testAKnownPublicIpIsNotLookedUpAgain() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        let r = resolver(route)
        await r.refresh()
        await r.refresh()
        await r.refresh()

        XCTAssertEqual(r.name(), "Example-Broadband")
        XCTAssertEqual(route.log.filter { $0 == ScriptedRoute.key(ptr(), ptrName(ip1)) }.count, 1)
        XCTAssertEqual(route.log.filter { $0 == ScriptedRoute.key(a(), publicIP) }.count, 3,
                       "the public IP itself is re-read every round: that is how a change is seen")
    }

    func testAChangedPublicIpDropsTheOldNameAndAnUnnamedOneStaysUnnamed() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        let r = resolver(route)
        await r.refresh()
        XCTAssertEqual(r.name(), "Example-Broadband")

        route.answer(a(), publicIP, [ip2])   // a new uplink with nothing to name it
        await r.refresh()
        XCTAssertNil(r.name(), "yesterday's provider must not stay on today's address")

        route.answer(a(), publicIP, [ip1])   // back on the first one
        await r.refresh()
        XCTAssertEqual(r.name(), "Example-Broadband")
        XCTAssertEqual(route.log.filter { $0 == ScriptedRoute.key(ptr(), ptrName(ip1)) }.count, 1,
                       "the first address is remembered by its address")
    }

    func testAFailedPublicIpLookupClearsTheNameBecauseTheRouteIsGone() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        let r = resolver(route)
        await r.refresh()
        XCTAssertNotNil(r.name())

        route.answer(a(), publicIP, nil)     // cellular went away
        await r.refresh()
        XCTAssertNil(r.name())
    }

    func testAFailedNameLookupIsNotRememberedAsNoName() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        let r = resolver(route)
        await r.refresh()
        XCTAssertNil(r.name())

        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        await r.refresh()
        XCTAssertEqual(r.name(), "Example-Broadband", "a blip must not blank an address for good")
    }

    func testStoppingForgetsTheName() async {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        let r = resolver(route)
        await r.refresh()
        r.stop()
        XCTAssertNil(r.name())
    }

    // MARK: - slow or failed DNS

    /// The name is read on the announce path, so reading it must never wait.
    func testReadingTheNameNeverWaitsOnAHungResolver() async {
        let route = ScriptedRoute(hang: true)
        let r = resolver(route, deadline: 30)
        r.start()
        defer { r.stop() }

        let began = Date()
        for _ in 0..<1000 { XCTAssertNil(r.name()) }
        XCTAssertLessThan(Date().timeIntervalSince(began), 1.0)
    }

    func testAHungQueryIsGivenUpOnAtItsDeadline() async {
        let route = ScriptedRoute(hang: true)
        let r = resolver(route, deadline: 0.05)
        let began = Date()
        await r.refresh()
        XCTAssertLessThan(Date().timeIntervalSince(began), 5.0, "a hung resolver pinned the refresh")
        XCTAssertNil(r.name())
        XCTAssertEqual(route.log, [ScriptedRoute.key(a(), publicIP)],
                       "with no public IP there is nothing further to look up")
    }

    func testTheLoopKeepsRefreshingOnItsOwn() async throws {
        let route = ScriptedRoute()
        route.answer(a(), publicIP, [ip1])
        route.answer(ptr(), ptrName(ip1), ["cust-1.example-broadband.net"])
        let r = IspResolver(route: route, queryDeadline: 2, refreshInterval: 0.05)
        r.start()
        defer { r.stop() }

        for _ in 0..<100 where r.name() == nil { try await Task.sleep(nanoseconds: 50_000_000) }
        XCTAssertEqual(r.name(), "Example-Broadband")
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertGreaterThan(route.log.filter { $0 == ScriptedRoute.key(a(), publicIP) }.count, 1,
                             "discovery must repeat without anyone asking it to")
    }

    // MARK: - the interface

    /// ACCEPTANCE: discovery uses the active cellular network, not Wi-Fi and not
    /// the default route. `NWParameters` with no required type is the default
    /// route, so the requirement itself is what is being proven.
    func testEveryQueryIsPinnedToCellularAndForbiddenFromWifiAndTheDefaultRoute() {
        let params = CellularDnsRoute.parameters()
        XCTAssertEqual(params.requiredInterfaceType, .cellular)
        XCTAssertNotEqual(params.requiredInterfaceType, .wifi)
        let prohibited = params.prohibitedInterfaceTypes ?? []
        XCTAssertTrue(prohibited.contains(.wifi))
        XCTAssertTrue(prohibited.contains(.wiredEthernet))
        XCTAssertFalse(prohibited.contains(.cellular))
        XCTAssertEqual(CellularDnsRoute.resolverPort, 53)
    }
}
