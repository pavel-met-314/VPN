package com.familyvpn.poc

import android.content.Context
import android.os.Build
import android.util.AtomicFile
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

internal object DiagnosticRepository {
    private const val RETENTION = 14 * 86400_000L
    private fun directory(context: Context) = File(context.filesDir, "diagnostic-incidents").apply { mkdirs() }
    fun autoSend(context: Context) = context.getSharedPreferences("app_settings", 0).getBoolean("diagnostic_auto_send", true)
    fun setAutoSend(context: Context, value: Boolean) {
        check(context.getSharedPreferences("app_settings", 0).edit().putBoolean("diagnostic_auto_send", value).commit())
        DiagnosticUploader.kick(context)
    }
    @Synchronized fun all(context: Context): List<JSONObject> = directory(context).listFiles { file -> file.extension == "json" }
        .orEmpty().mapNotNull { runCatching {
            JSONObject(AtomicFile(it).readFully().toString(Charsets.UTF_8)).also { item ->
                require(item.getJSONObject("report").getString("incident_id").matches(Regex("[a-f0-9]{32}")))
                item.getJSONObject("report").getLong("created_at_ms")
            }
        }.getOrNull() }
        .sortedByDescending { it.getJSONObject("report").getLong("created_at_ms") }

    @Synchronized fun save(context: Context, item: JSONObject) {
        val id = item.getJSONObject("report").getString("incident_id")
        require(id.matches(Regex("[a-f0-9]{32}")))
        val file = AtomicFile(File(directory(context), "$id.json"))
        val stream = file.startWrite()
        try { stream.write(item.toString().toByteArray()); file.finishWrite(stream) }
        catch (error: Exception) { file.failWrite(stream); throw error }
        val textFile = AtomicFile(File(directory(context), "$id.txt"))
        val textStream = textFile.startWrite()
        try { textStream.write(render(item).toByteArray(Charsets.UTF_8)); textFile.finishWrite(textStream) }
        catch (error: Exception) { textFile.failWrite(textStream); throw error }
    }
    @Synchronized fun update(context: Context, id: String, action: (JSONObject) -> Unit) {
        val item = all(context).firstOrNull { it.getJSONObject("report").getString("incident_id") == id } ?: return
        action(item); save(context, item)
    }
    @Synchronized fun prune(context: Context) {
        all(context).forEachIndexed { index, item ->
            if (index >= 50 || System.currentTimeMillis() - item.getJSONObject("report").getLong("created_at_ms") >= RETENTION) {
                if (!item.optBoolean("accepted")) PocDiagnostics.record(context, "REPORT_EXPIRED")
                AtomicFile(File(directory(context), item.getJSONObject("report").getString("incident_id") + ".json")).delete()
                AtomicFile(File(directory(context), item.getJSONObject("report").getString("incident_id") + ".txt")).delete()
            }
        }
        val retained = all(context).map { it.getJSONObject("report").getString("incident_id") }.toSet()
        directory(context).listFiles().orEmpty().filter {
            it.name.matches(Regex("[a-f0-9]{32}\\.txt")) && it.name.removeSuffix(".txt") !in retained
        }.forEach { AtomicFile(it).delete() }
    }
    fun owner(client: SavedClient?) = client?.let(ManagedProfiles::owner).orEmpty()
    @Synchronized fun active(context: Context): JSONObject? = all(context).firstOrNull {
        !it.optBoolean("closed") && it.getJSONObject("report").optString("launch") != "MANUAL" &&
            it.optString("owner") == owner(SecureClientStore.load(context)) &&
            (FamilyVpnService.activeConnection == null || it.optString("runtime_id") == FamilyVpnService.activeConnection?.runtimeId)
    }

    @Synchronized fun interruptPreviousRuntime(context: Context, runtime: ConnectionSnapshot) {
        if (runtime != FamilyVpnService.activeConnection) return
        all(context).filter { !it.optBoolean("closed") && it.getJSONObject("report").optString("launch") != "MANUAL" &&
            it.optString("owner") == runtime.owner && it.optString("runtime_id") != runtime.runtimeId
        }.forEach { recover(context, it.getJSONObject("report").getString("incident_id"), null, true) }
    }

