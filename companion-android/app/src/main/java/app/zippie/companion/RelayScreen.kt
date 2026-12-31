package app.zippie.companion

import android.content.Intent
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import app.zippie.companion.design.Hairline as Rule
import app.zippie.companion.design.Ink
import app.zippie.companion.design.Kind
import app.zippie.companion.design.Space

/**
 * This phone's own half of the bond: whether it is contributing, the single
 * control that changes that, and the fallback nobody should need.
 *
 * ORDERED THE WAY RelayScreen.swift ORDERS ITSELF, and for the same stated
 * reason: "it now opens with the state, then the single control that changes
 * it, then the numbers backing it, and only then the endpoint fields... ordered
 * by what the reader needs first" rather than the order the features were
 * built in. This file WAS that build order - carrier and wifi address printed
 * above the verdict that explains why they matter - moved here verbatim out of
 * StatusScreen.kt (#parity), which is the moment to fix the ordering along with
 * the address.
 *
 * SPLIT OUT OF StatusScreen.kt, not rewritten. Every sentence, every colour
 * rule and every test this content had stays true; only its screen changed.
 * The screen it left behind was the one the operator actually opens (see
 * StatusScreen.kt's own header comment), and it had grown to hold a router
 * write token editor a glance from a dashboard never needed to see.
 */
@Composable
fun RelayScreen(
    state: BondUiState,
    onStartRelay: () -> Unit,
    onStopRelay: () -> Unit,
    onStartClient: () -> Unit,
    onSaveEndpoints: (String, String, String) -> Unit,
    onSaveToken: (String) -> Unit,
    onRequestExemption: () -> Unit,
    onContributeChanged: (Boolean) -> Unit,
    onRoamingAllowedChanged: (Boolean) -> Unit,
) {
    Column(
        Modifier
            .verticalScroll(rememberScrollState())
            .padding(horizontal = Space.margin, vertical = Space.roomy),
    ) {
        SectionTitle("This phone")
        ContributeSwitch(onContributeChanged)
        RoamingSwitch(onRoamingAllowedChanged)
        RelaySection(state, onStartRelay, onStopRelay, onSaveEndpoints, onSaveToken, onRequestExemption)

        Spacer(Modifier.height(Space.section))
        SectionTitle("Client mode")
        Text(
            // Said before the tap: this takes over the phone's whole internet.
            "Sends all of this phone's traffic home over its own Wi-Fi and cellular. " +
                "It starts only on a phone that is paired for it, and while home does " +
                "not answer this phone has no internet. To stop it, disconnect Zippie under " +
                "VPN in Android's settings. Not yet tried on a phone.",
            style = Kind.caption,
            color = Ink.secondary,
        )
        Spacer(Modifier.height(8.dp))
        OutlinedButton(onClick = onStartClient, colors = ButtonDefaults.outlinedButtonColors(contentColor = Ink.live)) { Text("Start client mode") }
    }
}

