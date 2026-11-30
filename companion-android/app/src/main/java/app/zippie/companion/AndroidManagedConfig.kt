package app.zippie.companion

import android.content.Context
import android.content.RestrictionsManager
import android.os.Bundle

/**
 * The Android half of managed configuration: read the restrictions Bundle and
 * hand it to [ManagedConfig] as a plain map.
 *
 * DELIBERATELY DECIDES NOTHING. Every rule about precedence, blank values and
 * port validity lives in [ManagedConfig], where the JVM unit tests reach it.
 * This file exists only because `RestrictionsManager` cannot be constructed off
 * a device, and it is kept to a shape where being wrong is obvious on sight.
 */
object AndroidManagedConfig {
    private const val KEY_MANAGED_TOKEN_ACTIVE = "managedAnnounceTokenActive"

    /** The restrictions this app has been given, flattened. Empty when the
     *  device is unmanaged or no policy has been set - both ordinary. */
    fun read(context: Context): Map<String, Any?> {
        val rm = context.getSystemService(Context.RESTRICTIONS_SERVICE) as? RestrictionsManager
            ?: return emptyMap()
        val b: Bundle = rm.applicationRestrictions ?: return emptyMap()
        return ManagedConfig.KEYS.mapNotNull { k ->
            if (b.containsKey(k)) k to b.get(k) else null
        }.toMap()
    }

    /**
     * Configuration with MDM policy applied over stored values.
     *
     * The single call site everything else should use, so no code path can read
     * stored configuration and miss the policy on top of it - which would look
     * like the MDM setting being ignored at random.
     */
    @Synchronized
    fun effectiveConfig(context: Context): RelayConfiguration {
        val managed = read(context)
        val managedTokenActive = ManagedConfig.KEY_TOKEN in managed
        val devicePrefs = RelayConfiguration.stablePrefs(context)
        val wasManagedTokenActive = devicePrefs.getBoolean(KEY_MANAGED_TOKEN_ACTIVE, false)
        val stored = RelayConfiguration.load(context)
        val mustClearLocalToken = managedTokenActive || wasManagedTokenActive
        if (managedTokenActive) {
            devicePrefs.edit().putBoolean(KEY_MANAGED_TOKEN_ACTIVE, true).commit()
        }
        if (mustClearLocalToken && stored.announceToken.isNotEmpty()) {
            // Remove any locally stored token so removing this policy cannot
            // restore a credential that the MDM just revoked.
            val cleared = RelayConfiguration.saveAnnounceToken(context, "")
            if (cleared && !managedTokenActive) {
                devicePrefs.edit().putBoolean(KEY_MANAGED_TOKEN_ACTIVE, false).commit()
            }
        } else if (wasManagedTokenActive && !managedTokenActive) {
            devicePrefs.edit().putBoolean(KEY_MANAGED_TOKEN_ACTIVE, false).commit()
        }
        val safeStored = if (mustClearLocalToken) stored.copy(announceToken = "") else stored
        return ManagedConfig.merge(safeStored, managed)
    }

    fun shouldAutoStart(context: Context): Boolean = ManagedConfig.autoStart(read(context))
}
