package com.familyvpn.poc

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.util.AtomicFile
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors

internal object PocDiagnostics {
    private val worker = Executors.newSingleThreadExecutor()
    private val pending = ArrayDeque<JSONObject>()
    private var flushQueued = false
    val stages = "DIAGNOSTIC_STARTED START_ENTER CONFIG_VALID CORE_STARTING TUN_ESTABLISHED CORE_START CORE_RUNNING CONNECTING DISCONNECTED FAILED STOPPING VALIDATING CORE_EVENT NETWORK_CHANGED HTTPS_CHECK HTTPS_TIMEOUT HTTPS_DNS_ERROR HTTPS_TLS_ERROR HTTPS_HTTP_ERROR HTTPS_IO_ERROR NO_NETWORK PRIMARY_FAILED INCIDENT_CREATED RECOVERED OBSERVATION_INTERRUPTED BYPASS_APPLIED BYPASS_REJECTED REPORT_QUEUED REPORT_ACCEPTED REPORT_RETRY REPORT_AUTH_REQUIRED REPORT_EXPIRED".split(' ').toSet()
    val codes = "OK TIMEOUT DNS_ERROR TLS_ERROR HTTP_ERROR IO_ERROR NO_NETWORK CORE_ERROR CONFIG_REJECTED BYPASS_CONFLICT CANCELLED PRIMARY SECONDARY AUTH_REQUIRED UNKNOWN".split(' ').toSet()

    fun record(context: Context, stage: String, code: String = "OK", durationMs: Long? = null) {
        val app = context.applicationContext
        val entry = JSONObject().put("time_ms", System.currentTimeMillis())
            .put("stage", if (stage in stages) stage else "CORE_EVENT")
            .put("code", if (code in codes) code else "CORE_ERROR")
        durationMs?.let { entry.put("duration_ms", it.coerceIn(0, 86_400_000)) }
        synchronized(pending) {
            if (pending.size >= 500) pending.removeFirst()
            pending.addLast(entry)
            if (!flushQueued) {
                flushQueued = true
                worker.execute { writeQueued(app) }
            }
        }
    }

    private fun writeQueued(app: Context) {
        val batch = synchronized(pending) {
            pending.toList().also { pending.clear(); flushQueued = false }
        }
        if (batch.isEmpty()) return
        runCatching {
                val file = AtomicFile(File(app.filesDir, "poc-events.jsonl"))
                val lines = (read(app) + batch).takeLast(500).map { it.toString() }.toMutableList()
                while (lines.joinToString("\n").toByteArray().size > 256 * 1024) lines.removeAt(0)
                val stream = file.startWrite()
                try { stream.write(lines.joinToString("\n", postfix = "\n").toByteArray()); file.finishWrite(stream) }
                catch (error: Exception) { file.failWrite(stream); throw error }
        }
    }

    /** Off-main-thread only; a barrier for queued records before an incident snapshot. */
    fun entries(context: Context): List<JSONObject> = worker.submit<List<JSONObject>> { writeQueued(context); read(context) }.get()

    private fun read(context: Context): List<JSONObject> {
        val file = AtomicFile(File(context.filesDir, "poc-events.jsonl"))
        if (!file.baseFile.exists()) return emptyList()
        return runCatching { file.readFully().toString(Charsets.UTF_8).lineSequence().mapNotNull { line ->
            runCatching {
                val old = JSONObject(line)
                val stage = old.getString("stage"); val code = old.optString("code", "OK")
                JSONObject().put("time_ms", old.getLong("time_ms"))
                    .put("stage", if (stage in stages) stage else "CORE_EVENT")
                    .put("code", if (code in codes) code else "CORE_ERROR")
                    .apply { if (old.has("duration_ms")) put("duration_ms", old.getLong("duration_ms").coerceIn(0, 86_400_000)) }
            }.getOrNull()
        }.toList().takeLast(500) }.getOrDefault(emptyList())
    }

    @Suppress("DEPRECATION")
    fun networkType(context: Context): String {
        val manager = context.getSystemService(ConnectivityManager::class.java)
        return runCatching {
            val capabilities = manager.allNetworks.mapNotNull { manager.getNetworkCapabilities(it) }
                .firstOrNull { !it.hasTransport(NetworkCapabilities.TRANSPORT_VPN) } ?: return "NONE"
            when {
                capabilities.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "WIFI"
                capabilities.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "CELLULAR"
                capabilities.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ETHERNET"
                else -> "OTHER"
            }
        }.getOrDefault("UNKNOWN")
    }
}