    @Synchronized fun create(context: Context, started: Long, reason: String, lastPing: Long?, manual: Boolean = false,
                             runtime: ConnectionSnapshot? = FamilyVpnService.activeConnection): JSONObject {
        val client = SecureClientStore.load(context)
        val report = JSONObject().put("schema_version", 2).put("incident_id", UUID.randomUUID().toString().replace("-", ""))
            .put("created_at_ms", System.currentTimeMillis()).put("started_at_ms", started)
            .put("app_version", BuildConfig.VERSION_NAME).put("core_version", "1.14.2")
            .put("android_version", Build.VERSION.RELEASE.takeIf { it.matches(Regex("[0-9][0-9.]{0,19}")) } ?: Build.VERSION.SDK_INT.toString())
            .put("server_id", if (runtime?.connectionId == "reserve" && !runtime.connectionDiagnostics) "unknown"
                else runtime?.serverId ?: if (client == null) "imported" else "unknown")
            .put("network", PocDiagnostics.networkType(context)).put("vpn_state", if (FamilyVpnService.running) "RUNNING" else "STOPPED")
            .put("last_ping_ms", lastPing ?: JSONObject.NULL).put("reason", if (manual) "UNKNOWN" else reason)
            .put("events", JSONArray(PocDiagnostics.entries(context).takeLast(80)))
        report.put("launch", if (manual) "MANUAL" else "AUTOMATIC").put("failed_rounds", if (manual) 0 else 3)
            .put("diagnostic_state", "RUNNING").put("probes", JSONArray()).put("core_errors", JSONArray())
            .put("assessment", "UNDETERMINED").put("diagnostic_finished_at_ms", report.getLong("created_at_ms"))
        if (runtime?.connectionDiagnostics == true && runtime.connectionId != null) report.put("connection_id", runtime.connectionId)
        val item = JSONObject().put("diagnostic_session", ConnectionDiagnostics.session).put("report", report)
            .put("owner", runtime?.owner ?: owner(client)).put("runtime_id", runtime?.runtimeId)
            .put("report_language", AppPreferences.language(context)).put("display_name", runtime?.displayName?.let { safeName(it) }
                ?: client?.profile?.optString("display_name")?.let { safeName(it) } ?: "Imported profile")
            .put("closed", manual).put("accepted", false).put("recovery_accepted", false)
            .put("attempts", 0).put("next_at", 0).put("auth_required", false)
        val file = AtomicFile(File(directory(context), report.getString("incident_id") + ".txt"))
        val stream = file.startWrite()
        try { stream.write(render(item).toByteArray(Charsets.UTF_8)); file.finishWrite(stream) }
        catch (error: Exception) { file.failWrite(stream); throw error }
        save(context, item); prune(context)
        return item
    }
    @Synchronized fun recover(context: Context, id: String, duration: Long?, interrupted: Boolean) {
        val item = all(context).firstOrNull { it.getJSONObject("report").getString("incident_id") == id } ?: return
        item.put("closed", true).put("recovery", JSONObject().put("recovered_at_ms", System.currentTimeMillis())
            .put("duration_ms", duration?.coerceAtMost(RETENTION) ?: JSONObject.NULL).put("observation_interrupted", interrupted))
        item.put("next_at", 0); save(context, item)
    }
    private fun safeName(value: String) = value.replace(Regex("[\\p{Cntrl}\\s]+"), " ").take(80)
    fun render(item: JSONObject): String {
        val data = item.getJSONObject("report")
        val lines = mutableListOf("Family VPN diagnostic report", "", "Date: ${DiagnosticTime.format(data.getLong("created_at_ms"))}",
            "Incident: ${data.getString("incident_id")}", "App: ${data.getString("app_version")}",
            "Core: ${data.getString("core_version")}", "Android: ${data.getString("android_version")}",
            "Profile: ${safeName(item.optString("display_name"))}", "Server: ${data.getString("server_id")}",
            "Network: ${data.getString("network")}", "VPN service: ${data.getString("vpn_state")}",
            "HTTPS result: ${data.getString("reason")}", "Last successful ping: ${if (data.isNull("last_ping_ms")) "unknown" else data.getLong("last_ping_ms")} ms",
            "Failed rounds: ${data.optInt("failed_rounds", 3)}", "Probe routing follows the profile, including bypass rules.", "", "----- LOG -----")
        if (data.optInt("schema_version") == 2) {
            if (data.has("connection_id")) lines += "Connection: ${data.getString("connection_id") }"
            lines += "Diagnostic state: ${data.optString("diagnostic_state")}"
            lines += "Profile probes follow routing and bypass rules; proxy traversal is not proven."
            lines += "Assessment: ${data.optString("assessment")}"
            lines += DiagnosticAssessment.explanation(data.optString("assessment"), item.optString("report_language", "ru") == "ru")
            lines += "Confirmed: individual probe results below; VPS evidence is independent."
            lines += "Hypothesis: assessment localizes a path, not the underlying cause."
            lines += "Next check: compare failed phases with contemporaneous VPS snapshots."
            val probes = data.optJSONArray("probes") ?: JSONArray()
            for (i in 0 until probes.length()) {
                val p = probes.getJSONObject(i)
                lines += "${DiagnosticTime.format(p.getLong("time_ms"))} ${p.getString("route")} ${p.getString("target")} ${p.getString("phase")} ${p.getString("code")} ${p.getLong("duration_ms")} ms cache_possible=${p.optBoolean("cache_possible")} dns_rcode=${p.opt("dns_rcode") ?: "unknown"}"
            }
            lines += "Empty core categories may mean unavailable logs, not absence of errors."
            lines += "Core error categories: ${data.optJSONArray("core_errors") ?: JSONArray()}"
        }
        item.optJSONObject("server_context")?.let { evidence ->
            lines += "----- VPS EVIDENCE -----"
            lines += evidence.optString("status")
            lines += "Clock correlation uses unverified client timestamps. Local port success does not prove client reachability."
            val snapshots = evidence.optJSONArray("snapshots") ?: JSONArray()
            for (i in 0 until snapshots.length()) {
                val snapshot = snapshots.getJSONObject(i)
                lines += "${DiagnosticTime.format(snapshot.getLong("time_ms"))} ${snapshot.getJSONArray("checks")}" 
            }
        }
        val events = data.getJSONArray("events")
        for (index in 0 until events.length()) {
            val event = events.getJSONObject(index)
            val duration = if (event.has("duration_ms")) " ${event.getLong("duration_ms")} ms" else ""
            lines += "${DiagnosticTime.format(event.getLong("time_ms"))} ${event.getString("stage")} ${event.getString("code")}$duration"
        }
        return lines.joinToString("\n", postfix = "\n")
    }
    fun filename(item: JSONObject): String = "familyvpn_timeout_" + DiagnosticTime.format(item.getJSONObject("report").getLong("created_at_ms"), "yyyy-MM-dd_HH-mm-ss") + "_" + item.getJSONObject("report").getString("incident_id").take(8) + ".txt"
}
