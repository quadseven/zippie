import XCTest
@testable import ZippieCompanionKit

final class ConsoleSettingsTests: XCTestCase {
    func testFreshInstallAndExplicitSettings() throws {
        let name = UUID().uuidString
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        let settings = ConsoleSettings(store: store)
        XCTAssertTrue(settings.candidates.isEmpty)
        settings.lanHost = " 10.99.42.17:9443 " // leak-guard-allow: synthetic private endpoint for LAN validation
        settings.remoteURL = "https://console.invalid/api/status"
        XCTAssertEqual(settings.candidates.map(\.url), [
            "https://10.99.42.17:9443/api/status", // leak-guard-allow: synthetic private endpoint for LAN validation
            "https://console.invalid/api/status"
        ])
        XCTAssertEqual(settings.candidates.map(\.isLocal), [true, false])
        XCTAssertEqual(store.string(forKey: "consoleLANHost"), "10.99.42.17:9443") // leak-guard-allow: synthetic private endpoint for LAN validation
        XCTAssertEqual(store.string(forKey: "consoleURL"), "https://console.invalid/api/status")
        settings.lanHost = "203.0.113.1:9443"
        settings.remoteURL = "http://console.invalid/api/status"
        XCTAssertEqual(settings.candidates.count, 2)
        store.set("203.0.113.1:9443", forKey: "consoleLANHost")
        store.set("http://console.invalid/api/status", forKey: "consoleURL")
        XCTAssertTrue(settings.candidates.isEmpty)
    }

    func testBootstrapRequiresAPrivateListenerAndCompletePin() throws {
        let lan = "10.99.42.17" // leak-guard-allow: synthetic private endpoint for LAN validation
        let json = """
        {"version":1,"consoleLanHost":"\(lan):9443","consoleUrl":"https://console.invalid/api/status",
         "consoleSpkiSha256":"ZgYDZHo+HCK4pCvxqbdMIijYbtJf3AiUyxL/keWQ/Wg=",
         "homeHost":"home.invalid","homePort":51902,"listenPort":51999}
        """
        let setup = try XCTUnwrap(ConsoleSettings.Bootstrap(json))
        XCTAssertEqual(setup.consoleLanHost, "10.99.42.17:9443") // leak-guard-allow: synthetic private endpoint for LAN validation
        XCTAssertEqual(setup.homePort, 51902)
        XCTAssertEqual(setup.rejoinNetworks(existing: ["Road WiFi"], sameRouter: true), ["Road WiFi"])
        XCTAssertEqual(setup.rejoinNetworks(existing: ["Road WiFi"], sameRouter: false), [])
        let scoped = json.replacingOccurrences(of: "\"listenPort\":51999", with:
            "\"listenPort\":51999,\"routerSSIDs\":[\" Road WiFi \" ,\"Road WiFi\",\"Road Guest\",\"\"]")
        let decoded = try XCTUnwrap(ConsoleSettings.Bootstrap(scoped))
        XCTAssertEqual(decoded.rejoinNetworks(existing: ["Old WiFi"], sameRouter: false),
                       ["Road WiFi", "Road Guest"])
        let empty = json.replacingOccurrences(of: "\"listenPort\":51999", with:
            "\"listenPort\":51999,\"routerSSIDs\":[]")
        XCTAssertEqual(try XCTUnwrap(ConsoleSettings.Bootstrap(empty))
            .rejoinNetworks(existing: ["Road WiFi"], sameRouter: true), [])
        for bad in ["203.0.113.1", "fd::@example.invalid", "localhost/path"] {
            XCTAssertNil(ConsoleSettings.Bootstrap(json.replacingOccurrences(of: lan, with: bad)))
        }
        XCTAssertNil(ConsoleSettings.Bootstrap(json.replacingOccurrences(of: "ZgYD", with: "")))
        XCTAssertNil(ConsoleSettings.Bootstrap(json.replacingOccurrences(of: "https:", with: "http:")))
    }
}
