import Foundation

#if canImport(Darwin)
import Darwin
#endif

/// A failure talking to the resolver.
public enum DNSError: Error, Equatable, Sendable {
    case noPublicIP
    case unexpectedResolver(String)
    case truncatedResponse
    case mismatchedQuestion
    case mismatchedAnswerOwner
    case socketFailure(Error)
}

/// The kind of DNS record to look up.
public enum DNSRecordType: Sendable, Equatable {
    case a
    case ptr
    case txt

    var code: Int32 {
        switch self {
        case .a: return 1
        case .ptr: return 12
        case .txt: return 16
        }
    }
}

/// A UDP socket that sends one DNS query to a resolver and receives its reply.
///
/// The production socket binds to a named interface so the query travels over
/// the intended uplink (cellular, wifi, ...). Tests inject a stand-in that
/// records what it was asked to do and returns canned replies.
public protocol UDPSocket: AnyObject {
    /// Bind outgoing datagrams to the named interface.
    func bind(to interface: String) throws
    func setTimeout(_ seconds: TimeInterval) throws
    func send(_ datagram: Data, to host: String, port: Int) throws
    /// Block until a reply arrives or the socket's own timeout fires.
    func receive() throws -> (Data, from: String, port: Int)
    func close()
}

#if canImport(Darwin)
/// The production socket: a BSD UDP socket bound to a named interface.
final class BSDUDPSocket: UDPSocket {
    private let fd: Int32

    init() {
        fd = socket(AF_INET, SOCK_DGRAM, 0)
    }

    func bind(to interface: String) throws {
        guard fd >= 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(EAFNOSUPPORT)))
        }
        let ifIndex = if_nametoindex(interface)
        guard ifIndex > 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(ENXIO)))
        }
        var ifIndex32 = UInt32(ifIndex)
        let result = withUnsafePointer(to: &ifIndex32) {
            $0.withMemoryRebound(to: Void.self, capacity: 1) {
                setsockopt(fd, IPPROTO_IP, IP_BOUND_IF, $0, socklen_t(MemoryLayout<UInt32>.size))
            }
        }
        guard result == 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(errno)))
        }
    }

    func setTimeout(_ seconds: TimeInterval) throws {
        guard fd >= 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(EAFNOSUPPORT)))
        }
        var tv = timeval()
        let total = Int(seconds)
        tv.tv_sec = Int32(total)
        tv.tv_usec = Int32((seconds - Double(total)) * 1_000_000)
        let result = withUnsafePointer(to: &tv) {
            $0.withMemoryRebound(to: Void.self, capacity: 1) {
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, $0, socklen_t(MemoryLayout<timeval>.size))
            }
        }
        guard result == 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(errno)))
        }
    }

    func send(_ datagram: Data, to host: String, port: Int) throws {
        guard fd >= 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(EAFNOSUPPORT)))
        }
        guard let ip = ipv4ToUInt32(host) else { throw DNSError.unexpectedResolver(host) }
        var addr = sockaddr_in()
        addr.sin_family = UInt8(AF_INET)
        addr.sin_port = UInt16(port).bigEndian
        addr.sin_addr.s_addr = ip.bigEndian
        var sockaddr = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { $0 }
        }
        let sent = datagram.withUnsafeBytes {
            sendto(fd, $0.baseAddress!, datagram.count, 0, sockaddr, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
        guard sent == datagram.count else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(EIO)))
        }
    }

    func receive() throws -> (Data, from: String, port: Int) {
        guard fd >= 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(EAFNOSUPPORT)))
        }
        var buffer = [UInt8](repeating: 0, count: 4096)
        var from = sockaddr_storage()
        var fromLen = socklen_t(MemoryLayout<sockaddr_storage>.size)
        let received = withUnsafeMutablePointer(to: &from) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                buffer.withUnsafeMutableBytes {
                    recvfrom(fd, $0.baseAddress!, buffer.count, 0, $0, &fromLen)
                }
            }
        }
        guard received > 0 else {
            throw DNSError.socketFailure(NSError(domain: NSPOSIXErrorDomain, code: Int(errno)))
        }
        let data = Data(buffer[0..<received])
        let (fromHost, fromPort) = hostPort(from: from)
        return (data, from: fromHost, port: fromPort)
    }

    func close() {
        guard fd >= 0 else { return }
        close(fd)
    }
}

/// Turns a received `sockaddr_storage` into a numeric host and port.
private func hostPort(from addr: sockaddr_storage) -> (String, Int) {
    var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
    var port = [CChar](repeating: 0, count: Int(NI_MAXSERV))
    var addr = addr
    guard getnameinfo(&addr, socklen_t(MemoryLayout<sockaddr_storage>.size),
                      &host, socklen_t(host.count),
                      &port, socklen_t(port.count),
                      NI_NUMERICHOST | NI_NUMERICSERV) == 0
    else { return ("0.0.0.0", 0) }
    return (String(cString: host), Int(String(cString: port)) ?? 0)
}
#endif

