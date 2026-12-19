import XCTest
@testable import ZippieCompanionKit

/// The DNS wire format and the name rules, proven on synthetic packets.
///
/// These mirror `travel/bond-agent/tests/test_isp_name.py` on purpose: the
/// router and the phone resolve the same names, and the same record has to mean
/// the same thing on both. Addresses and AS numbers are documentation values.
final class IspDnsTests: XCTestCase {

    // MARK: - packet builders

    /// A reply to (`name`, `type`). A nil owner is a compression pointer to the
    /// question name, which is what real resolvers send.
    static func reply(id: UInt16, name: String, type: UInt16,
                      answers: [(owner: String?, rdata: [UInt8])],
                      flags: UInt16 = 0x8180,
                      questionType: UInt16? = nil,
                      questionName: String? = nil) throws -> [UInt8] {
        func be16(_ v: Int) -> [UInt8] { [UInt8((v >> 8) & 0xFF), UInt8(v & 0xFF)] }
        var p: [UInt8] = []
        p += be16(Int(id)) + be16(Int(flags)) + be16(1) + be16(answers.count) + be16(0) + be16(0)
        p += try IspDns.encodeName(questionName ?? name)
        p += be16(Int(questionType ?? type)) + be16(1)
        for answer in answers {
            if let owner = answer.owner {
                p += try IspDns.encodeName(owner)
            } else {
                p += [0xC0, 0x0C]
            }
            p += be16(Int(type)) + be16(1) + [0, 0, 0, 60] + be16(answer.rdata.count) + answer.rdata
        }
        return p
    }

    static func txt(_ chunks: String...) -> [UInt8] {
        chunks.flatMap { [UInt8($0.utf8.count)] + Array($0.utf8) }
    }

    // MARK: - query

    func testAQueryHasTheHeaderQuestionAndRecursionBit() throws {
        let packet = try IspDns.query(id: 0x1234, name: "myip.opendns.com", type: IspDns.typeA)
        XCTAssertEqual(Array(packet[0..<12]), [0x12, 0x34, 0x01, 0x00, 0, 1, 0, 0, 0, 0, 0, 0])
        XCTAssertEqual(Array(packet[12..<17]), [4] + Array("myip".utf8))
        XCTAssertEqual(Array(packet.suffix(5)), [0, 0, 1, 0, 1], "root byte, type A, class IN")
    }

    func testANameWithAnEmptyOrOversizeLabelIsRefused() {
        XCTAssertThrowsError(try IspDns.encodeName("a..b"))
        XCTAssertThrowsError(try IspDns.encodeName(String(repeating: "a", count: 64) + ".com"))
        XCTAssertThrowsError(try IspDns.encodeName(""))
        XCTAssertThrowsError(try IspDns.encodeName("münchen.example"))
    }

    // MARK: - names

    func testACompressionPointerCostsTwoBytesWhateverItPointsAt() throws {
        let packet = try IspDns.encodeName("example.com") + [0xC0, 0x00]
        let name = try IspDns.readName(packet, at: 13)
        XCTAssertEqual(name.name, "example.com")
        XCTAssertEqual(name.consumed, 2)
    }

    func testALoopingPointerIsRefusedInsteadOfHangingThePhone() {
        XCTAssertThrowsError(try IspDns.readName([0xC0, 0x00], at: 0))
        XCTAssertThrowsError(try IspDns.readName([0xC0, 0x02, 0xC0, 0x00], at: 0))
    }

    func testATruncatedNameIsRefused() {
        XCTAssertThrowsError(try IspDns.readName([5, 0x61, 0x62], at: 0))
        XCTAssertThrowsError(try IspDns.readName([0xC0], at: 0))
    }

    // MARK: - answers

    func testAnARecordAnswersWithAnAddress() throws {
        let packet = try Self.reply(id: 7, name: "myip.opendns.com", type: IspDns.typeA,
                                    answers: [(nil, [203, 0, 113, 9])])
        XCTAssertEqual(IspDns.answers(packet, expectedID: 7, name: "myip.opendns.com", type: IspDns.typeA),
                       ["203.0.113.9"])
    }

    func testAPtrAnswerIsReadThroughItsOwnCompression() throws {
        let target = try IspDns.encodeName("cust-1.example-broadband.net")
        let packet = try Self.reply(id: 7, name: "9.113.0.203.in-addr.arpa", type: IspDns.typePTR,
                                    answers: [(nil, target)])
        XCTAssertEqual(IspDns.answers(packet, expectedID: 7, name: "9.113.0.203.in-addr.arpa",
                                      type: IspDns.typePTR),
                       ["cust-1.example-broadband.net"])
    }

