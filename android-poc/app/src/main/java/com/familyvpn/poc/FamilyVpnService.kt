package com.familyvpn.poc

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.IpPrefix
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.VpnService
import android.os.Build
import android.os.ParcelFileDescriptor
import android.os.SystemClock
import android.util.Log
import io.nekohasekai.libbox.CommandServer
import io.nekohasekai.libbox.CommandServerHandler
import io.nekohasekai.libbox.Libbox
import io.nekohasekai.libbox.OverrideOptions
import io.nekohasekai.libbox.SystemProxyStatus
import io.nekohasekai.libbox.TunOptions
import java.io.File
import java.net.InetAddress
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

class FamilyVpnService : VpnService(), CommandServerHandler {
    companion object {
        const val ACTION_CONNECT = "com.familyvpn.poc.CONNECT"
        const val ACTION_DISCONNECT = "com.familyvpn.poc.DISCONNECT"
        const val ACTION_RECONNECT = "com.familyvpn.poc.RECONNECT"
        const val ACTION_APPLY_SETTINGS = "com.familyvpn.poc.APPLY_SETTINGS"
        @Volatile internal var activeConnection: ConnectionSnapshot? = null
        const val ACTION_NOTIFICATION = "com.familyvpn.poc.NOTIFICATION"
        @Volatile internal var running = false
        @Volatile internal var sessionStartedAt = 0L
        private const val CHANNEL = "family_vpn_poc"
        private const val NOTIFICATION_ID = 1
    }

