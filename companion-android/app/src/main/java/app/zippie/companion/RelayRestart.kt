package app.zippie.companion

import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withTimeoutOrNull

/**
 * The wait between stopping a relay and starting it again (#777).
 *
 * The service answers a stop with `stopSelf()`, which also drops a start
 * command that is already queued. A start sent straight after the stop could
 * therefore vanish and leave no relay at all.
 */
object RelayRestart {
    const val STOP_TIMEOUT_MS = 2_000L

    /** True once the service has cleared its report, which it does as it is
     *  destroyed. False when it has not within [timeoutMs]. */
    suspend fun awaitStopped(
        report: StateFlow<RelayReport?>,
        timeoutMs: Long = STOP_TIMEOUT_MS,
    ): Boolean = withTimeoutOrNull(timeoutMs) {
        report.first { it == null }
        true
    } ?: false
}
