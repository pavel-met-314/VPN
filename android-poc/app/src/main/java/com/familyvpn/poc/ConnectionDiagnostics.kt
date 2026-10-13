package com.familyvpn.poc

import android.content.Context
import android.net.ConnectivityManager
import android.net.DnsResolver
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.CancellationSignal
import android.os.SystemClock
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.SocketTimeoutException
import java.net.URL
import java.net.UnknownHostException
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Callable
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.SSLException

/** Bounded probes: no process-wide binding, profile rewriting, or reconnect. */
internal object ConnectionDiagnostics {
    val session = java.util.UUID.randomUUID().toString()
    private val lastRcode = ThreadLocal<Int?>()
    private val busy = AtomicBoolean()
    private val coordinator = java.util.concurrent.Executors.newSingleThreadExecutor()
    private val probes = ThreadPoolExecutor(4, 4, 0, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(24))
    @Volatile var physicalNetwork: Network? = null
    @Volatile var activeConfig: String? = null
    @Volatile var generation = 0L
    @Volatile var running = false
        private set
    private val endpoints = listOf("GOOGLE" to "https://www.gstatic.com/generate_204", "CLOUDFLARE" to "https://www.cloudflare.com/cdn-cgi/trace")
    fun directEnabled(context: Context) = context.getSharedPreferences("app_settings", 0).getBoolean("diagnostic_direct", true)
    fun setDirect(context: Context, enabled: Boolean) {
        check(context.getSharedPreferences("app_settings", 0).edit().putBoolean("diagnostic_direct", enabled).commit())
        generation++
    }
    fun interrupted() { generation++ }
    fun launch(context: Context, item: JSONObject? = null): Boolean {
        if (!busy.compareAndSet(false, true)) return false
        running = true
        val app = context.applicationContext
        coordinator.execute {
            var id: String? = null
            try {
                if (item == null) PocDiagnostics.record(app, "DIAGNOSTIC_STARTED")
                val snapshot = item ?: DiagnosticRepository.create(app, System.currentTimeMillis(), "IO_ERROR", PingMonitor.milliseconds, true)
                id = snapshot.getJSONObject("report").getString("incident_id")
                if (snapshot.has("runtime_id") && snapshot.optString("runtime_id") != FamilyVpnService.activeConnection?.runtimeId) {
                    DiagnosticRepository.update(app, id) { it.getJSONObject("report").put("diagnostic_state", "INTERRUPTED") }
                } else collect(app, id, item != null)
            } catch (_: Exception) {
                PocDiagnostics.record(app, "CORE_EVENT", "CORE_ERROR")
            } finally {
                runCatching { id?.let { actual -> DiagnosticRepository.update(app, actual) {
                    if (it.getJSONObject("report").optString("diagnostic_state") == "RUNNING")
                        it.getJSONObject("report").put("diagnostic_state", "INTERRUPTED")
                } } }
                running = false; busy.set(false)
                DiagnosticUploader.kick(app)
            }
        }
        return true
    }
    private fun collect(app: Context, id: String, automatic: Boolean) {
        val prefs = app.getSharedPreferences("app_settings", 0)
        val now = System.currentTimeMillis()
        if (automatic && now - prefs.getLong("diagnostic_last_auto", 0) in 0 until 600_000) {
            DiagnosticRepository.update(app, id) { it.getJSONObject("report").put("diagnostic_state", "RATE_LIMITED") }
            return
        }
        if (automatic) check(prefs.edit().putLong("diagnostic_last_auto", now).commit())
        val ticket = generation
        val manager = app.getSystemService(ConnectivityManager::class.java)
        val networks = manager.allNetworks
        val vpn = networks.firstOrNull { manager.getNetworkCapabilities(it)?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true }
        val physical = physicalNetwork?.takeIf { it in networks } ?: networks.firstOrNull { network -> manager.getNetworkCapabilities(network)?.let {
            !it.hasTransport(NetworkCapabilities.TRANSPORT_VPN) && it.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        } == true }
        val results = JSONArray()
        val tasks = mutableListOf<Callable<JSONObject>>()
        val specs = mutableListOf<Triple<String, String, String>>()
        for ((route, network) in listOf("DIRECT" to physical, "PROFILE" to vpn)) {
            for ((target, url) in endpoints) for (phase in listOf("DNS", "TCP", "TLS", "HTTPS")) {
                specs += Triple(route, target, phase)
                tasks += Callable {
                    probe(route, target, phase) {
                        requireNetwork(app, ticket, manager, network, route)
                        val host = URL(url).host
                        when (phase) {
                            "DNS" -> dns(network!!, host)
                            "TCP", "TLS" -> {
                                val address = network!!.getAllByName(host).first()
                                network.socketFactory.createSocket().use { socket ->
                                    socket.soTimeout = 5_000
                                    socket.connect(InetSocketAddress(address, 443), 5_000)
                                    if (phase == "TLS") {
                                        val secure = (javax.net.ssl.SSLSocketFactory.getDefault() as javax.net.ssl.SSLSocketFactory)
                                            .createSocket(socket, host, 443, false) as javax.net.ssl.SSLSocket
                                        secure.use {
                                            it.soTimeout = 5_000
                                            it.sslParameters = it.sslParameters.apply { endpointIdentificationAlgorithm = "HTTPS" }
                                            it.startHandshake()
                                        }
                                    }
                                }
                                "OK"
                            }
                            else -> {
                                val connection = network!!.openConnection(URL(url)) as HttpURLConnection
                                try {
                                    connection.connectTimeout = 5_000; connection.readTimeout = 5_000
                                    connection.instanceFollowRedirects = false; connection.useCaches = false
                                    val code = connection.responseCode
                                    if (code != if (target == "GOOGLE") 204 else 200) throw HttpFailure()
                                } finally { connection.disconnect() }
                                "OK"
                            }
                        }
                    }
                }
            }
        }
        // Only a single unambiguous VLESS endpoint; selectors/imported chains are not guessed.
        val config = activeConfig?.let { runCatching { JSONObject(it) }.getOrNull() }
        val array = config?.optJSONArray("outbounds")
        val servers = (0 until (array?.length() ?: 0)).mapNotNull { array?.optJSONObject(it) }.filter { it.optString("type") == "vless" }
        val server = servers.singleOrNull()?.takeIf { config?.optJSONObject("route")?.optString("final") == it.optString("tag") }
        for (phase in listOf("DNS", "TCP")) {
            specs += Triple("DIRECT", "VPN_SERVER", phase)
            tasks += Callable {
                probe("DIRECT", "VPN_SERVER", phase) {
                    requireNetwork(app, ticket, manager, physical, "DIRECT")
                    if (server == null) throw Skipped("UNSUPPORTED_PROFILE")
                    val host = server.getString("server")
                    if (phase == "DNS") dns(physical!!, host)
                    else {
                        val addresses = physical!!.getAllByName(host)
                        physical.socketFactory.createSocket().use { socket ->
                            socket.connect(InetSocketAddress(addresses.first(), server.getInt("server_port")), 5_000)
                        }
                        "OK"
                    }
                }
            }
        }
        val deadline = SystemClock.elapsedRealtime() + 30_000
        val futures = tasks.map { task -> probes.submit(task) }
        var state = "COMPLETE"
        futures.forEachIndexed { index, future ->
            val result = try { future.get((deadline - SystemClock.elapsedRealtime()).coerceAtLeast(1), TimeUnit.MILLISECONDS) }
            catch (_: Exception) {
                val (route, target, phase) = specs[index]
                future.cancel(true); state = "PARTIAL"
                JSONObject().put("time_ms", now).put("route", route).put("target", target).put("phase", phase)
                    .put("code", "DEADLINE").put("duration_ms", 30_000).put("cache_possible", true)
            }
            results.put(result)
        }
        probes.purge()
        if (ticket != generation || listOfNotNull(vpn, physical).any { it !in manager.allNetworks }) state = "INTERRUPTED"
        val values = (0 until results.length()).map { results.getJSONObject(it) }
        fun ok(route: String, phase: String, target: String? = null) = values.any {
            it.getString("route") == route && it.getString("phase") == phase && it.getString("code") == "OK" && (target == null || it.getString("target") == target)
        }
        val dnsFailed = values.filter { it.getString("route") == "PROFILE" && it.getString("phase") == "DNS" }
            .all { it.getString("code") in setOf("DNS_ERROR", "TIMEOUT", "DNS_RCODE_ERROR") }
        val assessment = if (state == "INTERRUPTED") "UNDETERMINED" else DiagnosticAssessment.classify(
            ok("DIRECT", "HTTPS"), ok("PROFILE", "HTTPS"), dnsFailed, ok("DIRECT", "TCP", "VPN_SERVER"))
        DiagnosticRepository.update(app, id) {
            it.getJSONObject("report").put("diagnostic_state", state).put("diagnostic_finished_at_ms", System.currentTimeMillis())
                .put("probes", results).put("assessment", assessment).put("core_errors", JSONArray(CoreDiagnosticLogs.snapshot()))
        }
    }
    private fun requireNetwork(app: Context, ticket: Long, manager: ConnectivityManager, network: Network?, route: String) {
        if (ticket != generation) throw Skipped("INTERRUPTED")
        if (route == "DIRECT" && !directEnabled(app)) throw Skipped("DISABLED")
        if (network == null || network !in manager.allNetworks) throw Skipped("NO_NETWORK")
    }
    private fun dns(network: Network, host: String): String {
        if (Build.VERSION.SDK_INT < 29) { network.getAllByName(host); return "OK" }
        val done = CountDownLatch(1)
        val cancellation = CancellationSignal()
        var code = "DNS_ERROR"
        var responseCode: Int? = null
        DnsResolver.getInstance().query(network, host, DnsResolver.FLAG_NO_CACHE_LOOKUP,
            java.util.concurrent.Executor { it.run() }, cancellation, object : DnsResolver.Callback<List<InetAddress>> {
                override fun onAnswer(answer: List<InetAddress>, rcode: Int) { responseCode = rcode; code = if (rcode == 0 && answer.isNotEmpty()) "OK" else "DNS_RCODE_ERROR"; done.countDown() }
                override fun onError(error: DnsResolver.DnsException) { code = "DNS_ERROR"; done.countDown() }
            })
        try { if (!done.await(5, TimeUnit.SECONDS)) throw SocketTimeoutException(); lastRcode.set(responseCode); return code }
        finally { cancellation.cancel() }
    }
    private fun probe(route: String, target: String, phase: String, action: () -> String): JSONObject {
        lastRcode.remove()
        val started = System.currentTimeMillis(); val elapsed = SystemClock.elapsedRealtime()
        val code = try { action() } catch (e: Exception) { when (e) {
            is Skipped -> e.result; is UnknownHostException -> "DNS_ERROR"; is SocketTimeoutException -> "TIMEOUT"
            is SSLException -> "TLS_ERROR"; is HttpFailure -> "HTTP_ERROR"; is java.net.ConnectException -> if (e.message.orEmpty().contains("refused", ignoreCase = true)) "CONNECTION_REFUSED" else "CONNECT_ERROR"
            is InterruptedException -> "INTERRUPTED"; else -> "IO_ERROR"
        } }
        return JSONObject().put("time_ms", started).put("route", route).put("target", target).put("phase", phase)
            .put("code", code).put("dns_rcode", lastRcode.get() ?: JSONObject.NULL).put("duration_ms", SystemClock.elapsedRealtime() - elapsed)
            .put("cache_possible", phase == "DNS" && (Build.VERSION.SDK_INT < 29 || route == "PROFILE"))
    }
    private class HttpFailure : Exception()
    private class Skipped(val result: String) : Exception()
}
