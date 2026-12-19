import Foundation

/// The DNS half of naming the provider behind this phone's cellular uplink.
///
/// WHY THE PHONE RESOLVES THIS AT ALL. The router can see the address a leg
/// arrives from, but for a phone behind carrier NAT that address is the carrier
/// edge, and only the phone knows which network it is actually on. The router
/// side already shows `isp_name` for legs that report it (zippie#172); this is
/// the reporting half.
///
/// A PORT OF THE ROUTER'S RESOLVER, deliberately. `travel/bond-agent/zippie/isp.py`
/// makes exactly these queries and validates exactly these records. Two
/// implementations that disagree about what a Team Cymru record means would show
/// two different names for one uplink, so the parsing here follows the router's
/// field for field.
///
/// PURE ON PURPOSE. No socket, no clock, no Network framework: bytes in, names
/// out, so every branch is provable with a synthetic packet. The part that
/// touches the radio is `CellularDnsRoute`.
public enum IspDns {
    public static let typeA: UInt16 = 1
    public static let typePTR: UInt16 = 12
    public static let typeTXT: UInt16 = 16
    static let classIN: UInt16 = 1

    /// The router bounds `isp_name` at this many printable ASCII characters
    /// (`_normalize_isp_name` in `dynamic.py`), and refuses the whole announce
    /// when a name is longer. Anything that would be refused is not sent.
    public static let maxNameLength = 64

    public struct Malformed: Error, Equatable {
        public let reason: String
        init(_ reason: String) { self.reason = reason }
    }

    /// Suffixes where the registrable domain is three labels, so the provider
    /// is the label before `co.uk` rather than `co`. The router's own list.
    private static let multiLabelSuffixes: Set<String> = [
        "co.uk", "com.au", "co.jp", "co.nz", "co.za", "com.br", "com.mx", "com.sg", "com.tr",
    ]
    private static let genericLabels: Set<String> = ["co", "com", "edu", "gov", "net", "org"]
    private static let cymruNullNames: Set<String> = ["unknown", "n/a", "none"]

    // MARK: - wire format

    /// A query packet for `name`, with `id` so a reply can be matched to it.
    public static func query(id: UInt16, name: String, type: UInt16) throws -> [UInt8] {
        var packet: [UInt8] = []
        packet += be16(Int(id))
        packet += be16(0x0100)  // recursion desired
        packet += be16(1)       // one question
        packet += be16(0)
        packet += be16(0)
        packet += be16(0)
        packet += try encodeName(name)
        packet += be16(Int(type))
        packet += be16(Int(classIN))
        return packet
    }

    /// The wire form of a dotted name: length-prefixed labels and a root byte.
    public static func encodeName(_ name: String) throws -> [UInt8] {
        var trimmed = Substring(name)
        while trimmed.hasSuffix(".") { trimmed = trimmed.dropLast() }
        guard !trimmed.isEmpty else { throw Malformed("invalid DNS name") }
        var out: [UInt8] = []
        for label in trimmed.split(separator: ".", omittingEmptySubsequences: false) {
            let bytes = Array(label.utf8)
            guard !bytes.isEmpty, bytes.count <= 63, bytes.allSatisfy({ $0 < 0x80 }) else {
                throw Malformed("invalid DNS name")
            }
            out.append(UInt8(bytes.count))
            out += bytes
        }
        out.append(0)
        guard out.count <= 255 else { throw Malformed("DNS name is too long") }
        return out
    }