/// A small UDP DNS client that talks to one resolver and refuses to use the
/// default route: every query is bound to the interface it is told to use.
public final class DNSClient {
    /// The resolver to send every query to (OpenDNS by default).
    public let resolver: String
    public let port: Int
    public let timeout: TimeInterval
    /// Factory for the socket used by each query. Inject a fake to test
    /// binding, addressing, and parsing without a network.
    public let socketFactory: @Sendable () -> any UDPSocket

    public init(
        resolver: String = "208.67.222.222",
        port: Int = 53,
        timeout: TimeInterval = 1.0,
        socketFactory: @escaping @Sendable () -> any UDPSocket = { BSDUDPSocket() }
    ) {
        self.resolver = resolver
        self.port = port
        self.timeout = timeout
        self.socketFactory = socketFactory
    }

    /// Send a query for `name` of `type`, bound to `interface`, and return the
    /// matching answer values. Returns an empty list when the reply comes from
    /// anywhere but the configured resolver.
    public func query(interface: String, name: String, type: DNSRecordType) throws -> [String] {
        let sock = socketFactory()
        defer { sock.close() }
        do {
            try sock.bind(to: interface)
        } catch {
            throw DNSError.socketFailure(error)
        }
        let (id, request) = DNSClient.buildQuery(name: name, type: type)
        do {
            try sock.setTimeout(timeout)
        } catch {
            throw DNSError.socketFailure(error)
        }
        do {
            try sock.send(request, to: resolver, port: port)
        } catch {
            throw DNSError.socketFailure(error)
        }
        let (response, from, _): (Data, String, Int)
        do {
            (response, from, _) = try sock.receive()
        } catch {
            throw DNSError.socketFailure(error)
        }
        guard from == resolver else {
            return []
        }
        return try DNSClient.parseAnswers(
            response, id: id, expectedName: name, expectedType: type)
    }

    // MARK: - building and parsing DNS packets

    private static func buildQuery(name: String, type: DNSRecordType) -> (UInt16, Data) {
        let id: UInt16 = 0x1234
        var request = Data()
        func appendU16BE(_ value: UInt16) {
            var big = value.bigEndian
            request.append(Data(bytes: &big, count: 2))
        }
        appendU16BE(id)
        appendU16BE(0x0100) // flags: standard query, recursion desired
        appendU16BE(1)      // questions
        appendU16BE(0)      // answer RRs
        appendU16BE(0)      // authority RRs
        appendU16BE(0)      // additional RRs
        request.append(encodeName(name))
        appendU16BE(UInt16(truncatingIfNeeded: type.code))
        appendU16BE(1)      // class IN
        return (id, request)
    }

    private static func encodeName(_ name: String) -> Data {
        let trimmed = name.trimmingCharacters(in: CharacterSet(charactersIn: "."))
        var data = Data()
        for label in trimmed.split(separator: ".", omittingEmptySubsequences: false) {
            guard label.count <= 63 else { break }
            data.append(UInt8(label.count))
            data.append(label.data(using: .ascii)!)
        }
        data.append(0)
        return data
    }

    /// Read a DNS (possibly compressed) name from `packet` starting at `offset`,
    /// returning the name and the number of bytes consumed from `offset`.
    private static func readName(_ packet: Data, offset: Int) throws -> (name: String, consumed: Int) {
        var labels: [String] = []
        var cursor = offset
        var jumped = false
        var consumed = 0
        var seen: Set<Int> = []
        for _ in 0..<128 {
            guard cursor < packet.count else { throw DNSError.truncatedResponse }
            let size = Int(packet[cursor])
            if size == 0 {
                if !jumped { consumed += 1 }
                return (labels.joined(separator: "."), consumed)
            }
            if size & 0xC0 == 0xC0 {
                guard cursor + 1 < packet.count else { throw DNSError.truncatedResponse }
                let pointer = ((Int(size) & 0x3F) << 8) | Int(packet[cursor + 1])
                guard pointer < packet.count && !seen.contains(pointer) else {
                    throw DNSError.truncatedResponse
                }
                seen.insert(pointer)
                if !jumped { consumed += 2 }
                cursor = pointer
                jumped = true
                continue
            }
            if size & 0xC0 != 0 { throw DNSError.truncatedResponse }
            cursor += 1
            guard cursor + size <= packet.count else { throw DNSError.truncatedResponse }
            labels.append(
                String(data: packet.subdata(in: cursor..<cursor + size), encoding: .ascii)!)
            cursor += size
            if !jumped { consumed += size + 1 }
        }
        throw DNSError.truncatedResponse
    }

    private static func sameName(_ a: String, _ b: String) -> Bool {
        a.trimmingCharacters(in: CharacterSet(charactersIn: ".")).lowercased()
        == b.trimmingCharacters(in: CharacterSet(charactersIn: ".")).lowercased()
    }

