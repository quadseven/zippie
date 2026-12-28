import Network
import XCTest
@testable import ZippieCompanionKit

final class ClientRouteRecoveryTests: XCTestCase {
    private let start: TimeInterval = 1_000

    func testAWallClockStepDoesNotExtendTheTenSecondOutage() throws {
        var recovery = ClientRouteRecovery()
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil]), uptime: start), .capturing)
        // The observed age from the datapath and system uptime are independent
        // of the wall clock. Even an hour's step back must not add an hour here.
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil]), uptime: start + 9), .capturing)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil]), uptime: start + 10), .released)
    }

    func testAPacketArrivesAfterALoopbackReadError() {
        var reads = 0
        var retries = 0
        var packets: [Data] = []
        let packet = Data([0x60, 0x01])
        // The first read fails. No new data can arrive until a second read
        // has actually been requested. A stop at the third read ends the loop.
        var next: (() -> Void)?
        func read() {
            reads += 1
            if reads > 2 { return }
            ClientDatagramReader.received(reads == 1 ? nil : packet,
                                          error: reads == 1 ? .posix(.EINTR) : nil,
                                          deliver: { packets.append($0) },
                                          readNext: { read() },
                                          retry: { _ in
                                              retries += 1
                                              next = read
                                          })
        }
        read()
        XCTAssertTrue(packets.isEmpty)
        XCTAssertEqual(reads, 1)
        next?()
        next = nil
        XCTAssertEqual(reads, 3)
        XCTAssertEqual(retries, 1)
        XCTAssertEqual(packets, [packet])
    }

    private func sample(_ ages: [Double?]) -> String {
        let paths = Dictionary(uniqueKeysWithValues: ages.enumerated().map {
            (String($0.offset), ["rx_age_s": $0.element.map { $0 as Any } ?? NSNull()])
        })
        let data = try! JSONSerialization.data(withJSONObject: ["paths": paths],
                                               options: [.fragmentsAllowed])
        return String(decoding: data, as: UTF8.self)
    }

    func testUnreachableClientReleasesRoutesAndKeepsAUsablePhoneRoute() throws {
        var recovery = ClientRouteRecovery()
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil, nil]), uptime: start), .capturing)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil, nil]),
                                        uptime: start + 10), .released)
        XCTAssertFalse(recovery.shouldCapture)
    }

    func testAReplyRestoresFullTunnelWithoutUserAction() throws {
        var recovery = ClientRouteRecovery()
        _ = try recovery.observe(statsJSON: sample([nil]), uptime: start)
        _ = try recovery.observe(statsJSON: sample([nil]), uptime: start + 10)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([0.1]),
                                        uptime: start + 12), .capturing)
        XCTAssertTrue(recovery.shouldCapture)
    }

    func testOneAnsweredPathKeepsRoutesDespiteAnotherDeadPath() throws {
        var recovery = ClientRouteRecovery()
        _ = try recovery.observe(statsJSON: sample([nil, 0.1]), uptime: start)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([nil, 0.2]),
                                        uptime: start + 30), .capturing)
    }

    func testOldRepliesDoNotKeepThePhoneBlackholed() throws {
        var recovery = ClientRouteRecovery()
        _ = try recovery.observe(statsJSON: sample([6]), uptime: start)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([16]),
                                        uptime: start + 10), .released)
    }

    func testNoAttachedPathAlsoReleasesRoutes() throws {
        var recovery = ClientRouteRecovery()
        _ = try recovery.observe(statsJSON: sample([]), uptime: start)
        XCTAssertEqual(try recovery.observe(statsJSON: sample([]),
                                            uptime: start + 10), .released)
    }

    func testReleasedStateIsVisibleAcrossProcessesAndClearsOnStop() {
        let suite = UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        ClientProtectionStore.write(.released, to: defaults)
        XCTAssertTrue(ClientProtectionStore.isReleased(from: defaults))
        ClientProtectionStore.clear(from: defaults)
        XCTAssertFalse(ClientProtectionStore.isReleased(from: defaults))
        defaults.removePersistentDomain(forName: suite)
    }

    func testMalformedOrMissingStatsCannotClaimReachability() {
        var recovery = ClientRouteRecovery()
        XCTAssertThrowsError(try recovery.observe(statsJSON: "{}", uptime: start))
        XCTAssertThrowsError(try recovery.observe(statsJSON: "broken", uptime: start))
        XCTAssertEqual(recovery.state, .capturing)
    }
}
