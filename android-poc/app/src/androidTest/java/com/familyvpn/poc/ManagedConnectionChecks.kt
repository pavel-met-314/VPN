package com.familyvpn.poc

import android.app.AlertDialog
import android.app.Instrumentation
import android.content.Intent
import android.util.AtomicFile
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import io.nekohasekai.libbox.Libbox
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.KeyStore
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import javax.crypto.Cipher
import javax.crypto.SecretKey

/** Synthetic fixtures only, encrypted Android storage and native config validation. */
internal class ManagedConnectionChecks(private val test: Instrumentation) {
    private val context = test.targetContext
    private fun profile(role: String = "primary") = JSONObject().put("schema_version", 1)
        .put("profile_id", if (role == "primary") "fixture-set" else "fixture-reserve")
        .put("server_id", "primary").put("display_name", "Synthetic").put("expires_at_ms", 0)
        .put("policy", JSONObject().put("routing", "full_tunnel").put("dns", "remote"))
        .put("endpoint", JSONObject().put("address", "192.0.2.1").put("port", if (role == "primary") 443 else 2443))
        .put("vless", JSONObject().put("encryption", "none").put("uuid", "00000000-0000-4000-8000-000000000001"))
        .put("reality", JSONObject().put("server_name", "example.com").put("fingerprint", "chrome")
            .put("public_key", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA").put("short_id", ""))
    private fun catalog(status: String = "available") = JSONObject().put("schema_version", 1)
        .put("profile_set_id", "fixture-set").put("default_connection_id", "primary")
        .put("connections", JSONArray().put(entry("primary")).put(entry("reserve", status)))
    private fun entry(role: String, status: String = "available") = JSONObject().put("connection_id", role)
        .put("node_id", "primary").put("display_name", role).put("status", status)
        .put("profile", if (status == "available") profile(role) else JSONObject.NULL)
    private fun merge(previous: SavedClient? = null, response: ProfileSetResponse = ProfileSetResponse(catalog())) =
        ManagedProfiles.merge(previous, response, "https://managed-fixture.invalid", previous?.refreshToken ?: "synthetic-refresh", "alice")
    private fun reject(action: () -> Unit) = check(runCatching(action).isFailure)
    private fun views(view: View): List<View> = listOf(view) +
        if (view is ViewGroup) (0 until view.childCount).flatMap { views(view.getChildAt(it)) } else emptyList()

    fun restartPhase(phase: String) {
        check(BuildConfig.DEBUG && context.packageName.endsWith(".debug"))
        if (phase == "cleanup") {
            val saved = checkNotNull(SecureClientStore.load(context))
            check(ManagedProfiles.owner(saved) == "https://managed-fixture.invalid|fixture-set")
            SecureClientStore.clear(context)
            AppPreferences.setBypass(context, BypassSettings())
            return
        }
        if (phase == "prepare") {
            check(SecureClientStore.load(context) == null)
            val saved = merge().copy(selectedConnectionId = "reserve", pendingRequestId = "a".repeat(32), authRequired = true)
            SecureClientStore.save(context, saved)
            AppPreferences.setBypass(context, BypassSettings(domains = setOf("restart.example")))
        } else {
            check(phase == "resume")
            val saved = checkNotNull(SecureClientStore.load(context))
            check(saved.selectedConnectionId == "reserve" && saved.pendingRequestId == "a".repeat(32))
            check(saved.authRequired && saved.refreshToken == "synthetic-refresh" && saved.username == "alice")
            check(ManagedProfiles.profile(saved).getJSONObject("endpoint").getInt("port") == 2443)
            check(AppPreferences.bypass(context).domains == setOf("restart.example"))
            check(FamilyVpnService.activeConnection == null && !FamilyVpnService.running)
            SecureClientStore.clear(context); AppPreferences.setBypass(context, BypassSettings())
        }
    }

    fun run(native: Boolean = false) {
        check(BuildConfig.DEBUG && context.packageName.endsWith(".debug"))
        check(SecureClientStore.load(context) == null && !FamilyVpnService.running)
        val bypass = AppPreferences.bypass(context)
        val language = AppPreferences.language(context); val theme = AppPreferences.theme(context)
        val autoSend = DiagnosticRepository.autoSend(context)
        val initial = ClientOperations.initialized.getAndSet(true)
        try {
            DiagnosticRepository.setAutoSend(context, false)
            migration()
            val saved = merge(checkNotNull(SecureClientStore.load(context)))
            check(saved.pendingRequestId == "b".repeat(32) && saved.authRequired && saved.username == "alice")
            check(saved.profile.getString("profile_id") == "fixture-set")
            val selected = ManagedProfiles.select(saved, "reserve")
            check(ManagedProfiles.owner(saved) == ManagedProfiles.owner(selected))
            SecureClientStore.save(context, selected.copy(authRequired = false, pendingRequestId = null))
            SecureClientStore.update(context) { ManagedProfiles.select(it, "primary") }
            val primary = RuntimeConfig.snapshot(context)
            SecureClientStore.update(context) { ManagedProfiles.select(it, "reserve") }
            val reserve = RuntimeConfig.snapshot(context)
            check(reserve.connectionId == "reserve" && reserve.serverId == "primary")
            SingBoxRuntime.ensureSetup(context); Libbox.checkConfig(reserve.config)
            FamilyVpnService.activeConnection = primary
            check(RuntimeConfig.snapshot(context, settingsOnly = true).connectionId == "primary")
            check(FamilyVpnService.activeConnection === primary)
            check(RuntimeConfig.snapshot(context).connectionId == "reserve")
            cachingAndFallback(selected)
            concurrentRefresh()
            diagnostics(primary, reserve)
            FamilyVpnService.activeConnection = null
            uiSelection()
            if (native) nativeRuntime()
            SecureClientStore.clear(context)
            imported()
        } finally {
            FamilyVpnService.activeConnection = null; FamilyVpnService.running = false
            SecureClientStore.clear(context); ClientSessionCoordinator.forgetAccess()
            ClientSessionCoordinator.requireLogin(context, false)
            AppPreferences.setBypass(context, bypass); AppPreferences.setLanguage(context, language); AppPreferences.setTheme(context, theme)
            DiagnosticRepository.setAutoSend(context, autoSend); ClientOperations.initialized.set(initial)
        }
    }

    private fun migration() {
        SecureClientStore.save(context, SavedClient("https://managed-fixture.invalid", "synthetic-refresh", profile()))
        val key = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }.getKey("family_vpn_client_v1", null) as SecretKey
        val old = JSONObject().put("portal_url", "https://managed-fixture.invalid").put("refresh_token", "synthetic-refresh")
            .put("profile", profile()).put("pending_request_id", "b".repeat(32)).put("auth_required", true).put("username", "alice")
        val cipher = Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.ENCRYPT_MODE, key) }
        val file = AtomicFile(File(context.filesDir, "client-state.bin"))
        val stream = file.startWrite()
        stream.write(cipher.iv + cipher.doFinal(old.toString().toByteArray())); file.finishWrite(stream)
        val restored = checkNotNull(SecureClientStore.load(context))
        check(restored.profileSet == null && restored.selectedConnectionId == "primary" && !restored.accessDenied)
        check(restored.pendingRequestId == "b".repeat(32) && restored.authRequired && restored.username == "alice")
    }

    private fun cachingAndFallback(saved: SavedClient) {
        val restored = checkNotNull(ManagedProfiles.restoreSession(saved, saved.portalUrl, "alice", "restored",
            ClientApiException(503, "PROFILE_UNAVAILABLE")))
        check(restored.selectedConnectionId == "reserve" && restored.refreshToken == "restored")
        check(!restored.authRequired && restored.pendingRequestId == null && ManagedProfiles.owner(restored) == ManagedProfiles.owner(saved))
        val deniedSession = checkNotNull(ManagedProfiles.restoreSession(saved, saved.portalUrl, "alice", "restored",
            ClientApiException(403, "VPN_ACCESS_DENIED")))
        reject { ManagedProfiles.profile(deniedSession) }
        check(ManagedProfiles.restoreSession(saved, saved.portalUrl, "bob", "restored", java.io.IOException()) == null)
        check(ManagedProfiles.restoreSession(saved, "https://other.invalid", "alice", "restored", java.io.IOException()) == null)
        val unavailable = merge(saved, ProfileSetResponse(catalog("unavailable")))
        check(unavailable.selectedConnectionId == "reserve")
        check(ManagedProfiles.profile(unavailable).getJSONObject("endpoint").getInt("port") == 2443)
        val disabled = merge(saved, ProfileSetResponse(catalog("disabled")))
        reject { ManagedProfiles.profile(disabled) }
        reject { ManagedProfiles.profile(saved.copy(accessDenied = true)) }
        val expired = JSONObject(saved.profileSet.toString())
        expired.getJSONArray("connections").getJSONObject(1).getJSONObject("profile").put("expires_at_ms", 1)
        reject { ManagedProfiles.profile(saved.copy(profileSet = expired)) }
        val emptyCache = merge(null, ProfileSetResponse(catalog("unavailable")))
        reject { ManagedProfiles.profile(emptyCache, "reserve") }
        val legacy = merge(saved, ProfileSetResponse(ManagedProfiles.legacy(profile()), legacy = true))
        check(ManagedProfiles.entries(legacy).size == 2 && legacy.selectedConnectionId == "reserve")
        check(ManagedProfiles.profile(legacy).getJSONObject("endpoint").getInt("port") == 2443)
        check(!legacy.profileSet!!.getBoolean("connection_diagnostics"))
        for (status in listOf(404, 405)) {
            val calls = mutableListOf<String>()
            val response = ManagedProfiles.fetch { path -> calls += path
                if (path == "/profiles") throw ClientApiException(status, "missing") else profile() }
            check(response.legacy && calls == listOf("/profiles", "/profile"))
        }
        for (status in listOf(401, 403, 500, 503)) {
            var calls = 0
            reject { ManagedProfiles.fetch { calls++; throw ClientApiException(status, "failure") } }
            check(calls == 1)
        }
        val duplicate = catalog().apply { getJSONArray("connections").getJSONObject(1).put("connection_id", "primary") }
        reject { merge(saved, ProfileSetResponse(duplicate)) }
        val foreign = catalog().put("profile_set_id", "different").apply {
            getJSONArray("connections").getJSONObject(0).getJSONObject("profile").put("profile_id", "different")
            getJSONArray("connections").getJSONObject(1).put("status", "unavailable").put("profile", JSONObject.NULL)
        }
        reject { ManagedProfiles.profile(merge(saved, ProfileSetResponse(foreign)), "reserve") }
    }

    private fun concurrentRefresh() {
        SecureClientStore.update(context) { it.copy(pendingRequestId = null, authRequired = false) }
        ClientSessionCoordinator.forgetAccess()
        val sent = CountDownLatch(1); val reply = CountDownLatch(1)
        val client = object : DiagnosticClient {
            override fun refresh(refreshToken: String, requestId: String): JSONObject {
                sent.countDown(); check(reply.await(5, TimeUnit.SECONDS))
                return JSONObject().put("refresh_token", "synthetic-next").put("access_token", "synthetic-access")
                    .put("refresh_request_id", requestId).put("expires_in", 900)
            }
            override fun diagnosticIncident(accessToken: String, report: JSONObject) = JSONObject()
            override fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject) = JSONObject()
        }
        var failure: Throwable? = null
        val worker = Thread { failure = runCatching { ClientSessionCoordinator.access(context, client) }.exceptionOrNull() }
        worker.start(); check(sent.await(5, TimeUnit.SECONDS))
        try { SecureClientStore.update(context) { ManagedProfiles.select(it, "primary") } }
        finally { reply.countDown() }
        worker.join(5000); check(!worker.isAlive); failure?.let { throw it }
        val restored = checkNotNull(SecureClientStore.load(context))
        check(restored.selectedConnectionId == "primary" && restored.refreshToken == "synthetic-next" && restored.pendingRequestId == null)
    }

    private fun diagnostics(primary: ConnectionSnapshot, reserve: ConnectionSnapshot) {
        val first = DiagnosticRepository.create(context, System.currentTimeMillis(), "TIMEOUT", null, runtime = primary)
        val id = first.getJSONObject("report").getString("incident_id")
        try {
            SecureClientStore.update(context) { ManagedProfiles.select(it, "reserve") }
            check(first.getJSONObject("report").getString("connection_id") == "primary")
            check(first.getString("owner") == ManagedProfiles.owner(checkNotNull(SecureClientStore.load(context))))
            FamilyVpnService.activeConnection = reserve
            DiagnosticRepository.interruptPreviousRuntime(context, reserve)
            val stored = DiagnosticRepository.all(context).first { it.getJSONObject("report").getString("incident_id") == id }
            check(stored.getJSONObject("recovery").getBoolean("observation_interrupted"))
            check(stored.getJSONObject("report").getString("connection_id") == "primary")
        } finally {
            for (suffix in listOf("json", "txt")) AtomicFile(File(context.filesDir, "diagnostic-incidents/$id.$suffix")).delete()
        }
    }

    private fun uiSelection() {
        for (language in listOf("ru", "en")) for (theme in listOf("light", "dark")) {
            AppPreferences.setLanguage(context, language); AppPreferences.setTheme(context, theme)
            val activity = test.startActivitySync(Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            try {
                test.waitForIdleSync()
                test.runOnMainSync {
                    val all = views(activity.window.decorView)
                    check(all.filterIsInstance<Button>().single { it.text.toString() == AppPreferences.localized(context).getString(R.string.reconnect) }.isEnabled.not())
                    all.filterIsInstance<Button>().single { it.text.toString().startsWith(AppPreferences.localized(context).getString(R.string.selected_connection, "")) }.performClick()
                }
                test.waitForIdleSync()
                val field = MainActivity::class.java.getDeclaredField("connectionDialog").apply { isAccessible = true }
                val dialog = field.get(activity) as AlertDialog
                test.runOnMainSync {
                    check(dialog.isShowing && dialog.listView.adapter.count == 2)
                    check(dialog.listView.performItemClick(dialog.listView.getChildAt(0), 0, 0))
                }
                test.waitForIdleSync()
                check(SecureClientStore.load(context)!!.selectedConnectionId == "primary")
                test.runOnMainSync { activity.recreate() }; test.waitForIdleSync()
                check(SecureClientStore.load(context)!!.selectedConnectionId == "primary")
            } finally { test.runOnMainSync { activity.finish() } }
        }
    }

    private fun imported() {
        val file = File(context.filesDir, "reference-profile.json")
        check(!file.exists())
        try {
            file.writeText(JSONObject().put("inbounds", JSONArray().put(JSONObject().put("type", "tun")
                .put("address", JSONArray().put("172.19.0.1/30")))).put("outbounds", JSONArray().put(
                JSONObject().put("type", "direct").put("tag", "direct"))).put("route", JSONObject().put("final", "direct")).toString())
            val snapshot = RuntimeConfig.snapshot(context)
            check(snapshot.connectionId == null && snapshot.owner.isEmpty() && snapshot.serverId == "imported")
        } finally { file.delete() }
    }

    private fun nativeRuntime() {
        check(android.net.VpnService.prepare(context) == null) { "Grant VPN only on the disposable QA emulator" }
        AppPreferences.setBypass(context, BypassSettings())
        val local = catalog()
        for (index in 0..1) local.getJSONArray("connections").getJSONObject(index)
            .getJSONObject("profile").getJSONObject("endpoint").put("address", "127.0.0.1")
        SecureClientStore.save(context, merge(response = ProfileSetResponse(local)))
        fun await(condition: () -> Boolean) {
            repeat(200) { if (!condition()) Thread.sleep(50) }
            check(condition()) { "Native transition did not finish" }
        }
        fun send(action: String): android.content.ComponentName? {
            val intent = Intent(context, FamilyVpnService::class.java).setAction(action)
            return if (android.os.Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }
        try {
            send(FamilyVpnService.ACTION_CONNECT)
            await { FamilyVpnService.running && FamilyVpnService.activeConnection?.connectionId == "primary" }
            val primary = checkNotNull(FamilyVpnService.activeConnection)
            SecureClientStore.update(context) { ManagedProfiles.select(it, "reserve") }
            check(FamilyVpnService.activeConnection === primary)
            send(FamilyVpnService.ACTION_RECONNECT)
            await { FamilyVpnService.running && FamilyVpnService.activeConnection?.connectionId == "reserve" }
            val reserve = checkNotNull(FamilyVpnService.activeConnection)
            check(reserve.runtimeId != primary.runtimeId)
            test.runOnMainSync { PingMonitor.refresh(context) }
            await { PingMonitor.state == "UNAVAILABLE" }
            check(FamilyVpnService.activeConnection === reserve && FamilyVpnService.running)
            check(SecureClientStore.load(context)!!.selectedConnectionId == "reserve")
            val bad = JSONObject(local.toString())
            bad.getJSONArray("connections").getJSONObject(1).getJSONObject("profile")
                .getJSONObject("reality").put("public_key", "invalid")
            SecureClientStore.update(context) { merge(it, ProfileSetResponse(bad)) }
            send(FamilyVpnService.ACTION_RECONNECT)
            await { PocState.get(context).second == "CONFIG_REJECTED" }
            check(FamilyVpnService.activeConnection === reserve && FamilyVpnService.running)
        } finally {
            context.startService(Intent(context, FamilyVpnService::class.java).setAction(FamilyVpnService.ACTION_DISCONNECT))
            await { !FamilyVpnService.running && FamilyVpnService.activeConnection == null }
        }
    }
}