@Composable
private fun RelaySection(
    state: BondUiState,
    onStartRelay: () -> Unit,
    onStopRelay: () -> Unit,
    onSaveEndpoints: (String, String, String) -> Unit,
    onSaveToken: (String) -> Unit,
    onRequestExemption: () -> Unit,
) {
    val stats = state.relay?.stats
    val verdict = state.relayVerdict(optOut = AndroidManagedConfig.optOut(LocalContext.current))

    // THE STATE COMES FIRST, matching RelayScreen.swift's `header`. This used
    // to be three sentences below the carrier and wifi-address readout that
    // explains it - which is the exact "opened on a control... the thing you
    // actually came for three sections down" complaint RelayScreen.swift's own
    // header comment makes about ITS previous version.
    val alarmed = verdict is RelayVerdict.NotReporting || verdict.showBatterySettings
    Text(
        verdict.headline,
        style = Kind.body,
        color = if (alarmed) Ink.down else Ink.primary,
    )
    Text(
        // Not yet named on Android - see the note on RelayVerdict.detail(router:)
        // for why there is no display-name source here to pass.
        verdict.detail(),
        style = Kind.caption,
        color = if (alarmed) Ink.down else Ink.secondary,
    )

    // The verdict's detail already gives the reason. Offer the action
    // beside it only while the report is current and the relay is enabled.
    if (verdict.showBatterySettings) {
        Spacer(Modifier.height(Space.base))
        OutlinedButton(
            onClick = onRequestExemption,
            colors = ButtonDefaults.outlinedButtonColors(contentColor = Ink.live),
        ) {
            Text("Open Battery Settings", style = Kind.label)
        }
    }

    Spacer(Modifier.height(Space.base))
    if (verdict.showStart) {
        Button(
            onClick = onStartRelay,
            colors = ButtonDefaults.buttonColors(containerColor = Ink.live, contentColor = Ink.ground),
        ) { Text("Start contributing", style = Kind.label) }
    } else if (verdict.showStop) {
        OutlinedButton(
            onClick = onStopRelay,
            colors = ButtonDefaults.outlinedButtonColors(contentColor = Ink.live),
        ) { Text("Stop contributing", style = Kind.label) }
    }

    // THE NUMBERS BACKING IT, next - matching RelayScreen.swift's ordering.
    // Raw measurements, shown only while the report is live and current - a
    // corpse's byte counts sitting under "not reporting" would look like more
    // evidence when they are the opposite.
    if (stats != null && verdict.showStop && verdict !is RelayVerdict.NotReporting) {
        Spacer(Modifier.height(Space.base))
        Text(
            "${Fmt.bytes(stats.upBytes)} up in ${stats.upDatagrams} datagrams, " +
                "${Fmt.bytes(stats.downBytes)} down in ${stats.downDatagrams}.",
            style = Kind.caption,
            color = Ink.secondary,
        )
        Text(
            if (stats.budget.isConfigured) {
                "Budget: ${Fmt.bytes(stats.dayUsedBytes)} today, " +
                    "${Fmt.bytes(stats.monthUsedBytes)} this month."
            } else {
                "No data cap set, so the relay will spend whatever the bond asks for."
            },
            style = Kind.caption,
            color = Ink.secondary,
        )
        if (stats.rejectedSources > 0) {
            Text(
                "Refused ${stats.rejectedSources} datagrams from senders that were not the router.",
                style = Kind.caption,
                color = Ink.secondary,
            )
        }
        stats.budgetExhausted?.let {
            // Not an error colour: the budget working as designed is not a
            // fault, and colouring it red would train the reader to fix it.
            Text("$it (${stats.budgetBlocked} datagrams refused)",
                style = Kind.caption)
        }
        stats.announce?.let {
            // NOT an error colour by default. "No token set" is a configuration
            // fact, and a refusal is the router's answer - only the second is
            // worth alarming about.
            Text(
                it,
                style = Kind.caption,
                color = Ink.secondary,
            )
        }
        // Red only while it is still happening. A fault that is over stays on
        // the screen in the supporting colour, because a relay that drops now
        // and then should not look like one that never has.
        for (line in RelayFaultLines.of(stats.faults, state.relay?.updatedAtMs ?: state.nowMs)) {
            Text(line.text, style = Kind.caption, color = if (line.alarming) Ink.down else Ink.secondary)
        }
    }

    // THE ENDPOINT, last before the fallback - matching RelayScreen.swift's
    // `endpoint` section. A carrier name is something iOS cannot report at
    // all, so it is stated here rather than inferred from the router's
    // hand-written leg label.
    Spacer(Modifier.height(Space.base))
    Text(
        state.carrier?.summary?.let { "Carrier: $it" } ?: "Carrier: not reported by the radio",
        style = Kind.caption,
        color = Ink.secondary,
    )
    Text(
        state.localIp?.let { "Wifi address: $it, listening on ${state.listenPort}" }
            ?: "No wifi address, so no leg can be matched to this phone",
        style = Kind.caption,
        color = Ink.secondary,
    )

    EndpointSettings(state, onSaveEndpoints)
    AnnounceSettings(state, onSaveToken)
}

@Composable
private fun RelayFieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Ink.live,
    unfocusedBorderColor = Ink.rule,
    disabledBorderColor = Ink.rule,
    cursorColor = Ink.live,
    focusedLabelColor = Ink.live,
    unfocusedLabelColor = Ink.secondary,
    disabledLabelColor = Ink.secondary,
    focusedTextColor = Ink.primary,
    unfocusedTextColor = Ink.primary,
    disabledTextColor = Ink.secondary,
)