    /// The name at `offset` and how many bytes it took at that position.
    ///
    /// Compression pointers are followed, and a pointer costs two bytes however
    /// deep the chain goes, which keeps the caller's offsets right. A pointer
    /// that loops is refused instead of followed forever: a hostile packet must
    /// not be able to hang the phone.
    public static func readName(_ packet: [UInt8], at offset: Int) throws -> (name: String, consumed: Int) {
        var labels: [String] = []
        var cursor = offset
        var consumed = 0
        var jumped = false
        var seen = Set<Int>()
        for _ in 0..<128 {
            guard cursor >= 0, cursor < packet.count else { throw Malformed("truncated DNS name") }
            let size = Int(packet[cursor])
            if size == 0 {
                if !jumped { consumed += 1 }
                return (labels.joined(separator: "."), consumed)
            }
            if size & 0xC0 == 0xC0 {
                guard cursor + 1 < packet.count else { throw Malformed("truncated DNS pointer") }
                let pointer = ((size & 0x3F) << 8) | Int(packet[cursor + 1])
                guard pointer < packet.count, seen.insert(pointer).inserted else {
                    throw Malformed("invalid DNS pointer")
                }
                if !jumped { consumed += 2 }
                cursor = pointer
                jumped = true
                continue
            }
            guard size & 0xC0 == 0 else { throw Malformed("invalid DNS label") }
            cursor += 1
            guard cursor + size <= packet.count else { throw Malformed("truncated DNS label") }
            let bytes = packet[cursor..<(cursor + size)]
            guard bytes.allSatisfy({ $0 < 0x80 }) else { throw Malformed("non-ASCII DNS label") }
            labels.append(String(decoding: bytes, as: UTF8.self))
            cursor += size
            if !jumped { consumed += size + 1 }
        }
        throw Malformed("DNS name has too many labels")
    }

    /// The reply's answer values for `name` and `type`, or none when the packet
    /// is not a well-formed, successful reply to exactly that question.
    ///
    /// The id, the reply bit, the question name, type and class and every
    /// answer owner are checked, because anything on the path can answer a UDP
    /// query and a TXT record about somebody else's domain must never be read
    /// as this phone's provider. A truncated or otherwise broken packet is no
    /// answer rather than an error: the caller only ever wants "a name or not".
    public static func answers(_ packet: [UInt8], expectedID: UInt16, name: String, type: UInt16) -> [String] {
        (try? parseAnswers(packet, expectedID: expectedID, name: name, type: type)) ?? []
    }

    static func parseAnswers(_ packet: [UInt8], expectedID: UInt16, name: String, type: UInt16) throws -> [String] {
        guard packet.count >= 12 else { return [] }
        let flags = u16(packet, 2)
        guard u16(packet, 0) == Int(expectedID),
              flags & 0x8000 != 0,   // a reply
              flags & 0x0200 == 0,   // not truncated
              flags & 0x000F == 0,   // no error code
              u16(packet, 4) == 1    // exactly one question
        else { return [] }
        let answerCount = u16(packet, 6)
        var offset = 12
        let question = try readName(packet, at: offset)
        offset += question.consumed
        guard offset + 4 <= packet.count else { throw Malformed("truncated DNS question") }
        let questionType = u16(packet, offset)
        let questionClass = u16(packet, offset + 2)
        offset += 4
        guard sameName(question.name, name),
              questionType == Int(type),
              questionClass == Int(classIN)
        else { return [] }

        var values: [String] = []
        for _ in 0..<answerCount {
            let owner = try readName(packet, at: offset)
            offset += owner.consumed
            guard offset + 10 <= packet.count else { throw Malformed("truncated DNS answer") }
            let answerType = u16(packet, offset)
            let answerClass = u16(packet, offset + 2)
            let dataSize = u16(packet, offset + 8)
            offset += 10
            guard offset + dataSize <= packet.count else { throw Malformed("truncated DNS answer data") }
            let dataOffset = offset
            let data = Array(packet[offset..<(offset + dataSize)])
            offset += dataSize
            guard sameName(owner.name, name), answerClass == Int(classIN), answerType == Int(type) else {
                continue
            }
            if let value = try answerValue(type: type, data: data, packet: packet, dataOffset: dataOffset) {
                values.append(value)
            }
        }
        return values
    }

    private static func answerValue(type: UInt16, data: [UInt8], packet: [UInt8], dataOffset: Int) throws -> String? {
        switch type {
        case typeA:
            guard data.count == 4 else { return nil }
            return data.map { String($0) }.joined(separator: ".")
        case typePTR:
            let value = try readName(packet, at: dataOffset).name
            return value.isEmpty ? nil : value
        case typeTXT:
            let value = try txtValue(data)
            return value.isEmpty ? nil : value
        default:
            return nil
        }
    }

