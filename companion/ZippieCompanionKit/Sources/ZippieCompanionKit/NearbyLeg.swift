import Foundation

/// What choosing a nearby peer writes.
///
/// The result is an ordinary `LegEdit` for `PUT /api/legs/<name>`, built from
/// the same fields a manual edit sets, so choosing a peer and typing the same
/// values produce the same leg config.
public enum NearbyLeg {

    /// The leg name for a verified peer; always valid under `LegName`.
    public static func name(for peer: VerifiedPeer) -> String {
        "peer-\(peer.clientID)"
    }

    /// The edit that adds `peer` as an enabled leg labeled with its id.
    public static func edit(for peer: VerifiedPeer) -> LegEdit {
        var edit = LegEdit()
        edit.set(.label, .text("Nearby peer \(peer.clientID)"))
        edit.set(.enabled, .flag(true))
        return edit
    }

    public static func rosterURL(console: URL) -> URL? {
        guard var parts = URLComponents(url: console, resolvingAgainstBaseURL: false),
              parts.host != nil else { return nil }
        parts.path = "/api/discovery/roster"
        parts.query = nil
        parts.fragment = nil
        return parts.url
    }

    public static func choose(
        _ peer: VerifiedPeer,
        console: URL,
        token: String,
        client: LegEditClient = LegEditClient()
    ) async -> Result<LegEditReceipt, LegEditError> {
        let edit = Self.edit(for: peer)
        let leg = name(for: peer)
        let result = await client.apply(edit, to: leg, console: console, token: token)
        if case .success(let receipt) = result,
           receipt.leg != leg || !receipt.unconfirmed(edit).isEmpty {
            return .failure(.unreadableReply("The router did not confirm the edit for \(leg)."))
        }
        return result
    }
}
