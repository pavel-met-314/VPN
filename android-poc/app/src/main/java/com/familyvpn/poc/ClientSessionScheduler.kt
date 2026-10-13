package com.familyvpn.poc

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import java.util.concurrent.Executors

/** Android может отложить job: это поддержка активной сессии, не бессрочная авторизация. */
internal object ClientSessionScheduler {
    private const val JOB_ID = 2404
    private val worker = Executors.newSingleThreadExecutor()
    fun onOpen(context: Context) {
        val app = context.applicationContext
        val scheduler = app.getSystemService(JobScheduler::class.java)
        if (scheduler.getPendingJob(JOB_ID) == null) scheduler.schedule(
            JobInfo.Builder(JOB_ID, ComponentName(app, ClientSessionJobService::class.java))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setPeriodic(24 * 60 * 60 * 1000L)
                .setPersisted(true).build())
        worker.execute { runCatching { maintain(app) } }
    }
    fun maintain(context: Context) = synchronized(ClientSessionCoordinator.lock) {
        val saved = SecureClientStore.load(context) ?: return@synchronized
        if (ClientSessionCoordinator.requiresLogin(context)) return@synchronized
        ClientSessionCoordinator.access(context, ClientApi(saved.portalUrl))
    }
}

class ClientSessionJobService : JobService() {
    private val worker = Executors.newSingleThreadExecutor()
    @Volatile private var active: JobParameters? = null
    override fun onStartJob(params: JobParameters): Boolean {
        active = params
        worker.execute {
            val result = runCatching { ClientSessionScheduler.maintain(applicationContext) }
            DiagnosticUploader.kick(applicationContext)
            if (active === params) { active = null; jobFinished(params, result.isFailure && !ClientSessionCoordinator.requiresLogin(applicationContext)) }
        }
        return true
    }
    override fun onStopJob(params: JobParameters): Boolean { active = null; return true }
    override fun onDestroy() { worker.shutdown(); super.onDestroy() }
}