    /// The bytes a TXT record's character-strings spell, concatenated.
    public static func txtValue(_ data: [UInt8]) throws -> String {
        var bytes: [UInt8] = []
        var offset = 0
        while offset < data.count {
            let size = Int(data[offset])
            offset += 1
            guard offset + size <= data.count else { throw Malformed("truncated DNS TXT record") }
            bytes += data[offset..<(offset + size)]
            offset += size
        }
        return String(decoding: bytes, as: UTF8.self)
    }

    // MARK: - names

    /// A display name for a reverse-DNS hostname, or nil when it says nothing
    /// about a provider.
    ///
    /// `customer.example-broadband.net` names `Example-Broadband`, the
    /// registrable domain's label. `x.arpa` and `x.local` name no provider, and
    /// neither does a bare generic suffix.
    public static func providerFromPtr(_ hostname: String) -> String? {
        var host = Substring(hostname.lowercased())
        while host.hasSuffix(".") { host = host.dropLast() }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false).map(String.init)
        guard labels.count >= 2, let last = labels.last,
              !["arpa", "localhost", "local"].contains(last)
        else { return nil }
        let suffix = labels[labels.count - 2] + "." + last
        let provider = multiLabelSuffixes.contains(suffix) && labels.count >= 3
            ? labels[labels.count - 3] : labels[labels.count - 2]
        guard !genericLabels.contains(provider) else { return nil }
        let label = provider.replacingOccurrences(of: "_", with: "-")
            .trimmingCharacters(in: CharacterSet(charactersIn: "-"))
        guard !label.isEmpty,
              label.unicodeScalars.allSatisfy({ isASCIILetterOrDigit($0) || $0 == "-" })
        else { return nil }
        return titleCased(label)
    }

    /// The ASN in a Team Cymru origin record, or nil unless the record is well
    /// formed AND its prefix contains `expectedIP`.
    ///
    /// The containment check is the difference between a name for this phone's
    /// address and a name for whatever the resolver felt like answering with.
    public static func originASN(_ record: String, expectedIP: String) -> String? {
        guard let fields = cymruFields(record, count: 5) else { return nil }
        let asn = fields[0]
        guard isDigits(asn),
              validCymruMetadata(country: fields[2], registry: fields[3], date: fields[4]),
              let address = ipv4(expectedIP),
              let network = prefix(fields[1])
        else { return nil }
        return (address & network.mask) == network.base ? asn : nil
    }

    /// The provider in a Team Cymru ASN record, or nil unless the record is well
    /// formed, names `expectedASN` and carries a printable name of bounded size.
    public static func providerFromCymru(_ record: String, expectedASN: String) -> String? {
        guard let fields = cymruFields(record, count: 5) else { return nil }
        let asn = fields[0]
        guard asn == expectedASN, isDigits(asn),
              validCymruMetadata(country: fields[1], registry: fields[2], date: fields[3])
        else { return nil }
        return normalizedName(fields[4], rejectingNull: true)
    }

    /// `value` as the router will accept it in `isp_name`, or nil.
    ///
    /// The router trims, treats empty as absent, and refuses the whole announce
    /// for text over 64 characters or outside printable ASCII. A bad name must
    /// cost the name and never the lease, so it is dropped here instead.
    public static func normalizedName(_ value: String?, rejectingNull: Bool = false) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              trimmed.unicodeScalars.count <= maxNameLength,
              trimmed.unicodeScalars.allSatisfy({ $0.value >= 32 && $0.value <= 126 })
        else { return nil }
        if rejectingNull, cymruNullNames.contains(trimmed.lowercased()) { return nil }
        return trimmed
    }

    /// The first value that is a dotted-quad IPv4 address, or nil.
    public static func firstIPv4(_ values: [String]) -> String? {
        values.first { ipv4($0) != nil }
    }

    /// The reverse-lookup name for an IPv4 address, `d.c.b.a` plus `suffix`.
    public static func reversed(_ ip: String, suffix: String) -> String {
        ip.split(separator: ".").reversed().joined(separator: ".") + "." + suffix
    }

    // MARK: - helpers

    /// A dotted quad as one 32-bit number, or nil when `text` is not one.
    /// Leading zeros are not an address: "010" is octal somewhere else.
    public static func ipv4(_ text: String) -> UInt32? {
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return nil }
        var value: UInt32 = 0
        for part in parts {
            guard isDigits(String(part)), part.count <= 3, let octet = Int(part), octet <= 255,
                  String(octet) == String(part)
            else { return nil }
            value = (value << 8) | UInt32(octet)
        }
        return value
    }

    private static func prefix(_ network: String) -> (base: UInt32, mask: UInt32)? {
        let pieces = network.split(separator: "/", omittingEmptySubsequences: false)
        guard pieces.count <= 2, let first = pieces.first, let address = ipv4(String(first)) else {
            return nil
        }
        var bits = 32
        if pieces.count == 2 {
            guard isDigits(String(pieces[1])), let parsed = Int(pieces[1]), parsed <= 32 else { return nil }
            bits = parsed
        }
        let mask: UInt32 = bits == 0 ? 0 : UInt32.max << UInt32(32 - bits)
        return (address & mask, mask)
    }

    private static func cymruFields(_ record: String, count: Int) -> [String]? {
        let quotes = CharacterSet(charactersIn: "\"")
        let fields = record.split(separator: "|", omittingEmptySubsequences: false).map {
            String($0).trimmingCharacters(in: .whitespaces)
                .trimmingCharacters(in: quotes)
                .trimmingCharacters(in: .whitespaces)
        }
        return fields.count == count ? fields : nil
    }

    private static func validCymruMetadata(country: String, registry: String, date: String) -> Bool {
        guard country.unicodeScalars.count == 2,
              country.unicodeScalars.allSatisfy({ isASCIILetter($0) }),
              !registry.isEmpty
        else { return false }
        return validISODate(date)
    }

    /// A real calendar date as `YYYY-MM-DD`, the way Python's `date.fromisoformat`
    /// reads one.
    static func validISODate(_ text: String) -> Bool {
        let parts = text.split(separator: "-", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[0].count == 4, parts[1].count == 2, parts[2].count == 2,
              parts.allSatisfy({ isDigits(String($0)) }),
              let year = Int(parts[0]), let month = Int(parts[1]), let day = Int(parts[2]),
              year >= 1, (1...12).contains(month)
        else { return false }
        let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
        let days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        return day >= 1 && day <= days[month - 1]
    }

    private static func sameName(_ a: String, _ b: String) -> Bool {
        func trimmed(_ s: String) -> String {
            var t = Substring(s)
            while t.hasSuffix(".") { t = t.dropLast() }
            return t.lowercased()
        }
        return trimmed(a) == trimmed(b)
    }

    /// Python's `str.title()` on an already lower-cased label: a letter after a
    /// non-letter starts a word.
    private static func titleCased(_ label: String) -> String {
        var out = ""
        var previousWasLetter = false
        for ch in label {
            if ch.isLetter {
                out += previousWasLetter ? String(ch) : String(ch).uppercased()
                previousWasLetter = true
            } else {
                out.append(ch)
                previousWasLetter = false
            }
        }
        return out
    }

    private static func isDigits(_ s: String) -> Bool {
        !s.isEmpty && s.unicodeScalars.allSatisfy { $0.value >= 48 && $0.value <= 57 }
    }

    private static func isASCIILetter(_ s: Unicode.Scalar) -> Bool {
        (s.value >= 65 && s.value <= 90) || (s.value >= 97 && s.value <= 122)
    }

    private static func isASCIILetterOrDigit(_ s: Unicode.Scalar) -> Bool {
        isASCIILetter(s) || (s.value >= 48 && s.value <= 57)
    }

    private static func u16(_ bytes: [UInt8], _ offset: Int) -> Int {
        (Int(bytes[offset]) << 8) | Int(bytes[offset + 1])
    }

    private static func be16(_ value: Int) -> [UInt8] {
        [UInt8((value >> 8) & 0xFF), UInt8(value & 0xFF)]
    }
}
