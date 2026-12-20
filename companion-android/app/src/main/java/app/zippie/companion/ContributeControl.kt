package app.zippie.companion

import android.content.Context
import android.content.Intent

/**
 * The one path that flips the owner's "Contribute to Zippie" switch (#522),
 * shared by the app's switch and the widget's, so the two cannot drift apart.
 */
object ContributeControl {
    private const val TAG = "ZippieContribute"

    /**
     * Store the switch off, cancel the boot retry or supervision alarm, then stop
     * the relay through its own stop action. Order matters: the switch is stored
     * first, so a retry that fires in between already reads the opt-out.
     */
    fun switchOff(context: Context) {
        RelayConfiguration.setContributeSwitch(context, false)
        BootLog.record(context, TAG, "contribute: switched off")
        BootReceiver.cancelRetry(context)
        context.startForegroundService(
            Intent(context, RelayService::class.java).setAction(RelayService.ACTION_STOP),
        )
    }

    /**
     * Store the switch on and start the relay, unless muster still holds the phone
     * off. The widget calls this; the app keeps its own start path because it asks
     * for the notification permission first.
     */
    fun switchOn(context: Context) {
        RelayConfiguration.setContributeSwitch(context, true)
        BootLog.record(context, TAG, "contribute: switched on")
        AndroidManagedConfig.optOut(context)?.let { optOut ->
            BootLog.record(context, TAG, "start refused: ${RelayOptOut.describe(optOut)}")
            return
        }
        context.startForegroundService(Intent(context, RelayService::class.java))
    }
}
