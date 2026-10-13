package com.familyvpn.poc

import android.app.Instrumentation
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.VpnService
import java.io.File
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.json.JSONArray
import org.json.JSONObject

/** Opt-in disposable emulator test against a local HTTP origin and marking SOCKS relay.
 * Never uses a real portal profile, VPN endpoint or external domain.
 */
internal class DomainNetworkChecks(private val test: Instrumentation) {
    private val context = test.targetContext
    private fun service(action: String) {
        val intent = Intent(context, FamilyVpnService::class.java).setAction(action)
        if (action == FamilyVpnService.ACTION_CONNECT) context.startForegroundService(intent)
        else context.startService(intent)
    }
    private fun probe(host: String): String = Socket().use { socket ->
        socket.connect(InetSocketAddress("10.0.2.2", 38080), 3000)
        socket.soTimeout = 5000
        socket.getOutputStream().write("GET / HTTP/1.1\r\nHost: $host\r\nConnection: close\r\n\r\n".toByteArray())
        socket.getInputStream().bufferedReader().readText().substringAfter("\r\n\r\n").trim()
    }
    private fun expect(host: String, expected: String) {
        var last = ""
        repeat(40) {
            last = runCatching { probe(host) }.getOrDefault("RETRY")
            if (last == expected) return
            android.os.SystemClock.sleep(100)
        }
        error("Route for $host: expected $expected, received $last")
    }
    private fun helper(expected: String) {
        val completed = CountDownLatch(1)
        var route = ""
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(c: Context?, intent: Intent?) {
                route = intent?.getStringExtra("route") ?: ""
                completed.countDown()
            }
        }
        context.registerReceiver(receiver, IntentFilter("com.familyvpn.qa.RESULT"), Context.RECEIVER_EXPORTED)
        try {
            context.startActivity(Intent().setClassName("com.familyvpn.qa", "com.familyvpn.qa.ProbeActivity")
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            check(completed.await(10, TimeUnit.SECONDS)) { "HELPER_TIMEOUT" }
            check(route == expected) { "Excluded app route: expected $expected, received $route" }
        } finally { context.unregisterReceiver(receiver) }
    }
    fun run() {
        check(context.packageName.endsWith(".debug") && SecureClientStore.load(context) == null)
        check(VpnService.prepare(context) == null) { "Authorize only this disposable emulator's debug VPN first" }
        val file = File(context.filesDir, "reference-profile.json")
        check(!file.exists() && !FamilyVpnService.running)
        val original = AppPreferences.bypass(context)
        val activity = test.startActivitySync(Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        val config = JSONObject()
            .put("dns", JSONObject().put("servers", JSONArray().put(JSONObject().put("type", "udp").put("tag", "resolver").put("server", "1.1.1.1"))))
            .put("inbounds", JSONArray().put(JSONObject().put("type", "tun").put("tag", "family-tun")
                .put("address", JSONArray().put("172.19.0.1/30")).put("stack", "gvisor")
                .put("dns_mode", "hijack").put("auto_route", true).put("strict_route", true)))
            .put("outbounds", JSONArray().put(JSONObject().put("type", "socks").put("tag", "qa-proxy")
                .put("server", "10.0.2.2").put("server_port", 38081).put("version", "5"))
                .put(JSONObject().put("type", "direct").put("tag", "direct")))
            .put("route", JSONObject().put("auto_detect_interface", true).put("final", "qa-proxy")
                .put("rules", JSONArray().put(JSONObject().put("protocol", "dns").put("action", "hijack-dns"))))
        fun apply(settings: BypassSettings) {
            io.nekohasekai.libbox.Libbox.checkConfig(RuntimeConfig.prepare(context, config.toString(), settings))
            AppPreferences.setBypass(context, settings)
            service(FamilyVpnService.ACTION_RECONNECT)
            android.os.SystemClock.sleep(500)
        }
        try {
            file.writeText(config.toString())
            AppPreferences.setBypass(context, BypassSettings(domains = setOf("example.test"), includeSubdomains = false))
            service(FamilyVpnService.ACTION_CONNECT)
            repeat(100) { if (!FamilyVpnService.running) android.os.SystemClock.sleep(100) }
            check(FamilyVpnService.running) { "QA_VPN_START_FAILED: ${PocState.get(context).first}" }
            expect("control.test", "PROXY")
            val manager = context.getSystemService(android.net.ConnectivityManager::class.java)
            val physical = manager.allNetworks.first { manager.getNetworkCapabilities(it)?.hasTransport(android.net.NetworkCapabilities.TRANSPORT_VPN) == false }
            val vpnNetwork = manager.allNetworks.first { manager.getNetworkCapabilities(it)?.hasTransport(android.net.NetworkCapabilities.TRANSPORT_VPN) == true }
            fun boundProbe(network: android.net.Network): String = network.socketFactory.createSocket().use { socket ->
                socket.connect(InetSocketAddress("10.0.2.2", 38080), 3000)
                socket.soTimeout = 5000
                socket.getOutputStream().write("GET / HTTP/1.1\r\nHost: control.test\r\nConnection: close\r\n\r\n".toByteArray())
                socket.getInputStream().bufferedReader().readText().substringAfter("\r\n\r\n").trim()
            }
            check(boundProbe(physical) == "DIRECT") { "Direct diagnostic socket did not bypass VPN" }
            check(boundProbe(vpnNetwork) == "PROXY") { "Profile diagnostic socket did not use profile route" }
            expect("example.test", "DIRECT")
            expect("badexample.test", "PROXY")
            expect("m.example.test", "PROXY")
            val savedBeforeInvalidImport = AppPreferences.bypass(context)
            val unsupported = JSONObject(config.toString()).apply { remove("dns") }
            check(runCatching { RuntimeConfig.prepare(context, unsupported.toString()) }.exceptionOrNull() is DomainBypassUnsupported)
            check(AppPreferences.bypass(context) == savedBeforeInvalidImport && FamilyVpnService.running)
            check(file.readText() == config.toString())
            expect("control.test", "PROXY")
            apply(BypassSettings(domains = setOf("example.test")))
            expect("m.example.test", "DIRECT")
            expect("control.test", "PROXY")
            expect("badexample.test", "PROXY")
            apply(BypassSettings(setOf("com.familyvpn.qa"), setOf("example.test")))
            expect("example.test", "DIRECT"); expect("control.test", "PROXY")
            helper("DIRECT")
            apply(BypassSettings())
            expect("example.test", "PROXY"); expect("m.example.test", "PROXY")
            helper("PROXY")
            check(file.readText() == config.toString())
        } finally {
            service(FamilyVpnService.ACTION_DISCONNECT)
            repeat(50) { if (FamilyVpnService.running) android.os.SystemClock.sleep(100) }
            AppPreferences.setBypass(context, original)
            file.delete()
            test.runOnMainSync { activity.finish() }
        }
    }
}
