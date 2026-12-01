package com.familyvpn.poc

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.SystemClock
import android.util.AtomicFile
import org.json.JSONObject
import java.io.File
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.net.Inet4Address
import java.util.concurrent.FutureTask
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

internal class PilotExpired : IllegalStateException()
internal class PilotNetworkUnavailable : IllegalStateException()

/** Local debug fixture, staged in the app's private storage. */
internal class XhttpPilot private constructor(
    val address: String,
    val physicalNetwork: Network,
    private val port: Int,
    private val xrayConfig: String,
    private var profile: XhttpProfile,
    private var elapsedDeadlineMs: Long,
    private val profileId: String,
    val renewable: Boolean,
) {
    @Volatile private var accessConnection: HttpURLConnection? = null

    fun cancelProbe() { accessConnection?.disconnect() }

    fun expired(): Boolean = System.currentTimeMillis() >= profile.expiresAtMs ||
        SystemClock.elapsedRealtime() >= elapsedDeadlineMs

    fun renew(context: Context, response: JSONObject): Boolean {
        val updated = validatePortalProfile(response)
        if (profileId.isEmpty() || response.optString("profile_id") != profileId ||
            updated.copy(expiresAtMs = profile.expiresAtMs) != profile) return false
        synchronized(Companion) {
            if (!portalEnabled(context) || !portalFile(context).baseFile.isFile || expired()) return false
            savePortalProfile(context, response, renewable = true)
        }
        if (updated.expiresAtMs != profile.expiresAtMs) {
            elapsedDeadlineMs = SystemClock.elapsedRealtime() +
                (updated.expiresAtMs - System.currentTimeMillis()).coerceAtLeast(0)
            profile = updated
        }
        return true
    }

    @Suppress("DEPRECATION")
    fun verifyAccess(context: Context) {
        val probe = FutureTask {
            val manager = context.getSystemService(ConnectivityManager::class.java)
            val vpn = manager.allNetworks.firstOrNull {
                manager.getNetworkCapabilities(it)?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true
            } ?: throw PilotNetworkUnavailable()
            val endpoints = listOf(
                "https://www.gstatic.com/generate_204" to 204,
                "https://www.cloudflare.com/cdn-cgi/trace" to 200,
            )
            for ((url, expected) in endpoints) {
                if (Thread.currentThread().isInterrupted) throw InterruptedException()
                try {
                    val connection = vpn.openConnection(URL(url)) as HttpURLConnection
                    accessConnection = connection
                    try {
                        connection.connectTimeout = 3_000
                        connection.readTimeout = 3_000
                        connection.useCaches = false
                        connection.instanceFollowRedirects = false
                        if (connection.responseCode == expected) return@FutureTask
                    } finally {
                        connection.disconnect()
                        accessConnection = null
                    }
                } catch (_: java.io.IOException) {
                    // A probe host can fail while the tunnel is healthy.
                }
            }
            error("Pilot HTTPS probes failed")
        }
        try {
            probeWorker.execute(probe)
            probe.get(14, TimeUnit.SECONDS)
        } finally {
            probe.cancel(true)
            cancelProbe()
        }
    }

    companion object {
        private val dnsWorker = ThreadPoolExecutor(0, 1, 30, TimeUnit.SECONDS,
            SynchronousQueue<Runnable>(), ThreadPoolExecutor.AbortPolicy())
        private val probeWorker = ThreadPoolExecutor(0, 1, 30, TimeUnit.SECONDS,
            SynchronousQueue<Runnable>(), ThreadPoolExecutor.AbortPolicy())

        fun portalSupported(): Boolean = BuildConfig.XHTTP_PORTAL_PILOT && Build.VERSION.SDK_INT >= 33

        fun setPortalEnabled(context: Context, enabled: Boolean) {
            check(portalSupported())
            check(!FamilyVpnService.running)
            val marker = File(context.filesDir, "xhttp-portal.enabled")
            if (enabled) check(marker.isFile || marker.createNewFile()) else check(!marker.exists() || marker.delete())
        }

        private fun portalFile(context: Context) =
            AtomicFile(File(context.filesDir, "xhttp-portal-profile.json"))

        fun portalEnabled(context: Context): Boolean =
            portalSupported() && File(context.filesDir, "xhttp-portal.enabled").isFile

        private fun profile(context: Context) = if (portalEnabled(context)) portalFile(context).baseFile
            else File(context.filesDir, "xhttp-pilot.json")

        @Synchronized fun clearPortalProfile(context: Context) {
            check(portalEnabled(context))
            portalFile(context).delete()
        }

        @Synchronized fun savePortalProfile(context: Context, profile: JSONObject, renewable: Boolean = false) {
            check(portalEnabled(context))
            validatePortalProfile(profile)
            val stored = JSONObject(profile.toString()).put("local_renewable", renewable)
            val bytes = stored.toString().toByteArray(Charsets.UTF_8)
            require(bytes.size <= 8192)
            val file = portalFile(context)
            val output = file.startWrite()
            try {
                output.write(bytes)
                file.finishWrite(output)
            } catch (error: Exception) {
                file.failWrite(output)
                throw error
            }
        }

        @Synchronized fun renewableProfileId(context: Context): String? {
            if (!portalEnabled(context)) return null
            val file = portalFile(context).baseFile
            if (file.length() !in 1..8192) return null
            val stored = JSONObject(file.readText())
            return stored.optString("profile_id").takeIf { it.isNotEmpty() && stored.optBoolean("local_renewable") }
        }

        private fun validatePortalProfile(profile: JSONObject): XhttpProfile = XhttpProfile.parse(profile)
        private fun executable(context: Context) = File(context.applicationInfo.nativeLibraryDir, "libfamilyxray.so")

        fun available(context: Context): Boolean =
            portalSupported() && (BuildConfig.DEBUG || portalEnabled(context)) && profile(context).isFile

        fun profileExpired(context: Context): Boolean = runCatching {
            val file = profile(context)
            require(file.length() in 1..8192)
            XhttpProfile.parse(JSONObject(file.readText()))
        }.exceptionOrNull() is PilotExpired

        fun snapshot(context: Context): ConnectionSnapshot? {
            if (!available(context)) return null
            check(executable(context).canExecute()) { "Missing Xray pilot binary" }
            val file = profile(context)
            require(file.length() in 1..8192)
            val sourceProfile = JSONObject(file.readText())
            val profile = XhttpProfile.parse(sourceProfile)
            val expiry = profile.expiresAtMs
            val manager = context.getSystemService(ConnectivityManager::class.java)
            val active = manager.activeNetwork
            @Suppress("DEPRECATION")
            val network = (listOfNotNull(active) + manager.allNetworks).firstOrNull {
                val caps = manager.getNetworkCapabilities(it)
                caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                    !caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
            } ?: throw PilotNetworkUnavailable()
            val lookup = FutureTask { network.getAllByName(profile.address).filterIsInstance<Inet4Address>()
                .firstOrNull { !it.isAnyLocalAddress && !it.isLoopbackAddress && !it.isLinkLocalAddress &&
                    !it.isSiteLocalAddress && !it.isMulticastAddress }?.hostAddress
                ?: throw PilotNetworkUnavailable() }
            val address = try {
                dnsWorker.execute(lookup)
                lookup.get(5, TimeUnit.SECONDS)
            } catch (error: Exception) {
                lookup.cancel(true)
                throw PilotNetworkUnavailable()
            }
            val id = profile.id
            if (expiry <= System.currentTimeMillis()) throw PilotExpired()
            val elapsedDeadline = if (expiry == Long.MAX_VALUE) Long.MAX_VALUE else
                SystemClock.elapsedRealtime() + (expiry - System.currentTimeMillis()).coerceAtLeast(0)
            val port = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { it.localPort }
            val password = UUID.randomUUID().toString()
            val xray = """
                {
                  "log":{"loglevel":"warning"},
                  "inbounds":[{"listen":"127.0.0.1","port":$port,"protocol":"socks",
                    "settings":{"auth":"password","accounts":[{"user":"pilot","pass":"$password"}]}}],
                  "outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"$address","port":${profile.port},
                    "users":[{"id":"$id","encryption":"none"}]}]},
                    "streamSettings":{"network":"xhttp","security":"tls",
                      "tlsSettings":{"serverName":${JSONObject.quote(profile.serverName)},"alpn":["h2"]},
                      "xhttpSettings":{"host":${JSONObject.quote(profile.host)},"path":${JSONObject.quote(profile.path)},"mode":"packet-up"}}}]
                }
            """.trimIndent()
            val singBox = """
                {
                  "dns":{"servers":[{"type":"https","tag":"remote","server":"1.1.1.1","detour":"pilot"}],
                    "final":"remote","strategy":"ipv4_only"},
                  "inbounds":[{"type":"tun","tag":"pilot-tun","address":["172.19.0.1/30"],
                    "stack":"gvisor","mtu":1500,"auto_route":true,"strict_route":true,"dns_mode":"hijack"}],
                  "outbounds":[{"type":"socks","tag":"pilot","server":"127.0.0.1","server_port":$port,
                    "username":"pilot","password":"$password","network":"tcp"}],
                  "route":{"auto_detect_interface":true,"final":"pilot",
                    "rules":[{"protocol":"dns","action":"hijack-dns"}]}
                }
            """.trimIndent()
            return ConnectionSnapshot(singBox, singBox, "", null, "xhttp-pilot", "XHTTP pilot", false,
                pilot = XhttpPilot(address, network, port, xray, profile, elapsedDeadline,
                    sourceProfile.optString("profile_id"),
                    portalEnabled(context) && sourceProfile.optBoolean("local_renewable")))
        }

    }

    fun start(context: Context): Process {
        if (Build.VERSION.SDK_INT < 33) error("XHTTP requires Android 13")
        val file = File.createTempFile("xhttp-", ".json", context.cacheDir)
        var process: Process? = null
        try {
            file.writeText(xrayConfig)
            val child = ProcessBuilder(executable(context).path, "run", "-config", file.path)
                .redirectErrorStream(true).redirectOutput(File("/dev/null")).start()
            process = child
            val deadline = SystemClock.elapsedRealtime() + 3_000
            while (SystemClock.elapsedRealtime() < deadline && child.isAlive) {
                val ready = runCatching {
                    Socket().use { it.connect(InetSocketAddress("127.0.0.1", port), 100) }
                }.isSuccess
                if (ready && child.isAlive) return child
                SystemClock.sleep(50)
            }
            error("Xray pilot did not start")
        } catch (error: Exception) {
            process?.destroyForcibly()
            throw error
        } finally {
            file.delete()
        }
    }
}