    private val worker = Executors.newSingleThreadScheduledExecutor()
    private val leaseWorker = Executors.newSingleThreadScheduledExecutor()
    private var server: CommandServer? = null
    private var tun: ParcelFileDescriptor? = null
    @Volatile private var pilot: XhttpPilot? = null
    private var pilotProcess: Process? = null
    private var pilotWatch: ScheduledFuture<*>? = null
    private var pilotLease: ScheduledFuture<*>? = null
    private var pilotNetworkCallback: ConnectivityManager.NetworkCallback? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_CONNECT, ACTION_RECONNECT -> {
                startInForeground()
                worker.execute {
                    applyVpn(runCatching { RuntimeConfig.snapshot(this) }, intent.action == ACTION_RECONNECT)
                }
            }
            ACTION_DISCONNECT -> {
                pilot?.cancelProbe()
                worker.execute { stopVpn() }
            }
            ACTION_APPLY_SETTINGS -> {
                worker.execute {
                    if (server != null) applyVpn(runCatching { RuntimeConfig.snapshot(this, settingsOnly = true) }, true)
                }
            }
            ACTION_NOTIFICATION -> if (running) startInForeground()
        }
        return START_STICKY
    }

    override fun onRevoke() {
        pilot?.cancelProbe()
        worker.execute { stopVpn() }
    }

    override fun onDestroy() {
        pilot?.cancelProbe()
        worker.execute {
            cleanup()
            val state = PocState.get(this).first
            if (state != "FAILED" && state != "DISCONNECTED") {
                PocState.set(this, "DISCONNECTED")
            }
        }
        worker.shutdown()
        leaseWorker.shutdownNow()
        super.onDestroy()
    }

    private fun applyVpn(candidate: Result<ConnectionSnapshot>, reconnect: Boolean) {
        if (server != null && !reconnect) return
        try {
            val snapshot = candidate.getOrThrow()
            SingBoxRuntime.ensureSetup(this)
            ConnectionTransition.apply(snapshot,
                validate = { Libbox.checkConfig(it.config) },
                stop = { if (server != null) { PocState.set(this, "CONNECTING"); cleanup() } },
                start = { startVpn(it) })
        } catch (error: Exception) {
            val code = when (error) {
                is ConnectionDisabled -> "CONNECTION_DISABLED"
                is ConnectionUnavailable -> "CONNECTION_UNAVAILABLE"
                is BypassConflict -> "BYPASS_CONFLICT"
                is PilotExpired -> "PILOT_EXPIRED"
                is PilotNetworkUnavailable -> "PILOT_NETWORK_CHANGED"
                else -> "CONFIG_REJECTED"
            }
            PocState.set(this, if (running) "CORE_RUNNING" else "FAILED", code)
            if (!running) { stopForeground(STOP_FOREGROUND_REMOVE); stopSelf() }
        }
    }

    private fun startVpn(snapshot: ConnectionSnapshot) {

        if (server != null) return
        val startedAt = SystemClock.elapsedRealtime()
        PocDiagnostics.record(this, "START_ENTER")
        try {
            check(prepare(this) == null) { "VPN permission missing" }
            pilot = snapshot.pilot
            if (pilot?.expired() == true) throw PilotExpired()
            snapshot.pilot?.let { pilotProcess = it.start(this) }
            val config = snapshot.config
            PocDiagnostics.record(this, "CONFIG_VALID")
            val engine = Libbox.newCommandServer(this, AndroidPlatformBridge(this))
            server = engine
            engine.start()
            PocDiagnostics.record(this, "CORE_STARTING")
            engine.startOrReloadService(config, OverrideOptions())
            activeConnection = snapshot
            if (pilot != null) {
                PocState.set(this, "CONNECTING")
                try {
                    pilot?.verifyAccess(this)
                } catch (error: Exception) {
                    PocState.set(this, "FAILED", "PILOT_ACCESS_FAILED")
                    PocDiagnostics.record(this, "CORE_START", "PILOT_ACCESS_FAILED")
                    stopVpn(false)
                    return
                }
                if (pilot?.expired() == true) throw PilotExpired()
            }
            sessionStartedAt = SystemClock.elapsedRealtime()
            running = true
            ConnectionDiagnostics.activeConfig = config
            ConnectionDiagnostics.interrupted()
            CoreDiagnosticLogs.start()
            // Core startup is not proof of internet or DNS reachability.
            PocState.set(this, "CORE_RUNNING")
            PingMonitor.start(this)
            if (pilot != null && Build.VERSION.SDK_INT >= 33) {
                val activePilot = checkNotNull(pilot)
                var preferredNetwork: Network? = activePilot.physicalNetwork
                var coreNetwork: Network? = preferredNetwork
                val connectivity = getSystemService(ConnectivityManager::class.java)
                val runtime = snapshot.runtimeId
                pilotNetworkCallback = object : ConnectivityManager.NetworkCallback() {
                    override fun onAvailable(network: Network) = updateNetwork {
                        preferredNetwork = network
                    }

                    override fun onLost(lost: Network) {
                        updateNetwork {
                            if (preferredNetwork == lost) preferredNetwork = null
                            if (coreNetwork == lost) coreNetwork = null
                        }
                    }
                    private fun updateNetwork(change: () -> Unit) {
                        if (worker.isShutdown) return
                        runCatching { worker.execute {
                            if (activeConnection?.runtimeId == runtime) change()
                        } }
                    }
                }
                connectivity.registerBestMatchingNetworkCallback(NetworkRequest.Builder()
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN).build(), pilotNetworkCallback!!,
                    android.os.Handler(mainLooper))
                pilotWatch = worker.scheduleWithFixedDelay({
                    if (Build.VERSION.SDK_INT < 33) return@scheduleWithFixedDelay
                    val error = when {
                        activePilot.expired() -> "PILOT_EXPIRED"
                        preferredNetwork != null && preferredNetwork == coreNetwork &&
                            pilotProcess?.isAlive != true -> "PILOT_CORE_EXITED"
                        else -> null
                    }
                    if (error != null) {
                        PocState.set(this, "FAILED", error)
                        stopVpn(false)
                    } else if (preferredNetwork != null && preferredNetwork != coreNetwork) {
                        // Keep the TUN and its routes while replacing the transport's sockets.
                        pilotProcess?.destroyForcibly()
                        if (pilotProcess?.waitFor(1, TimeUnit.SECONDS) != false) {
                            pilotProcess = runCatching { activePilot.start(this) }.getOrNull()
                            if (pilotProcess != null) {
                                coreNetwork = preferredNetwork
                                PocDiagnostics.record(this, "NETWORK_CHANGED")
                                PingMonitor.invalidate(this)
                                PingMonitor.refresh(this)
                            }
                        }
                    }
                }, 1, 1, TimeUnit.SECONDS)
                snapshot.pilot?.takeIf { it.renewable }?.let { active ->
                    pilotLease = leaseWorker.scheduleWithFixedDelay({
                        val result = runCatching {
                            val saved = SecureClientStore.load(this)
                                ?: throw ClientApiException(401, "AUTH_REQUIRED")
                            val api = ClientApi(saved.portalUrl)
                            ClientSessionCoordinator.authorized(this, api) { api.xhttpPilot(it) }
                        }
                        if (!worker.isShutdown) runCatching { worker.execute {
                            if (activeConnection?.runtimeId != runtime || pilot !== active) return@execute
                            val error = result.exceptionOrNull() as? ClientApiException
                            val denied = error?.code == "VPN_ACCESS_DENIED"
                            val response = result.getOrNull()
                            if (denied || (response != null && !runCatching {
                                    active.renew(this, response)
                                }.getOrDefault(false))) {
                                if (XhttpPilot.portalEnabled(this)) XhttpPilot.clearPortalProfile(this)
                                PocState.set(this, "FAILED", "PILOT_EXPIRED")
                                stopVpn(false)
                            }
                        } }
                    }, 0, 60, TimeUnit.SECONDS)
                }
            }
            PocDiagnostics.record(this, "CORE_START", durationMs = SystemClock.elapsedRealtime() - startedAt)
        } catch (e: Exception) {
            Log.w("FamilyVpnPoC", "Connect failed: ${e.javaClass.simpleName}")
            PocState.set(this, "FAILED", if (e is PilotExpired) "PILOT_EXPIRED" else e.javaClass.simpleName)
            PocDiagnostics.record(this, "CORE_START", e.javaClass.simpleName, SystemClock.elapsedRealtime() - startedAt)
            stopVpn(false)
        }
    }

    private fun stopVpn(updateState: Boolean = true) {
        if (updateState) PocState.set(this, "STOPPING")
        cleanup()
        if (updateState) PocState.set(this, "DISCONNECTED")
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun cleanup() {
        pilot?.cancelProbe()
        pilotNetworkCallback?.let {
            runCatching { getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(it) }
        }
        pilotNetworkCallback = null
        pilotWatch?.cancel(false)
        pilotWatch = null
        pilotLease?.cancel(true)
        pilotLease = null
        ConnectionDiagnostics.interrupted()
        ConnectionDiagnostics.activeConfig = null
        ConnectionDiagnostics.physicalNetwork = null
        CoreDiagnosticLogs.stop()
        running = false
        sessionStartedAt = 0L
        activeConnection = null
        PingMonitor.stop(this)
        PingMonitor.invalidate(this)
        runCatching { server?.closeService() }
        runCatching { server?.close() }
        server = null
        runCatching { tun?.close() }
        tun = null
        if (Build.VERSION.SDK_INT >= 26) pilotProcess?.destroyForcibly()
        pilotProcess = null
        pilot = null
    }

    internal fun openTun(options: TunOptions): Int {
        check(prepare(this) == null) { "VPN permission revoked" }
        val builder = Builder().setSession("Family VPN").setMtu(options.mtu)
        if (Build.VERSION.SDK_INT >= 29) builder.setMetered(false)
        val v4 = options.inet4Address
        while (v4.hasNext()) v4.next().also { builder.addAddress(it.address(), it.prefix()) }
        val v6 = options.inet6Address
        while (v6.hasNext()) v6.next().also { builder.addAddress(it.address(), it.prefix()) }

        if (options.autoRoute) {
            val dnsMode = options.dnsMode
            if (dnsMode != null && dnsMode.value != Libbox.DNSModeDisabled) {
                val dns = options.dnsServerAddress
                while (dns.hasNext()) builder.addDnsServer(dns.next())
            }
            if (Build.VERSION.SDK_INT >= 33) {
                val route4 = options.inet4RouteAddress
                if (route4.hasNext()) while (route4.hasNext()) {
                    route4.next().also { builder.addRoute(IpPrefix(InetAddress.getByName(it.address()), it.prefix())) }
                } else if (options.inet4Address.hasNext()) builder.addRoute("0.0.0.0", 0)
                val route6 = options.inet6RouteAddress
                if (route6.hasNext()) while (route6.hasNext()) {
                    route6.next().also { builder.addRoute(IpPrefix(InetAddress.getByName(it.address()), it.prefix())) }
                } else if (options.inet6Address.hasNext()) builder.addRoute("::", 0)
                val excluded4 = options.inet4RouteExcludeAddress
                while (excluded4.hasNext()) excluded4.next().also {
                    builder.excludeRoute(IpPrefix(InetAddress.getByName(it.address()), it.prefix()))
                }
                val excluded6 = options.inet6RouteExcludeAddress
                while (excluded6.hasNext()) excluded6.next().also {
                    builder.excludeRoute(IpPrefix(InetAddress.getByName(it.address()), it.prefix()))
                }
            } else {
                val route4 = options.inet4RouteRange
                while (route4.hasNext()) route4.next().also { builder.addRoute(it.address(), it.prefix()) }
                val route6 = options.inet6RouteRange
                while (route6.hasNext()) route6.next().also { builder.addRoute(it.address(), it.prefix()) }
            }
            val included = options.includePackage
            while (included.hasNext()) builder.addAllowedApplication(included.next())
            val excluded = options.excludePackage
            while (excluded.hasNext()) builder.addDisallowedApplication(excluded.next())
        }
        pilot?.let {
            if (Build.VERSION.SDK_INT < 33) error("XHTTP requires Android 13")
            builder.excludeRoute(IpPrefix(InetAddress.getByName(it.address), 32))
        }
        val descriptor = builder.establish() ?: error("TUN establishment failed")
        tun = descriptor
        PocDiagnostics.record(this, "TUN_ESTABLISHED")
        return descriptor.fd
    }

    internal fun protectSocket(fd: Int) {
        check(protect(fd)) { "Cannot protect core socket" }
    }

    private fun startInForeground() {
        val localized = AppPreferences.localized(this)
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= 26) {
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL, "Family VPN", NotificationManager.IMPORTANCE_LOW),
            )
        }
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val builder = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(this, CHANNEL)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }
        val notification = builder
            .setContentTitle("Family VPN")
            .setContentText(localized.getString(R.string.vpn_notification))
            .setSmallIcon(R.drawable.ic_link)
            .setContentIntent(open)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else startForeground(NOTIFICATION_ID, notification)
    }

    override fun serviceStop() { worker.execute { stopVpn() } }
    override fun serviceReload() = Unit
    override fun getSystemProxyStatus(): SystemProxyStatus = SystemProxyStatus()
    override fun setSystemProxyEnabled(enabled: Boolean) = Unit
    override fun triggerNativeCrash() = Unit
    override fun writeDebugMessage(message: String?) = Unit
    override fun connectSSHAgent(): Int = -1
}

/** Validation precedes disruption; callers serialize commands on the service worker. */
internal object ConnectionTransition {
    fun <T> apply(candidate: T, validate: (T) -> Unit, stop: () -> Unit, start: (T) -> Unit) {
        validate(candidate)
        stop()
        start(candidate)
    }
}