    func testATxtRecordsChunksAreJoined() throws {
        let packet = try Self.reply(id: 7, name: "x.example.com", type: IspDns.typeTXT,
                                    answers: [(nil, Self.txt("64496 | 203.0.", "113.0/24 | US"))])
        XCTAssertEqual(IspDns.answers(packet, expectedID: 7, name: "x.example.com", type: IspDns.typeTXT),
                       ["64496 | 203.0.113.0/24 | US"])
    }

    func testTheQuestionNameIsComparedWithoutCaseOrTrailingDot() throws {
        let packet = try Self.reply(id: 7, name: "MyIP.OpenDNS.com", type: IspDns.typeA,
                                    answers: [(nil, [203, 0, 113, 9])])
        XCTAssertEqual(IspDns.answers(packet, expectedID: 7, name: "myip.opendns.com.", type: IspDns.typeA),
                       ["203.0.113.9"])
    }

    /// Anything on the path can answer a UDP query. Each of these is a reply
    /// that must NOT be read as this phone's provider.
    func testAReplyThatDoesNotMatchTheQuestionIsNoAnswer() throws {
        let name = "myip.opendns.com"
        let good = try Self.reply(id: 7, name: name, type: IspDns.typeA, answers: [(nil, [203, 0, 113, 9])])
        func answers(_ p: [UInt8]) -> [String] {
            IspDns.answers(p, expectedID: 7, name: name, type: IspDns.typeA)
        }
        XCTAssertEqual(answers(good), ["203.0.113.9"])

        XCTAssertEqual(IspDns.answers(good, expectedID: 8, name: name, type: IspDns.typeA), [],
                       "a reply with another transaction id")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113, 9])], flags: 0x0100)), [],
                       "a query, not a reply")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113, 9])], flags: 0x8183)), [],
                       "an NXDOMAIN")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113, 9])], flags: 0x8380)), [],
                       "a truncated reply")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113, 9])],
                                              questionName: "other.example.com")), [],
                       "a reply to another name")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113, 9])],
                                              questionType: IspDns.typeTXT)), [],
                       "a reply to another record type")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [("other.example.com", [203, 0, 113, 9])])), [],
                       "an answer whose owner is another name")
        XCTAssertEqual(answers(try Self.reply(id: 7, name: name, type: IspDns.typeA,
                                              answers: [(nil, [203, 0, 113])])), [],
                       "an A record that is not four bytes")
    }

    func testATruncatedReplyIsNoAnswerRatherThanACrash() throws {
        let good = try Self.reply(id: 7, name: "myip.opendns.com", type: IspDns.typeA,
                                  answers: [(nil, [203, 0, 113, 9])])
        for cut in 0..<good.count {
            _ = IspDns.answers(Array(good.prefix(cut)), expectedID: 7,
                               name: "myip.opendns.com", type: IspDns.typeA)
        }
        XCTAssertEqual(IspDns.answers(Array(good.dropLast(2)), expectedID: 7,
                                      name: "myip.opendns.com", type: IspDns.typeA), [])
    }

    // MARK: - provider from a reverse name

    func testAProviderIsTheRegistrableLabelOfTheReverseName() {
        XCTAssertEqual(IspDns.providerFromPtr("cust-1.example-broadband.net."), "Example-Broadband")
        XCTAssertEqual(IspDns.providerFromPtr("host.example.co.uk"), "Example")
        XCTAssertEqual(IspDns.providerFromPtr("host.co.uk"), "Host")
        XCTAssertEqual(IspDns.providerFromPtr("h.my_isp.net"), "My-Isp")
        XCTAssertEqual(IspDns.providerFromPtr("h.att2go.net"), "Att2Go", "Python's title() case rules")
    }

    func testANameThatSaysNothingAboutAProviderIsNoName() {
        XCTAssertNil(IspDns.providerFromPtr("9.113.0.203.in-addr.arpa"))
        XCTAssertNil(IspDns.providerFromPtr("printer.local"))
        XCTAssertNil(IspDns.providerFromPtr("localhost"))
        XCTAssertNil(IspDns.providerFromPtr("net"))
        XCTAssertNil(IspDns.providerFromPtr("host.com.net"), "a generic label is not a provider")
        XCTAssertNil(IspDns.providerFromPtr("h.münchen.de"))
        XCTAssertNil(IspDns.providerFromPtr("h.-.net"))
    }

    // MARK: - Team Cymru

    func testAnOriginRecordNamesItsAsnOnlyForAnAddressInItsPrefix() {
        let record = "\"64496 | 203.0.113.0/24 | US | arin | 2001-02-03\""
        XCTAssertEqual(IspDns.originASN(record, expectedIP: "203.0.113.9"), "64496")
        XCTAssertNil(IspDns.originASN(record, expectedIP: "198.51.100.9"),
                     "a record about somebody else's prefix")
        XCTAssertNil(IspDns.originASN(record, expectedIP: "not an address"))
    }

    func testAMalformedOriginRecordNamesNothing() {
        let ip = "203.0.113.9"
        for record in [
            "64496 | 203.0.113.0/24 | US | arin",                       // too few fields
            "64496 | 203.0.113.0/24 | US | arin | 2001-02-03 | extra",  // too many
            "AS64496 | 203.0.113.0/24 | US | arin | 2001-02-03",        // asn not digits
            "64496 | 203.0.113.0/33 | US | arin | 2001-02-03",          // bad prefix length
            "64496 | 203.0.113.0/24 | USA | arin | 2001-02-03",         // bad country
            "64496 | 203.0.113.0/24 | US | | 2001-02-03",               // no registry
            "64496 | 203.0.113.0/24 | US | arin | 2001-02-30",          // not a date
            "64496 | 203.0.113.0/24 | US | arin | 20010203",            // not ISO
        ] {
            XCTAssertNil(IspDns.originASN(record, expectedIP: ip), record)
        }
    }

    func testAnAsnRecordNamesTheHolderOnlyForTheAsnAsked() {
        let record = "64496 | US | arin | 2001-02-03 | EXAMPLE-NET - Example Network, US"
        XCTAssertEqual(IspDns.providerFromCymru(record, expectedASN: "64496"),
                       "EXAMPLE-NET - Example Network, US")
        XCTAssertNil(IspDns.providerFromCymru(record, expectedASN: "64497"))
    }

    func testAnAsnRecordWithAnUnusableNameNamesNothing() {
        func record(_ provider: String) -> String { "64496 | US | arin | 2001-02-03 | \(provider)" }
        XCTAssertNil(IspDns.providerFromCymru(record(""), expectedASN: "64496"))
        XCTAssertNil(IspDns.providerFromCymru(record("UNKNOWN"), expectedASN: "64496"))
        XCTAssertNil(IspDns.providerFromCymru(record("n/a"), expectedASN: "64496"))
        XCTAssertNil(IspDns.providerFromCymru(record(String(repeating: "A", count: 65)), expectedASN: "64496"))
        XCTAssertNil(IspDns.providerFromCymru(record("Réseau"), expectedASN: "64496"))
        XCTAssertNotNil(IspDns.providerFromCymru(record(String(repeating: "A", count: 64)), expectedASN: "64496"))
    }

    // MARK: - what the router will accept

    func testANameIsSentOnlyAsTheRouterWouldAcceptIt() {
        XCTAssertEqual(IspDns.normalizedName("  Example Provider "), "Example Provider")
        XCTAssertNil(IspDns.normalizedName(nil))
        XCTAssertNil(IspDns.normalizedName("   "))
        XCTAssertNil(IspDns.normalizedName(String(repeating: "a", count: 65)))
        XCTAssertEqual(IspDns.normalizedName(String(repeating: "a", count: 64))?.count, 64)
        XCTAssertNil(IspDns.normalizedName("Réseau"))
        XCTAssertNil(IspDns.normalizedName("bad\u{7}name"))
        XCTAssertNil(IspDns.normalizedName("two\nlines"))
    }

    func testIPv4ParsingIsStrict() {
        XCTAssertEqual(IspDns.ipv4("203.0.113.9"), 0xCB00_7109)
        for bad in ["010.0.0.1", "256.1.1.1", "1.2.3", "1.2.3.4.5", "1.2.3.", "a.b.c.d", "", "+1.2.3.4"] {
            XCTAssertNil(IspDns.ipv4(bad), bad)
        }
        XCTAssertEqual(IspDns.firstIPv4(["nope", "203.0.113.9", "198.51.100.1"]), "203.0.113.9")
    }

    func testTheReverseNameRunsTheOctetsBackwards() {
        XCTAssertEqual(IspDns.reversed("203.0.113.9", suffix: "in-addr.arpa"), "9.113.0.203.in-addr.arpa")
        XCTAssertEqual(IspDns.reversed("203.0.113.9", suffix: "origin.asn.cymru.com"),
                       "9.113.0.203.origin.asn.cymru.com")
    }
}
