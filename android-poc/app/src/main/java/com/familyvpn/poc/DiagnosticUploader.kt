package com.familyvpn.poc

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

internal object DiagnosticUploader {
    private const val JOB_ID = 2403
    private val worker = Executors.newSingleThreadExecutor()
    private val queued = AtomicBoolean()
    fun kick(context: Context) {
        DiagnosticRepository.all(context).filter {
            it.optString("diagnostic_session") != ConnectionDiagnostics.session && it.getJSONObject("report").optString("diagnostic_state") == "RUNNING"
        }.forEach { snapshot -> DiagnosticRepository.update(context, snapshot.getJSONObject("report").getString("incident_id")) {
            it.getJSONObject("report").put("diagnostic_state", "INTERRUPTED")
        } }
        val app = context.applicationContext
        if (queued.compareAndSet(false, true)) worker.execute {
            try { runCatching { drain(app) } } finally { queued.set(false) }
        }
    }
    @Synchronized fun drain(context: Context, apiFactory: (String) -> DiagnosticClient = { ClientApi(it) }) {
        DiagnosticRepository.prune(context)
        if (!DiagnosticRepository.autoSend(context)) { context.getSystemService(JobScheduler::class.java).cancel(JOB_ID); return }
        if (PocDiagnostics.networkType(context) == "NONE") { schedule(context); return }
        for (snapshot in DiagnosticRepository.all(context).asReversed()) {
            if (snapshot.getJSONObject("report").optString("diagnostic_state") == "RUNNING") continue
            if (snapshot.optLong("next_at") > System.currentTimeMillis()) continue
            if (snapshot.optBoolean("accepted") && (!snapshot.has("recovery") || snapshot.optBoolean("recovery_accepted"))) continue
            val id = snapshot.getJSONObject("report").getString("incident_id")
            synchronized(ClientSessionCoordinator.lock) {
                if (!DiagnosticRepository.autoSend(context)) return@synchronized
                val saved = SecureClientStore.load(context) ?: return@synchronized
                if (snapshot.optString("owner").isEmpty() || snapshot.optString("owner") != DiagnosticRepository.owner(saved)) return@synchronized
                if (snapshot.optBoolean("auth_required") || ClientSessionCoordinator.requiresLogin(context)) return@synchronized
                try {
                    val api = apiFactory(saved.portalUrl)
                    val response = ClientSessionCoordinator.authorized(context, api) { access ->
                        if (!snapshot.optBoolean("accepted")) api.diagnosticIncident(access, snapshot.getJSONObject("report"))
                        else api.diagnosticRecovery(access, id, snapshot.getJSONObject("recovery"))
                    }
                    check(response.optString("status") == "accepted" && response.optString("incident_id") == id)
                    DiagnosticRepository.update(context, id) {
                        it.put(if (!snapshot.optBoolean("accepted")) "accepted" else "recovery_accepted", true)
                            .put("attempts", 0).put("next_at", 0).put("auth_required", false)
                    }
                    if (!snapshot.optBoolean("accepted")) runCatching {
                        val evidence = ClientSessionCoordinator.authorized(context, api) { api.diagnosticRead(it, id) }.optJSONObject("server_context")
                        if (evidence != null) DiagnosticRepository.update(context, id) { it.put("server_context", evidence) }
                    }
                    PocDiagnostics.record(context, "REPORT_ACCEPTED")
                } catch (error: Exception) {
                    val auth = error is ClientApiException && error.code == "AUTH_REQUIRED"
                    if (auth) ClientSessionCoordinator.requireLogin(context, true)
                    val attempts = snapshot.optInt("attempts")
                    val delay = maxOf(longArrayOf(60_000, 300_000, 900_000, 3_600_000)[attempts.coerceIn(0, 3)],
                        (error as? ClientApiException)?.retryAfterMs ?: 0)
                    DiagnosticRepository.update(context, id) { it.put("auth_required", auth).put("attempts", attempts + 1).put("next_at", System.currentTimeMillis() + delay) }
                    PocDiagnostics.record(context, if (auth) "REPORT_AUTH_REQUIRED" else "REPORT_RETRY", if (auth) "AUTH_REQUIRED" else "IO_ERROR")
                }
            }
        }
        schedule(context)
    }
    fun accountReady(context: Context) {
        ClientSessionCoordinator.requireLogin(context, false)
        val owner = DiagnosticRepository.owner(SecureClientStore.load(context))
        DiagnosticRepository.all(context).filter { it.optString("owner") == owner && owner.isNotEmpty() }.forEach { item ->
            DiagnosticRepository.update(context, item.getJSONObject("report").getString("incident_id")) { it.put("auth_required", false).put("next_at", 0) }
        }
        kick(context)
    }
    private fun schedule(context: Context) {
        val scheduler = context.getSystemService(JobScheduler::class.java)
        if (ClientSessionCoordinator.requiresLogin(context)) { scheduler.cancel(JOB_ID); return }
        val owner = DiagnosticRepository.owner(SecureClientStore.load(context))
        val pending = DiagnosticRepository.all(context).filter {
            !it.optBoolean("auth_required") && owner.isNotEmpty() && it.optString("owner") == owner &&
                (!it.optBoolean("accepted") || (it.has("recovery") && !it.optBoolean("recovery_accepted")))
        }
        if (pending.isEmpty()) { scheduler.cancel(JOB_ID); return }
        val next = pending.minOf { it.optLong("next_at") }.coerceAtLeast(System.currentTimeMillis() + 1_000)
        scheduler.schedule(JobInfo.Builder(JOB_ID, ComponentName(context, DiagnosticJobService::class.java))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setMinimumLatency((next - System.currentTimeMillis()).coerceAtLeast(0))
            .setPersisted(true).build())
    }
}

class DiagnosticJobService : JobService() {
    private val worker = Executors.newSingleThreadExecutor()
    @Volatile private var active: JobParameters? = null
    override fun onStartJob(params: JobParameters): Boolean {
        active = params
        worker.execute {
            val result = runCatching { DiagnosticUploader.drain(applicationContext) }
            if (active === params) { active = null; jobFinished(params, result.isFailure) }
        }
        return true
    }
    override fun onStopJob(params: JobParameters): Boolean { active = null; return true }
    override fun onDestroy() { worker.shutdown(); super.onDestroy() }
}
