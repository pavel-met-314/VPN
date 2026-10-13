package com.familyvpn.poc

import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.net.UnknownHostException
import java.util.concurrent.Executors
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException

internal object PingMonitor {
    const val ACTION_CHANGED = "com.familyvpn.poc.PING_CHANGED"
    @Volatile var state = "OFF"
        private set
    @Volatile var milliseconds: Long? = null
        private set
    private val handler = Handler(Looper.getMainLooper())
    // Bounded workers prevent an uncancellable platform DNS lookup from growing an unbounded queue.
    private val probes = ThreadPoolExecutor(0, 4, 30, TimeUnit.SECONDS, SynchronousQueue<Runnable>(), ThreadPoolExecutor.AbortPolicy())
    private val cancellations = Executors.newSingleThreadExecutor()
    private val reports = Executors.newSingleThreadExecutor()
    private var initialized = false
    private var generation = 0L
    private var lifecycle = 0L
    private var tracker = IncidentTracker()
    private var incidentId: String? = null
    private var lastSuccess: Long? = null
    private var connection: HttpURLConnection? = null
    private var periodic: Runnable? = null
    private var pausedUntil = 0L

    fun initialize(context: Context) {
        if (initialized) return
        initialized = true
        val app = context.applicationContext
        app.getSystemService(ConnectivityManager::class.java).registerNetworkCallback(NetworkRequest.Builder()
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN).build(), object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) { changed() }
            override fun onLost(network: Network) { changed() }
            private fun changed() = handler.post {
                ConnectionDiagnostics.interrupted()
                invalidate(app)
                tracker.reset(SystemClock.elapsedRealtime())
                pausedUntil = SystemClock.elapsedRealtime() + 15_000
                PocDiagnostics.record(app, "NETWORK_CHANGED")
                DiagnosticUploader.kick(app)
            }
        })
    }

    fun start(context: Context) = handler.post {
        val app = context.applicationContext
        val activeLifecycle = ++lifecycle
        invalidate(app)
        pausedUntil = SystemClock.elapsedRealtime() + 15_000
        reports.execute {
            FamilyVpnService.activeConnection?.let { DiagnosticRepository.interruptPreviousRuntime(app, it) }
            val previous = runCatching { DiagnosticRepository.active(app) }.getOrNull()
            handler.post {
                if (!FamilyVpnService.running || lifecycle != activeLifecycle) {
                    return@post
                }
                tracker = IncidentTracker(previous != null).apply { reset(SystemClock.elapsedRealtime()) }
                incidentId = previous?.getJSONObject("report")?.getString("incident_id")
                if (previous != null) PocDiagnostics.record(app, "OBSERVATION_INTERRUPTED")
                periodic?.let { handler.removeCallbacks(it) }
                periodic = object : Runnable {
                    override fun run() {
                        if (!FamilyVpnService.running) return
                        val now = SystemClock.elapsedRealtime()
                        if (app.getSystemService(PowerManager::class.java).isDeviceIdleMode) tracker.reset(now, false)
                        else if (now >= pausedUntil && state != "BUSY") begin(app, true)
                        handler.postDelayed(this, 30_000)
                    }
                }
                handler.postDelayed(periodic!!, 15_000)
            }
        }
        DiagnosticUploader.kick(app)
    }

    fun stop(context: Context) = handler.post {
        lifecycle++
        periodic?.let { handler.removeCallbacks(it) }; periodic = null
        val id = incidentId
        if (tracker.active) {
            PocDiagnostics.record(context, "OBSERVATION_INTERRUPTED")
            if (id != null) reports.execute { runCatching { DiagnosticRepository.recover(context, id, null, true) } }
        }
        tracker = IncidentTracker(); incidentId = null; lastSuccess = null
        invalidate(context)
    }

    fun invalidate(context: Context) {
        if (Looper.myLooper() != Looper.getMainLooper()) { handler.post { invalidate(context) }; return }
        generation++
        val previous = connection; connection = null
        if (previous != null) cancellations.execute { runCatching { previous.disconnect() } }
        milliseconds = null; state = if (FamilyVpnService.running) "UNAVAILABLE" else "OFF"
        publish(context)
    }

    fun refresh(context: Context) {
        if (Looper.myLooper() != Looper.getMainLooper()) { handler.post { refresh(context) }; return }
        if (!FamilyVpnService.running) { invalidate(context); return }
        if (state != "BUSY") begin(context.applicationContext, false)
    }

    @Suppress("DEPRECATION")
    private fun begin(app: Context, automatic: Boolean) {
        if (!FamilyVpnService.running) return
        val ticket = ++generation
        state = "BUSY"; milliseconds = null; publish(app)
        val manager = app.getSystemService(ConnectivityManager::class.java)
        val vpn = manager.allNetworks.firstOrNull { manager.getNetworkCapabilities(it)?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true }
        if (vpn == null || PocDiagnostics.networkType(app) == "NONE") { finish(app, automatic, null, "NO_NETWORK"); return }
        request(app, vpn, ticket, false) { result, code ->
            if (result != null) finish(app, automatic, result, "OK")
            else {
                PocDiagnostics.record(app, "PRIMARY_FAILED", code)
                request(app, vpn, ticket, true) { second, error -> finish(app, automatic, second, error) }
            }
        }
    }

    private fun request(app: Context, vpn: Network, ticket: Long, secondary: Boolean, complete: (Long?, String) -> Unit) {
        var finished = false
        var owned: HttpURLConnection? = null
        val timeout = Runnable {
            if (ticket != generation || finished) return@Runnable
            finished = true
            val old = owned
            if (connection === old) connection = null
            if (old != null) cancellations.execute { runCatching { old.disconnect() } }
            complete(null, "TIMEOUT")
        }
        handler.postDelayed(timeout, 10_000)
        try {
            probes.execute {
                val started = SystemClock.elapsedRealtime()
                val result = runCatching {
                    val url = if (secondary) "https://www.cloudflare.com/cdn-cgi/trace" else "https://www.gstatic.com/generate_204"
                    val next = vpn.openConnection(URL(url)) as HttpURLConnection
                    handler.post {
                        if (ticket == generation && !finished) { owned = next; connection = next }
                        else cancellations.execute { runCatching { next.disconnect() } }
                    }
                    try {
                        next.connectTimeout = 5_000; next.readTimeout = 5_000; next.useCaches = false
                        next.instanceFollowRedirects = false; next.setRequestProperty("Connection", "close")
                        val code = next.responseCode
                        if (code != (if (secondary) 200 else 204)) throw ProbeHttpError()
                        SystemClock.elapsedRealtime() - started
                    } finally { next.disconnect() }
                }
                handler.post {
                    if (finished || ticket != generation) return@post
                    finished = true; handler.removeCallbacks(timeout); connection = null
                    val code = when (result.exceptionOrNull()) {
                        null -> "OK"
                        is SocketTimeoutException -> "TIMEOUT"
                        is UnknownHostException -> "DNS_ERROR"
                        is SSLException -> "TLS_ERROR"
                        is ProbeHttpError -> "HTTP_ERROR"
                        else -> "IO_ERROR"
                    }
                    complete(result.getOrNull(), code)
                }
            }
        } catch (_: java.util.concurrent.RejectedExecutionException) {
            finished = true; handler.removeCallbacks(timeout); complete(null, "TIMEOUT")
        }
    }

    private fun finish(app: Context, automatic: Boolean, result: Long?, code: String) {
        if (app.getSystemService(PowerManager::class.java).isDeviceIdleMode) {
            tracker.reset(SystemClock.elapsedRealtime(), false)
            invalidate(app)
            return
        }
        milliseconds = result; state = if (result == null) "UNAVAILABLE" else "READY"
        if (result != null) lastSuccess = result
        val stage = if (result != null) "HTTPS_CHECK" else when (code) {
            "TIMEOUT" -> "HTTPS_TIMEOUT"; "DNS_ERROR" -> "HTTPS_DNS_ERROR"; "TLS_ERROR" -> "HTTPS_TLS_ERROR"
            "HTTP_ERROR" -> "HTTPS_HTTP_ERROR"; "NO_NETWORK" -> "NO_NETWORK"; else -> "HTTPS_IO_ERROR"
        }
        PocDiagnostics.record(app, stage, code, result)
        if (automatic) {
            when (tracker.round(result != null, SystemClock.elapsedRealtime(), System.currentTimeMillis())) {
                IncidentTracker.Transition.CREATED -> {
                    PocDiagnostics.record(app, "INCIDENT_CREATED", code)
                    val started = tracker.startedWall; val ping = lastSuccess
                    val runtime = FamilyVpnService.activeConnection
                    reports.execute {
                        runCatching {
                            val item = DiagnosticRepository.create(app, started, code, ping, runtime = runtime)
                            if (runtime != FamilyVpnService.activeConnection) {
                                DiagnosticRepository.update(app, item.getJSONObject("report").getString("incident_id")) {
                                    it.getJSONObject("report").put("diagnostic_state", "INTERRUPTED")
                                }
                                DiagnosticRepository.recover(app, item.getJSONObject("report").getString("incident_id"), null, true)
                                DiagnosticUploader.kick(app)
                                return@runCatching
                            }
                            handler.post { if (runtime == FamilyVpnService.activeConnection) incidentId = item.getJSONObject("report").getString("incident_id") }
                            PocDiagnostics.record(app, "REPORT_QUEUED")
                            if (!ConnectionDiagnostics.launch(app, item)) {
                                DiagnosticRepository.update(app, item.getJSONObject("report").getString("incident_id")) { it.getJSONObject("report").put("diagnostic_state", "BUSY") }
                                DiagnosticUploader.kick(app)
                            }
                        }.onFailure { handler.post { tracker = IncidentTracker() } }
                    }
                }
                IncidentTracker.Transition.RECOVERED -> {
                    PocDiagnostics.record(app, "RECOVERED")
                    val id = incidentId; val duration = tracker.duration; val interrupted = tracker.interrupted
                    reports.execute { runCatching {
                        val actual = id ?: DiagnosticRepository.active(app)?.getJSONObject("report")?.getString("incident_id")
                        if (actual != null) DiagnosticRepository.recover(app, actual, duration, interrupted)
                        DiagnosticUploader.kick(app)
                    } }
                }
                else -> Unit
            }
        }
        publish(app)
    }
    private class ProbeHttpError : Exception()
    private fun publish(context: Context) = context.sendBroadcast(Intent(ACTION_CHANGED).setPackage(context.packageName))
}