/**
 * Editable endpoint settings for unmanaged installs, with clear MDM indicators
 * when managed policy controls a field so local edits never silently fail.
 */
@Composable
private fun EndpointSettings(
    state: BondUiState,
    onSaveEndpoints: (String, String, String) -> Unit,
) {
    var homeHost by remember { mutableStateOf(state.homeHost) }
    var homePort by remember { mutableStateOf(state.homePort.toString()) }
    var consoleLanHost by remember { mutableStateOf(state.consoleLanHost) }

    LaunchedEffect(state.homeHost, state.homePort, state.consoleLanHost) {
        homeHost = state.homeHost
        homePort = state.homePort.toString()
        consoleLanHost = state.consoleLanHost
    }

    val homeHostManaged = ManagedConfig.KEY_HOME_HOST in state.managedKeys
    val homePortManaged = ManagedConfig.KEY_HOME_PORT in state.managedKeys
    val consoleManaged = ManagedConfig.KEY_CONSOLE_LAN_HOST in state.managedKeys
    val allManaged = homeHostManaged && homePortManaged && consoleManaged
    val fieldColors = RelayFieldColors()

    Spacer(Modifier.height(16.dp))
    SectionTitle("Endpoint settings")
    if (homeHostManaged || homePortManaged || consoleManaged) {
        Text(
            "Fields marked as managed are controlled by MDM policy and cannot be overwritten locally.",
            style = Kind.caption,
            color = Ink.secondary,
        )
        Spacer(Modifier.height(8.dp))
    }

    EndpointTextField(
        value = homeHost,
        onValueChange = { homeHost = it },
        label = "Home host",
        managed = homeHostManaged,
        colors = fieldColors,
    )
    Spacer(Modifier.height(8.dp))
    EndpointTextField(
        value = homePort,
        onValueChange = { homePort = it },
        label = "Home port",
        managed = homePortManaged,
        keyboardType = KeyboardType.Number,
        colors = fieldColors,
    )
    Spacer(Modifier.height(8.dp))
    EndpointTextField(
        value = consoleLanHost,
        onValueChange = { consoleLanHost = it },
        label = "Router console (host:port)",
        managed = consoleManaged,
        colors = fieldColors,
    )

    state.endpointError?.let { error ->
        Spacer(Modifier.height(8.dp))
        Text(error, style = Kind.caption, color = Ink.down)
    }
    if (state.endpointSaved && state.endpointError == null) {
        Spacer(Modifier.height(8.dp))
        Text(
            "Endpoint settings saved. Restart the relay if it is already running.",
            style = Kind.caption,
            color = Ink.secondary,
        )
    }

    Spacer(Modifier.height(8.dp))
    OutlinedButton(
        onClick = { onSaveEndpoints(homeHost, homePort, consoleLanHost) },
        enabled = !allManaged,
        colors = ButtonDefaults.outlinedButtonColors(contentColor = Ink.live),
    ) {
        Text("Save endpoint settings")
    }
}

@Composable
private fun EndpointTextField(
    value: String,
    onValueChange: (String) -> Unit,
    label: String,
    managed: Boolean,
    colors: androidx.compose.material3.TextFieldColors,
    keyboardType: KeyboardType = KeyboardType.Uri,
) {
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        label = { Text(if (managed) "$label (MDM)" else label) },
        supportingText = if (managed) {
            { Text("Controlled by MDM", style = Kind.caption, color = Ink.secondary) }
        } else {
            null
        },
        enabled = !managed,
        singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = keyboardType),
        modifier = Modifier.fillMaxWidth(),
        textStyle = Kind.body,
        colors = colors,
    )
}

/**
 * The one thing this phone needs from a person before it can join the bond.
 *
 * WHY IT IS ON THIS SCREEN AT ALL. Announcing is authenticated - the router
 * answers 401 without the token - and there is no settings screen to put it on.
 * A build with no way to enter the token would be an announce path that can
 * never run, which is worse than not having one: it looks finished.
 *
 * Masked, never echoed back, and never logged. The field starts empty even when
 * a token IS stored, because reading one back onto a screen is how a token ends
 * up in a screenshot of a bug report.
 */
