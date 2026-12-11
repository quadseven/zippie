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

    /// Choose `peer`: send the manual edit above through the ordinary
    /// leg-edit client, to the leg name above.
    ///
    /// THE ONE PATH, NOT A SECOND ONE. The screen could build its own request,
    /// but then "choosing a peer" and "typing the same values" would be two
    /// implementations that can drift, and the promise on `edit(for:)` would
    /// only hold until the next edit to either. Going through `LegEditClient`
    /// means the write carries the same URL derivation, the same bearer
    /// handling and the same receipt checking as a manual save.
    ///
    /// The router answers 404 when it holds no leg by this name; that is its
    /// answer, returned verbatim, and not something this helper hides.
    public static func choose(
        _ peer: VerifiedPeer,
        console: URL,
        token: String,
        client: LegEditClient = LegEditClient()
    ) async -> Result<LegEditReceipt, LegEditError> {
        await client.apply(edit(for: peer), to: name(for: peer),
                           console: console, token: token)
    }
}
