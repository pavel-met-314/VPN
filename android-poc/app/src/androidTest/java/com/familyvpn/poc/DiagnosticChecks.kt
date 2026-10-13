package com.familyvpn.poc

import android.app.Activity
import android.app.Instrumentation
import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.TextView
import org.json.JSONObject
import java.io.File
import java.util.TimeZone

/** Uses only disposable debug data and does not contact a portal or Telegram. */
internal class DiagnosticChecks(private val instrumentation: Instrumentation) {
    fun run() {
        val context = instrumentation.targetContext
        check(BuildConfig.DEBUG && context.packageName.endsWith(".debug"))
        check(SecureClientStore.load(context) == null)
        check(DiagnosticRepository.all(context).isEmpty()) { "Preserve existing reports; use a clean emulator" }
        val oldTheme = AppPreferences.theme(context)
        val oldLanguage = AppPreferences.language(context)
        val oldAuto = DiagnosticRepository.autoSend(context)
        val oldDirect = ConnectionDiagnostics.directEnabled(context)
        val log = File(context.filesDir, "poc-events.jsonl")
        val oldLog = if (log.exists()) log.readBytes() else null
        val oldZone = TimeZone.getDefault()
        try {
            DiagnosticRepository.setAutoSend(context, false)
            ConnectionDiagnostics.setDirect(context, false)
            repeat(520) { PocDiagnostics.record(context, "HTTPS_CHECK", "OK", it.toLong()) }
            val ring = PocDiagnostics.entries(context)
            check(ring.size == 500 && ring.last().getLong("duration_ms") == 519L)
            check(log.length() <= 256 * 1024)
            log.appendText("{truncated")
            check(PocDiagnostics.entries(context).size == 500)
            PocDiagnostics.record(context, "https://secret.invalid/?token=test-only", "test-only-secret")
            check(PocDiagnostics.entries(context).last().getString("stage") == "CORE_EVENT")
            check(!log.readText().contains("test-only-secret"))
            TimeZone.setDefault(TimeZone.getTimeZone("Pacific/Honolulu"))
            PocDiagnostics.record(context, "INCIDENT_CREATED", "TIMEOUT")
            val item = DiagnosticRepository.create(context, System.currentTimeMillis() - 60_000, "TIMEOUT", 95)
            val id = item.getJSONObject("report").getString("incident_id")
                item.getJSONObject("report").put("diagnostic_state", "COMPLETE")
                DiagnosticRepository.update(context, id) { it.getJSONObject("report").put("diagnostic_state", "COMPLETE") }
            check(item.getJSONObject("report").getJSONArray("events").length() == 80)
            check(item.getJSONObject("report").getJSONArray("events").getJSONObject(79).getString("stage") == "INCIDENT_CREATED")
            check(item.getString("owner").isEmpty())
            val text = DiagnosticRepository.render(item)
            check(text.contains("GMT+03:00") && !text.contains("https://"))
            val savedText = File(context.filesDir, "diagnostic-incidents/$id.txt")
            check(savedText.readText() == text)
            DiagnosticUploader.drain(context)
            check(!DiagnosticRepository.all(context).first().optBoolean("accepted"))
            DiagnosticRepository.recover(context, id, null, true)
            val restored = DiagnosticRepository.all(context).first()
            check(restored.getBoolean("closed") && restored.getJSONObject("recovery").isNull("duration_ms"))
            check(savedText.readText() == text) // Immutable snapshot survives recovery.
            DiagnosticRepository.update(context, id) { it.put("accepted", true) }
            check(DiagnosticRepository.all(context).first().has("recovery"))
            File(context.filesDir, "diagnostic-incidents/corrupt.json").writeText("{}")
            check(DiagnosticRepository.all(context).size == 1)
            for (language in listOf("ru", "en")) for (theme in listOf("dark", "light")) {
                AppPreferences.setLanguage(context, language); AppPreferences.setTheme(context, theme)
                val settingsActivity = instrumentation.startActivitySync(Intent(context, SettingsActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                instrumentation.runOnMainSync {
                    val texts = views(settingsActivity.window.decorView).filterIsInstance<TextView>().map { it.text.toString() }
                    val ui = UiKit(settingsActivity)
                    check(texts.indexOf(ui.s(R.string.app_traversal)) < texts.indexOf(ui.s(R.string.logs)))
                    settingsActivity.finish()
                }
                instrumentation.waitForIdleSync()
                val activity = instrumentation.startActivitySync(Intent(context, LogsActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                try {
                    var found = false
                    repeat(50) {
                        instrumentation.waitForIdleSync()
                        instrumentation.runOnMainSync {
                            found = views(activity.window.decorView).filterIsInstance<TextView>().any { it.text.contains("GMT+03:00") && it.text.contains("TIMEOUT") }
                        }
                        if (!found) Thread.sleep(100)
                    }
                    check(found) { "Logs failed in $language/$theme" }
                    instrumentation.runOnMainSync {
                        views(activity.window.decorView).filterIsInstance<Button>().first { it.text.contains("TIMEOUT") }.performClick()
                    }
                    instrumentation.waitForIdleSync()
                    instrumentation.runOnMainSync { activity.onBackPressed() }
                } finally { instrumentation.runOnMainSync { activity.finish() }; instrumentation.waitForIdleSync() }
            }
            DiagnosticRepository.update(context, id) { it.getJSONObject("report").put("created_at_ms", System.currentTimeMillis() - 15 * 86400_000L) }
            DiagnosticRepository.prune(context)
            check(DiagnosticRepository.all(context).isEmpty() && !savedText.exists())
            checkMonitor()
            while (ConnectionDiagnostics.running) Thread.sleep(50)
            checkUpload()
            checkAutomaticDiagnostics()
        } finally {
            TimeZone.setDefault(oldZone)
            AppPreferences.setLanguage(context, oldLanguage); AppPreferences.setTheme(context, oldTheme)
            ConnectionDiagnostics.setDirect(context, oldDirect)
            DiagnosticRepository.setAutoSend(context, oldAuto)
            if (oldLog == null) log.delete() else log.writeBytes(oldLog)
            File(context.filesDir, "diagnostic-incidents").listFiles()?.forEach { it.delete() }
        }
    }
    private fun checkMonitor() {
        val context = instrumentation.targetContext
        val finish = PingMonitor.javaClass.getDeclaredMethod("finish", android.content.Context::class.java,
            Boolean::class.javaPrimitiveType, java.lang.Long::class.java, String::class.java).apply { isAccessible = true }
        val tracker = PingMonitor.javaClass.getDeclaredField("tracker").apply { isAccessible = true }
        instrumentation.runOnMainSync {
            tracker.set(PingMonitor, IncidentTracker())
            FamilyVpnService.running = true
            repeat(3) { finish.invoke(PingMonitor, context, false, null, "TIMEOUT") }
        }
        Thread.sleep(200)
        check(DiagnosticRepository.all(context).isEmpty()) { "Manual probes must not create incidents" }
        instrumentation.runOnMainSync { repeat(3) { finish.invoke(PingMonitor, context, true, null, "TIMEOUT") } }
        repeat(50) { if (DiagnosticRepository.all(context).isEmpty()) Thread.sleep(100) }
        check(DiagnosticRepository.all(context).size == 1)
        instrumentation.runOnMainSync {
            repeat(5) { finish.invoke(PingMonitor, context, true, null, "TIMEOUT") }
            repeat(2) { finish.invoke(PingMonitor, context, true, 90L, "OK") }
        }
        repeat(50) { if (!DiagnosticRepository.all(context).first().optBoolean("closed")) Thread.sleep(100) }
        check(DiagnosticRepository.all(context).size == 1 && DiagnosticRepository.all(context).first().getBoolean("closed"))
        instrumentation.runOnMainSync { FamilyVpnService.running = false; PingMonitor.stop(context) }
        instrumentation.waitForIdleSync()
    }

    private fun checkUpload() = synchronized(DiagnosticUploader) {
        synchronized(ClientSessionCoordinator.lock) {
            val context = instrumentation.targetContext
            val settings = context.getSharedPreferences("app_settings", 0)
            val alice = SavedClient("https://portal.example", "synthetic-refresh", JSONObject().put("profile_id", "test-alice").put("display_name", "Alice"))
            val bob = alice.copy(profile = JSONObject().put("profile_id", "test-bob"))
            var calls = 0
            var fail = true
            var failRefresh = false
            val client = object : DiagnosticClient {
                override fun refresh(refreshToken: String, requestId: String): JSONObject {
                    calls++
                    if (failRefresh) throw java.io.IOException("Synthetic ambiguous refresh")
                    return JSONObject().put("refresh_token", "synthetic-rotated").put("access_token", "synthetic-access")
                        .put("refresh_request_id", requestId).put("expires_in", 900)
                }
                override fun diagnosticIncident(accessToken: String, report: JSONObject): JSONObject {
                    check(SecureClientStore.load(context)!!.refreshToken == "synthetic-rotated")
                    check(!report.has("owner") && !report.has("profile_id"))
                    if (fail) throw ClientApiException(503, "UNAVAILABLE", 900_000)
                    return JSONObject().put("status", "accepted").put("incident_id", report.getString("incident_id"))
                }
                override fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject): JSONObject {
                    check(report.getBoolean("observation_interrupted"))
                    return JSONObject().put("status", "accepted").put("incident_id", incidentId)
                }
            }
            try {
                SecureClientStore.save(context, alice)
                PocDiagnostics.record(context, "INCIDENT_CREATED", "TIMEOUT")
                val item = DiagnosticRepository.create(context, System.currentTimeMillis() - 60_000, "TIMEOUT", 90)
                val id = item.getJSONObject("report").getString("incident_id")
                item.getJSONObject("report").put("diagnostic_state", "COMPLETE")
                DiagnosticRepository.update(context, id) { it.getJSONObject("report").put("diagnostic_state", "COMPLETE") }
                settings.edit().putBoolean("diagnostic_auto_send", true).commit()
                SecureClientStore.save(context, bob)
                DiagnosticUploader.drain(context) { client }
                check(calls == 0) { "Another account must not upload this report" }
                SecureClientStore.save(context, alice)
                DiagnosticUploader.drain(context) { client }
                val queued = DiagnosticRepository.all(context).first { it.getJSONObject("report").getString("incident_id") == id }
                check(!queued.getBoolean("accepted") && !queued.getBoolean("auth_required"))
                check(queued.getLong("next_at") >= System.currentTimeMillis() + 890_000)
                DiagnosticRepository.recover(context, id, null, true)
                fail = false
                DiagnosticUploader.drain(context) { client }
                DiagnosticUploader.drain(context) { client }
                val accepted = DiagnosticRepository.all(context).first { it.getJSONObject("report").getString("incident_id") == id }
                check(accepted.getBoolean("accepted") && accepted.getBoolean("recovery_accepted"))
                DiagnosticRepository.update(context, id) { it.put("accepted", false).put("next_at", 0) }
                failRefresh = true
                ClientSessionCoordinator.forgetAccess()
                DiagnosticUploader.drain(context) { client }
                val count = calls
                DiagnosticUploader.drain(context) { client }
                check(calls == count) { "Backoff must postpone retry" }
                check(!DiagnosticRepository.all(context).first { it.getJSONObject("report").getString("incident_id") == id }.getBoolean("auth_required"))
                val pending = SecureClientStore.load(context)!!.pendingRequestId
                check(pending != null && !ClientSessionCoordinator.requiresLogin(context))
                DiagnosticRepository.update(context, id) { it.put("next_at", 0) }
                failRefresh = false
                DiagnosticUploader.drain(context) { client }
                check(SecureClientStore.load(context)!!.pendingRequestId == null)
                check(DiagnosticRepository.all(context).first { it.getJSONObject("report").getString("incident_id") == id }.getBoolean("accepted"))
            } finally {
                SecureClientStore.clear(context)
                ClientSessionCoordinator.forgetAccess()
                ClientSessionCoordinator.requireLogin(context, false)
                settings.edit().putBoolean("diagnostic_auto_send", false).commit()
                DiagnosticUploader.drain(context) { client }
            }
        }
    }
    private fun checkAutomaticDiagnostics() {
        val context = instrumentation.targetContext
        check(ConnectionDiagnostics.launch(context))
        repeat(350) { if (ConnectionDiagnostics.running) Thread.sleep(100) }
        check(!ConnectionDiagnostics.running)
        val report = DiagnosticRepository.all(context).first { it.getJSONObject("report").optString("launch") == "MANUAL" }.getJSONObject("report")
        check(report.getString("diagnostic_state") == "COMPLETE")
        check(report.getInt("failed_rounds") == 0)
        check(report.getJSONArray("probes").length() == 18)
        val probes = report.getJSONArray("probes")
        repeat(probes.length()) { i ->
            val p = probes.getJSONObject(i)
            check(p.getString("code") == if (p.getString("route") == "DIRECT") "DISABLED" else "NO_NETWORK")
        }
        check(report.getString("assessment") == "UNDETERMINED")
    }
    private fun views(view: View): List<View> = listOf(view) + if (view is ViewGroup) (0 until view.childCount).flatMap { views(view.getChildAt(it)) } else emptyList()
}
