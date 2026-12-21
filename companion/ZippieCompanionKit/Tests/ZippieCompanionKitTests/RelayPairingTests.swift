import XCTest
@testable import ZippieCompanionKit

final class RelayPairingTests: XCTestCase {
    func testOnlyAnUnchangedPairedRouterCanReuseTheStoredToken() throws {
        let name = UUID().uuidString
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        let saved = ConsoleSettings(store: store)
        let form = RelayPairing(host: "localhost:8788", pin: "", remote: "")
        XCTAssertTrue(form.needsToken(saved: saved, hasToken: false))
        XCTAssertTrue(form.needsToken(saved: saved, hasToken: true))
        saved.lanHost = "localhost:8788"
        XCTAssertTrue(form.needsToken(saved: saved, hasToken: false))
        XCTAssertFalse(form.needsToken(saved: saved, hasToken: true))
        saved.pin = Data(repeating: 1, count: 32).base64EncodedString()
        XCTAssertTrue(form.needsToken(saved: saved, hasToken: true))
    }

    func testOneConfirmationSavesBeforeStartAndRefusesAFailedWrite() throws {
        let name = UUID().uuidString
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        let saved = ConsoleSettings(store: store)
        let form = RelayPairing(host: " localhost:8788 ", pin: "", remote: "")
        var events: [String] = []
        let entry = UUID().uuidString
        XCTAssertThrowsError(try form.confirm(saved: saved, entry: entry, hasToken: false,
            saveToken: { _ in false }, start: { XCTFail("Started without a credential") }))
        XCTAssertTrue(saved.lanHost.isEmpty)
        try form.confirm(saved: saved, entry: entry, hasToken: false, saveToken: {
            XCTAssertEqual($0, entry)
            events.append("stored")
            return true
        }, start: {
            XCTAssertEqual(saved.lanHost, "localhost:8788")
            events.append("started")
        })
        XCTAssertEqual(events, ["stored", "started"])
        XCTAssertFalse(store.dictionaryRepresentation().values.contains { ($0 as? String) == entry })
    }

    func testInvalidDestinationCannotChangeEitherStoreOrStart() throws {
        let name = UUID().uuidString
        let store = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { store.removePersistentDomain(forName: name) }
        let saved = ConsoleSettings(store: store)
        saved.lanHost = "localhost:8788"
        for form in [
            RelayPairing(host: "router.invalid", pin: "", remote: ""),
            RelayPairing(host: "localhost:8788", pin: "bad", remote: ""),
            RelayPairing(host: "localhost:8788", pin: "", remote: "http://example.com")
        ] {
            XCTAssertThrowsError(try form.confirm(saved: saved, entry: UUID().uuidString, hasToken: true,
                saveToken: { _ in XCTFail("Wrote before validation"); return false },
                start: { XCTFail("Started with invalid settings") }))
        }
        let changed = RelayPairing(host: "localhost:9443", pin: "", remote: "")
        XCTAssertThrowsError(try changed.confirm(saved: saved, entry: "  ", hasToken: true,
            saveToken: { _ in false }, start: { XCTFail("Reused the token with another console") }))
        XCTAssertEqual(saved.lanHost, "localhost:8788")
        let same = RelayPairing(host: saved.lanHost, pin: "", remote: "")
        var started = false
        try same.confirm(saved: saved, entry: "", hasToken: true, saveToken: { _ in false },
                         start: { started = true })
        XCTAssertTrue(started)
    }
}
