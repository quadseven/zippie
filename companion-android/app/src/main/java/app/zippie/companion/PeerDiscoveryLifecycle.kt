package app.zippie.companion

import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner

/**
 * Ties discovery to the app's foreground. Added to the process lifecycle,
 * it starts discovery on onStart and stops it on onStop, so NSD is not
 * browsing, and no listener stays registered, while the app is in the
 * background. The roster lambda is handed to discovery and read when a proof
 * is checked, so it is fetched off the main thread and a pairing made while
 * the app is open is used without waiting for the next foreground.
 */
class PeerDiscoveryLifecycle(
    private val discovery: PeerDiscovery,
    private val rosterJson: () -> String,
    private val onVerified: (String, VerifiedPeer) -> Unit,
    private val onRefused: (String, String) -> Unit,
    private val onLost: (String) -> Unit,
    /**
     * Called once discovery has stopped. Nothing is watched after this, so a
     * screen's peer list must not outlive it: a peer that left while the app
     * was backgrounded would otherwise stay drawn forever, since its lost
     * event was delivered to nobody.
     */
    private val onStopped: () -> Unit = {},
) : DefaultLifecycleObserver {

    override fun onStart(owner: LifecycleOwner) {
        // The lambda, not a value: discovery calls it when it checks a proof,
        // so a pairing made while browsing is used without waiting for the
        // next foreground, and this (main) thread never does the read.
        discovery.start(rosterJson, onVerified, onRefused, onLost)
    }

    override fun onStop(owner: LifecycleOwner) {
        discovery.stop()
        onStopped()
    }
}
