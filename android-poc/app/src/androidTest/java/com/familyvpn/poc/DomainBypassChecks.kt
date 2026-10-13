package com.familyvpn.poc

import android.app.Activity
import android.app.Instrumentation
import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ImageButton
import android.widget.TextView
import io.nekohasekai.libbox.Libbox
import org.json.JSONArray
import org.json.JSONObject

internal class DomainBypassChecks(private val test: Instrumentation) {
    private val context = test.targetContext
    private fun onUi(action: () -> Unit) {
        var failure: Throwable? = null
        test.runOnMainSync { failure = runCatching(action).exceptionOrNull() }
        failure?.let { throw it }
    }
    private fun views(root: View): List<View> = listOf(root) +
        if (root is ViewGroup) (0 until root.childCount).flatMap { views(root.getChildAt(it)) } else emptyList()

    fun run() {
        val original = AppPreferences.bypass(context)
        val language = AppPreferences.language(context)
        val theme = AppPreferences.theme(context)
        try {
            val legacy = setOf("com.android.chrome")
            context.getSharedPreferences("app_settings", 0).edit().putStringSet("bypass", legacy)
                .remove("bypass_domains").remove("bypass_subdomains").commit()
            check(AppPreferences.bypass(context) == BypassSettings(legacy))
            val settings = BypassSettings(legacy, setOf("example.com"), false)
            AppPreferences.setBypass(context, settings)
            check(AppPreferences.bypass(context) == settings)
            check(runCatching { AppPreferences.setBypass(context, settings.copy(domains = setOf("*.com"))) }.isFailure)
            check(AppPreferences.bypass(context) == settings)
            checkConfig()
            AppPreferences.setBypass(context, BypassSettings())
            checkUi()
        } finally {
            AppPreferences.setBypass(context, original)
            AppPreferences.setLanguage(context, language)
            AppPreferences.setTheme(context, theme)
        }
    }

