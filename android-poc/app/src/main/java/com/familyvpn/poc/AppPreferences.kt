package com.familyvpn.poc

import android.content.Context
import android.content.res.Configuration
import android.content.pm.PackageManager
import org.json.JSONObject
import java.io.File
import java.util.Locale

internal object AppPreferences {
    private fun prefs(context: Context) = context.getSharedPreferences("app_settings", Context.MODE_PRIVATE)
    fun language(context: Context): String = prefs(context).getString("language", null)
        ?: if (Locale.getDefault().language == "ru") "ru" else "en"
    fun theme(context: Context): String = prefs(context).getString("theme", "system") ?: "system"
    fun setLanguage(context: Context, value: String) {
        require(value in setOf("ru", "en"))
        check(prefs(context).edit().putString("language", value).commit())
    }
    fun setTheme(context: Context, value: String) {
        require(value in setOf("system", "light", "dark"))
        check(prefs(context).edit().putString("theme", value).commit())
    }
    fun localized(context: Context): Context {
        val config = Configuration(context.resources.configuration)
        config.setLocale(Locale.forLanguageTag(language(context)))
        return context.createConfigurationContext(config)
    }
    fun exclusions(context: Context): Set<String> =
        prefs(context).getStringSet("bypass", emptySet())!!.toSet() - context.packageName
    fun setExclusions(context: Context, values: Set<String>) {
        setBypass(context, bypass(context).copy(applications = values))
    }
    fun bypass(context: Context) = BypassSettings(
        exclusions(context), prefs(context).getStringSet("bypass_domains", emptySet())!!.toSet(),
        prefs(context).getBoolean("bypass_subdomains", true),
    )
    fun setBypass(context: Context, settings: BypassSettings) {
        val domains = settings.domains.map(DomainNormalizer::normalize).toSet()
        check(prefs(context).edit().putStringSet("bypass", settings.applications - context.packageName)
            .putStringSet("bypass_domains", domains).putBoolean("bypass_subdomains", settings.includeSubdomains).commit())
    }
}

internal class BypassConflict : IllegalArgumentException("BYPASS_CONFLICT")

internal object BypassPolicy {
    fun merge(included: Set<String>, existing: Set<String>, selected: Set<String>): Set<String> {
        if (included.isNotEmpty() && selected.isNotEmpty()) throw BypassConflict()
        if (included.isNotEmpty() && existing.isNotEmpty()) throw BypassConflict()
        return existing + selected
    }
}

internal object RuntimeConfig {
    fun forValidation(context: Context, settings: BypassSettings): String {
        FamilyVpnService.activeConnection?.let { return prepare(context, it.source, settings) }
        if (SecureClientStore.load(context) != null || File(context.filesDir, "reference-profile.json").isFile) {
            return build(context, settings.applications, settings.domains, settings.includeSubdomains)
        }
        // Before sign-in, validate the local rule structure; the real profile is checked on import/sign-in.
        val emptyProfile = JSONObject()
            .put("dns", JSONObject().put("servers", org.json.JSONArray().put(
                JSONObject().put("type", "udp").put("tag", "resolver").put("server", "1.1.1.1"))))
            .put("inbounds", org.json.JSONArray())
            .put("outbounds", org.json.JSONArray().put(JSONObject().put("type", "direct").put("tag", "direct")))
            .put("route", JSONObject().put("final", "direct"))
        return prepare(context, emptyProfile.toString(), settings)
    }

    fun build(context: Context, selected: Set<String> = AppPreferences.exclusions(context),
        domains: Set<String> = AppPreferences.bypass(context).domains,
        includeSubdomains: Boolean = AppPreferences.bypass(context).includeSubdomains): String {
        val saved = SecureClientStore.load(context)
        val source = if (saved != null) ClientProfile.buildConfig(ManagedProfiles.profile(saved))
            else ReferenceConfig.prepare(File(context.filesDir, "reference-profile.json").readText())
        return prepare(context, source, BypassSettings(selected, domains, includeSubdomains))
    }

    fun snapshot(context: Context, settingsOnly: Boolean = false): ConnectionSnapshot {
        val settings = AppPreferences.bypass(context)
        if (settingsOnly) {
            val active = FamilyVpnService.activeConnection ?: throw ConnectionUnavailable()
            if (active.pilot != null) return active
            return active.copy(config = prepare(context, active.source, settings), runtimeId = java.util.UUID.randomUUID().toString())
        }
        XhttpPilot.snapshot(context)?.let { return it }
        if (XhttpPilot.portalEnabled(context)) throw ConnectionUnavailable()
        val saved = SecureClientStore.load(context)
        val profile = saved?.let { ManagedProfiles.profile(it) }
        val source = if (profile != null) ClientProfile.buildConfig(profile)
            else ReferenceConfig.prepare(File(context.filesDir, "reference-profile.json").readText())
        return ConnectionSnapshot(source, prepare(context, source, settings),
            saved?.let(ManagedProfiles::owner).orEmpty(), saved?.selectedConnectionId,
            profile?.getString("server_id") ?: "imported", profile?.optString("display_name") ?: "Imported profile",
            saved?.profileSet?.optBoolean("connection_diagnostics") == true)
    }

    /** Validate a candidate profile with local bypass settings before replacing the stored profile. */
    fun prepare(context: Context, source: String, settings: BypassSettings = AppPreferences.bypass(context)): String {
        val json = JSONObject(source)
        val inbounds = json.getJSONArray("inbounds")
        fun installed(packageName: String): Boolean {
            if (packageName == context.packageName) return false
            return try {
                @Suppress("DEPRECATION")
                context.packageManager.getPackageInfo(packageName, 0)
                true
            } catch (_: PackageManager.NameNotFoundException) { false }
        }
        val activeSelection = settings.applications.filter(::installed).toSet()
        for (index in 0 until inbounds.length()) {
            val tun = inbounds.getJSONObject(index)
            if (tun.optString("type") != "tun") continue
            fun packages(name: String): Set<String> {
                val array = tun.optJSONArray(name) ?: return emptySet()
                return (0 until array.length()).map { array.getString(it) }.toSet()
            }
            val merged = BypassPolicy.merge(packages("include_package"), packages("exclude_package"), activeSelection)
            tun.put("exclude_package", org.json.JSONArray(merged.filter(::installed)))
        }
        DomainBypassRules.apply(json, settings.domains, settings.includeSubdomains)
        return json.toString()
    }
}

internal data class ConnectionSnapshot(
    val source: String, val config: String, val owner: String, val connectionId: String?,
    val serverId: String, val displayName: String, val connectionDiagnostics: Boolean,
    val runtimeId: String = java.util.UUID.randomUUID().toString(),
    val pilot: XhttpPilot? = null,
)
