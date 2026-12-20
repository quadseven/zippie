package app.zippie.companion

import android.content.Context
import androidx.glance.GlanceId
import androidx.glance.action.ActionParameters
import androidx.glance.appwidget.action.ActionCallback
import androidx.glance.appwidget.updateAll

/**
 * A tap on the widget's "Contribute" line (#522). The layout passes which way
 * to flip, from [WidgetContribute.of] at the moment it drew the line, and this
 * redraws every tile at once so the widget does not keep showing the old state.
 */
class ContributeToggleAction : ActionCallback {
    override suspend fun onAction(context: Context, glanceId: GlanceId, parameters: ActionParameters) {
        if (parameters[SWITCH_ON] == true) {
            ContributeControl.switchOn(context)
        } else {
            ContributeControl.switchOff(context)
        }
        RelayWidget().updateAll(context)
    }

    companion object {
        val SWITCH_ON = ActionParameters.Key<Boolean>("switch_on")
    }
}
