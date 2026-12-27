import Foundation
import Network

/// A failed datagram also consumes the pending read. Deliver any accompanying
/// bytes first, then arrange exactly one more read.
public enum ClientDatagramReader {
    public static func received(_ data: Data?, error: NWError?,
                                deliver: (Data) -> Void,
                                readNext: () -> Void,
                                retry: (NWError) -> Void) {
        if let data, !data.isEmpty { deliver(data) }
        if let error {
            retry(error)
        } else {
            readNext()
        }
    }
}