    private fun checkConfig() {
        SingBoxRuntime.ensureSetup(context)
        val base = JSONObject().put("dns", JSONObject().put("servers", JSONArray().put(
            JSONObject().put("type", "udp").put("tag", "resolver").put("server", "1.1.1.1")))
            .put("rules", JSONArray().put(JSONObject().put("domain", JSONArray().put("kept.test")).put("action", "route").put("server", "resolver"))))
            .put("inbounds", JSONArray().put(JSONObject().put("type", "tun").put("tag", "tun").put("address", JSONArray().put("172.19.0.1/30"))))
            .put("outbounds", JSONArray().put(JSONObject().put("type", "direct").put("tag", "family-domain-direct")))
            .put("route", JSONObject().put("final", "family-domain-direct").put("rules", JSONArray().put(JSONObject().put("ip_is_private", true).put("outbound", "family-domain-direct"))))
        val before = base.toString()
        val copy = JSONObject(before)
        DomainBypassRules.apply(copy, emptySet(), true)
        check(copy.toString() == before)
        for (suffix in listOf(false, true)) {
            val runtime = JSONObject(before)
            DomainBypassRules.apply(runtime, setOf("example.com"), suffix)
            Libbox.checkConfig(runtime.toString())
            check(runtime.getJSONObject("dns").getJSONArray("servers").toString() == base.getJSONObject("dns").getJSONArray("servers").toString())
            check(runtime.getJSONObject("dns").getJSONArray("rules").toString() == base.getJSONObject("dns").getJSONArray("rules").toString())
            val routes = runtime.getJSONObject("route").getJSONArray("rules")
            check(routes.getJSONObject(0).getString("action") == "hijack-dns")
            check(routes.getJSONObject(1).getString("action") == "sniff")
            check(routes.getJSONObject(2).getJSONArray(if (suffix) "domain_suffix" else "domain").getString(0) == "example.com")
            check(routes.getJSONObject(2).getString("outbound") == "family-domain-direct-1")
            check(routes.getJSONObject(3).toString() == base.getJSONObject("route").getJSONArray("rules").getJSONObject(0).toString())
            check(base.toString() == before)
        }
        val invalid = JSONObject(before).apply { remove("dns") }
        check(runCatching { DomainBypassRules.apply(invalid, setOf("example.com"), true) }.exceptionOrNull() is DomainBypassUnsupported)
        check(invalid.getJSONArray("outbounds").length() == 1)
        // Exercise the API-profile config path with a public, non-secret synthetic endpoint.
        val profile = JSONObject().put("schema_version", 1)
            .put("policy", JSONObject().put("routing", "full_tunnel").put("dns", "remote"))
            .put("endpoint", JSONObject().put("address", "192.0.2.1").put("port", 443))
            .put("vless", JSONObject().put("encryption", "none").put("uuid", "00000000-0000-4000-8000-000000000001"))
            .put("reality", JSONObject().put("server_name", "example.com").put("fingerprint", "chrome").put("public_key", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA").put("short_id", ""))
        val api = JSONObject(ClientProfile.buildConfig(profile))
        DomainBypassRules.apply(api, setOf("example.com"), true)
        Libbox.checkConfig(api.toString())
    }

    private fun checkUi() {
        var activity = test.startActivitySync(Intent(context, SettingsActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        fun label(id: Int) = AppPreferences.localized(context).getString(id)
        fun click(id: Int) = onUi {
            views(activity.window.decorView).filterIsInstance<Button>().single { it.text.toString() == label(id) }.performClick()
        }
        fun hasDomain() = views(activity.window.decorView).filterIsInstance<ImageButton>().any {
            it.contentDescription == AppPreferences.localized(context).getString(R.string.remove_domain, "example.com")
        }
        fun field() = views(activity.window.decorView).filterIsInstance<EditText>().single { it.hint?.toString() == label(R.string.domain_input) }
        try {
            test.waitForIdleSync()
            click(R.string.english)
            click(R.string.bypass_domains)
            onUi { field().setText("https://EXAMPLE.COM./path") }
            click(R.string.add_domain)
            onUi { check(hasDomain()); check(!views(activity.window.decorView).filterIsInstance<Button>().single { it.text.toString() == label(R.string.add_domain) }.isEnabled) }
            check(AppPreferences.bypass(context).domains.isEmpty())
            click(R.string.bypass_apps); click(R.string.bypass_domains)
            onUi { check(hasDomain()); check(field().text.toString() == "https://EXAMPLE.COM./path") }
            click(R.string.light_theme); click(R.string.russian); click(R.string.dark_theme)
            onUi { check(hasDomain()) }
            val monitor = test.addMonitor(SettingsActivity::class.java.name, null, false)
            onUi { activity.recreate() }
            activity = monitor.waitForActivityWithTimeout(10_000) ?: error("DOMAIN_RECREATION_TIMEOUT")
            test.removeMonitor(monitor); test.waitForIdleSync()
            onUi {
                check(hasDomain()); check(field().text.toString() == "https://EXAMPLE.COM./path")
                views(activity.window.decorView).filterIsInstance<CheckBox>().single { it.text.toString() == label(R.string.include_subdomains) }.isChecked = false
            }
            onUi { FamilyVpnService.running = true }
            try {
                click(R.string.apply)
                test.waitForIdleSync()
                var dialog = false
                repeat(50) {
                    onUi { if (!activity.hasWindowFocus()) dialog = true }
                    if (!dialog) android.os.SystemClock.sleep(100)
                }
                check(dialog)
                test.sendKeyDownUpSync(android.view.KeyEvent.KEYCODE_BACK)
                test.waitForIdleSync()
                check(AppPreferences.bypass(context) == BypassSettings())
                onUi { check(hasDomain()) }
            } finally { onUi { FamilyVpnService.running = false } }
            click(R.string.apply)
            repeat(50) { if (AppPreferences.bypass(context).domains.isEmpty()) android.os.SystemClock.sleep(100) }
            check(AppPreferences.bypass(context) == BypassSettings(domains = setOf("example.com"), includeSubdomains = false))
            onUi {
                views(activity.window.decorView).filterIsInstance<ImageButton>().single { it.contentDescription == AppPreferences.localized(context).getString(R.string.remove_domain, "example.com") }.performClick()
                check(!hasDomain())
            }
            check(AppPreferences.bypass(context).domains == setOf("example.com"))
            click(R.string.apply)
            repeat(50) { if (AppPreferences.bypass(context).domains.isNotEmpty()) android.os.SystemClock.sleep(100) }
            check(AppPreferences.bypass(context).domains.isEmpty())
        } finally { onUi { activity.finish() } }
    }
}