    private static func parseAnswers(
        _ packet: Data,
        id: UInt16,
        expectedName: String,
        expectedType: DNSRecordType
    ) throws -> [String] {
        var reader = PacketReader(packet)
        guard reader.remaining() >= 12 else { return [] }
        let ident = try reader.readUInt16BE()
        let flags = try reader.readUInt16BE()
        let questions = try reader.readUInt16BE()
        let answerCount = try reader.readUInt16BE()
        _ = try reader.readUInt16BE()
        _ = try reader.readUInt16BE()
        guard ident == id else { return [] }
        guard flags & 0x8000 != 0 else { return [] } // not a response
        guard flags & 0x0200 == 0 else { return [] } // not authoritative
        guard flags & 0x000F == 0 else { return [] } // no error
        guard questions == 1 else { return [] }

        let (qname, qconsumed) = try readName(packet, offset: reader.offset)
        reader.offset += qconsumed
        guard reader.remaining() >= 4 else { throw DNSError.truncatedResponse }
        let qtype = try reader.readUInt16BE()
        let qclass = try reader.readUInt16BE()
        guard sameName(qname, expectedName) else { throw DNSError.mismatchedQuestion }
        guard Int(qtype) == expectedType.code else { throw DNSError.mismatchedQuestion }
        guard qclass == 1 else { throw DNSError.mismatchedQuestion }

        var values: [String] = []
        for _ in 0..<Int(answerCount) {
            let (owner, oconsumed) = try readName(packet, offset: reader.offset)
            reader.offset += oconsumed
            guard reader.remaining() >= 10 else { throw DNSError.truncatedResponse }
            let answerType = try reader.readUInt16BE()
            let answerClass = try reader.readUInt16BE()
            _ = try reader.readUInt16BE() // ttl
            let dataLen = try reader.readUInt16BE()
            guard reader.remaining() >= Int(dataLen) else { throw DNSError.truncatedResponse }
            let data = packet.subdata(in: reader.offset..<reader.offset + Int(dataLen))
            let dataOffset = reader.offset
            reader.offset += Int(dataLen)
            guard sameName(owner, expectedName) && answerClass == 1
                && Int(answerType) == expectedType.code else { continue }
            if let value = answerValue(
                Int(answerType), data: data, packet: packet, dataOffset: dataOffset) {
                values.append(value)
            }
        }
        return values
    }

    private static func answerValue(
        _ type: Int, data: Data, packet: Data, dataOffset: Int
    ) -> String? {
        if type == DNSRecordType.a.code, data.count == 4 {
            return "\(data[0]).\(data[1]).\(data[2]).\(data[3])"
        }
        if type == DNSRecordType.ptr.code {
            let (name, _) = try? readName(packet, offset: dataOffset)
            return name.isEmpty ? nil : name
        }
        if type == DNSRecordType.txt.code {
            return txtValue(data)
        }
        return nil
    }

    private static func txtValue(_ data: Data) -> String? {
        var offset = 0
        var values: [String] = []
        while offset < data.count {
            let size = Int(data[offset])
            offset += 1
            guard offset + size <= data.count else { return nil }
            values.append(String(data: data.subdata(in: offset..<offset + size), encoding: .utf8)!)
            offset += size
        }
        return values.isEmpty ? nil : values.joined()
    }
}

/// Reads a DNS packet byte by byte.
private struct PacketReader {
    private let packet: Data
    private(set) var offset: Int
    init(_ packet: Data) { self.packet = packet; self.offset = 0 }
    func remaining() -> Int { packet.count - offset }
    mutating func readUInt8() throws -> UInt8 {
        guard offset < packet.count else { throw DNSError.truncatedResponse }
        let v = packet[offset]; offset += 1; return v
    }
    mutating func readUInt16BE() throws -> UInt16 {
        guard offset + 2 <= packet.count else { throw DNSError.truncatedResponse }
        let v = UInt16(packet[offset]) << 8 | UInt16(packet[offset + 1])
        offset += 2
        return v
    }
}

// MARK: - IPv4 helpers

/// Converts a dotted-quad IPv4 string to its host-byte-order UInt32, or nil.
fileprivate func ipv4ToUInt32(_ ip: String) -> UInt32? {
    let parts = ip.split(separator: ".")
    guard parts.count == 4 else { return nil }
    var value: UInt32 = 0
    for part in parts {
        guard let octet = UInt8(part), octet <= 255 else { return nil }
        value = (value << 8) | UInt32(octet)
    }
    return value
}

/// True when `value` is a dotted-quad IPv4 address.
fileprivate func isIPv4(_ value: String) -> Bool {
    ipv4ToUInt32(value) != nil
}

/// True when `ip` falls inside `cidr` (for example "198.51.100.0/24").
fileprivate func ipv4InCIDR(_ ip: String, _ cidr: String) -> Bool {
    let parts = cidr.split(separator: "/")
    guard parts.count == 2, let prefixLen = UInt8(parts[1]), prefixLen <= 32,
          let ipNum = ipv4ToUInt32(ip), let netNum = ipv4ToUInt32(String(parts[0]))
    else { return false }
    let mask: UInt32 = prefixLen == 0 ? 0 : ~UInt32(0) << (32 - prefixLen)
    return (ipNum & mask) == (netNum & mask)
}
