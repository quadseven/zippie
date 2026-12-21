import XCTest
@testable import ZippieCompanionKit

final class RelayAnnouncementIssueTests: XCTestCase {
    private var profile: RelayConfiguration {
        var config = RelayConfiguration(homeHost: "home.invalid")
        config.consoleHost = "localhost:8788"
        config.legName = "phone"
        return config
    }

    func testMissingCredentialExplainsTheNextActionWithoutStoppingStaticForwarding() throws {
        var config = profile
        for blank in ["", " \n "] {
            config.announceToken = blank
            XCTAssertTrue(config.isUsable)
            XCTAssertNil(config.announceConfig)
            let issue = try XCTUnwrap(config.announcementIssue)
            XCTAssertEqual(issue.headline, "Not announcing: no token")
            XCTAssertTrue(issue.detail.contains("Pair and start"))
            XCTAssertTrue(issue.detail.contains("restart"))
        }
    }

    func testSavingAnAppCredentialDoesNotChangeTheRunningProfile() throws {
        var config = profile
        var previous = config.providerConfiguration
        previous.removeValue(forKey: "announceToken")
        config.announceToken = UUID().uuidString
        let running = try XCTUnwrap(RelayConfiguration(providerConfiguration: previous))
        XCTAssertEqual(running.announcementIssue, .missingToken)
        let next = try XCTUnwrap(RelayConfiguration(providerConfiguration: config.providerConfiguration))
        XCTAssertNil(next.announcementIssue)
        XCTAssertNotNil(next.announceConfig)
    }

    func testOtherIncompleteFieldsRemainDistinctAndNeverPrintTheCredential() throws {
        var config = profile
        config.announceToken = UUID().uuidString
        config.consoleHost = "   "
        let issue = try XCTUnwrap(config.announcementIssue)
        XCTAssertEqual(issue, .missingConsole)
        XCTAssertFalse((issue.headline + issue.detail).contains(config.announceToken))
        XCTAssertNil(config.announceConfig)
        config.consoleHost = profile.consoleHost
        config.legName = ""
        XCTAssertEqual(config.announcementIssue, .missingIdentity)
        XCTAssertNil(config.announceConfig)
        config.legName = profile.legName
        config.listenPort = 0
        XCTAssertEqual(config.announcementIssue, .missingPort)
        XCTAssertNil(config.announceConfig)
    }

    func testAnAbsentOrBlankProfileNeverBorrowsTheNextStartsToken() {
        var installed: RelayConfiguration?
        var next = profile
        next.announceToken = UUID().uuidString
        XCTAssertFalse(installed?.hasAnnouncementToken ?? false)
        installed = profile
        XCTAssertFalse(installed?.hasAnnouncementToken ?? false)
        installed?.announceToken = "  \n"
        XCTAssertFalse(installed?.hasAnnouncementToken ?? false)
        installed = next
        XCTAssertTrue(installed?.hasAnnouncementToken ?? false)
    }
}