@Composable
private fun AnnounceSettings(state: BondUiState, onSaveToken: (String) -> Unit) {
    var typed by remember { mutableStateOf("") }

    Spacer(Modifier.height(16.dp))
    Text(
        state.legName?.let { "This phone announces itself as \"$it\"." }
            ?: "This phone has not chosen a leg name yet.",
        style = Kind.caption,
        color = Ink.secondary,
    )
    Text(
        if (state.hasAnnounceToken) {
            "A console write token is stored, so this phone can announce itself. " +
                "A token saved while the relay is running takes effect when it is " +
                "next started."
        } else {
            "No console write token, so the router will refuse to add this phone " +
                "as a leg. It is the router's <state_dir>/console_token " +
                "(/etc/zippie/state/console_token on GL-MT3000)."
        },
        style = Kind.caption,
        color = Ink.secondary,
    )
    Spacer(Modifier.height(8.dp))
    OutlinedTextField(
        value = typed,
        onValueChange = { typed = it },
        label = { Text("Console write token") },
        singleLine = true,
        visualTransformation = PasswordVisualTransformation(),
        modifier = Modifier.fillMaxWidth(),
        textStyle = Kind.body,
        // The caret and the focus ring ship as Material defaults and belong to
        // no design system until they are named.
        colors = OutlinedTextFieldDefaults.colors(
            focusedBorderColor = Ink.live,
            unfocusedBorderColor = Ink.rule,
            cursorColor = Ink.live,
            focusedLabelColor = Ink.live,
            unfocusedLabelColor = Ink.secondary,
            focusedTextColor = Ink.primary,
            unfocusedTextColor = Ink.primary,
        ),
    )
    Spacer(Modifier.height(8.dp))
    OutlinedButton(
        onClick = {
            onSaveToken(typed)
            typed = ""
        },
        colors = ButtonDefaults.outlinedButtonColors(contentColor = Ink.live),
    ) {
        // Saving an empty field is how a token is REMOVED, which is the only
        // way to stop a phone announcing without uninstalling the app.
        Text(if (typed.isBlank()) "Clear the stored token" else "Save the token")
    }
}

/**
 * The owner's "Contribute to Zippie" switch (zippie#522). Off stops the relay and
 * all background work until it is switched back on. Muster's `relay=off` holds the
 * switch off and says so: a switch that will not turn on has to say why.
 */
@Composable
private fun ContributeSwitch(onChanged: (Boolean) -> Unit) {
    val context = LocalContext.current
    val optOut = AndroidManagedConfig.optOut(context)
    var contribute by remember { mutableStateOf(RelayConfiguration.contributeSwitchOn(context)) }
    val musterHolds = optOut == OptOut.Muster
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text("Contribute to Zippie", style = Kind.body)
            Text(
                when {
                    musterHolds -> "Set by muster. This phone is off, and the switch cannot turn it on."
                    optOut == OptOut.Phone -> "Off. This phone does no relay or background work until you switch it on."
                    else -> "On. This phone lends its cellular to the bond."
                },
                style = Kind.body,
            )
        }
        Switch(
            checked = contribute && !musterHolds,
            enabled = !musterHolds,
            onCheckedChange = { next ->
                contribute = next
                onChanged(next)
            },
        )
    }
}

/** The owner's word on roaming. Off, a phone that roams leaves the bond by itself. */
@Composable
private fun RoamingSwitch(onChanged: (Boolean) -> Unit) {
    val context = LocalContext.current
    var allowed by remember { mutableStateOf(RoamingChoice.allowed(context)) }
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text("Relay while roaming", style = Kind.body)
            Text(
                if (allowed) {
                    "On. The bond uses this phone's mobile data on other carriers' networks too, which may cost extra."
                } else {
                    "Off. While this phone roams, the bond does not use its mobile data."
                },
                style = Kind.body,
            )
        }
        Switch(
            checked = allowed,
            onCheckedChange = { next ->
                allowed = next
                onChanged(next)
            },
        )
    }
}
