package com.familyvpn.poc

import org.json.JSONObject
import java.util.UUID

/** Parameters accepted by the Android XHTTP-over-TLS pilot. */
internal data class XhttpProfile(
    val address: String,
    val port: Int,
    val id: UUID,
    val serverName: String,
    val host: String,
    val path: String,
    val expiresAtMs: Long,
) {
    companion object {
        fun parse(profile: JSONObject, nowMs: Long = System.currentTimeMillis()): XhttpProfile {
            require(profile.getInt("schema_version") == 2)
            val expiry = profile.getLong("expires_at_ms")
            if (expiry <= nowMs) throw PilotExpired()
            val endpoint = profile.getJSONObject("endpoint")
            val vless = profile.getJSONObject("vless")
            val transport = profile.getJSONObject("transport")
            val tls = profile.getJSONObject("tls")
            val policy = profile.getJSONObject("policy")
            require(endpoint.keys().asSequence().toSet() == setOf("address", "port"))
            val address = hostname(endpoint.getString("address"))
            val port = endpoint.getInt("port")
            require(port in 1..65535)
            require(vless.getString("encryption") == "none" &&
                (vless.isNull("flow") || vless.optString("flow").isEmpty()))
            val idText = vless.getString("uuid")
            val id = UUID.fromString(idText)
            require(id.toString().equals(idText, ignoreCase = true))
            require(transport.keys().asSequence().toSet() == setOf("type", "mode", "host", "path"))
            require(transport.getString("type") == "xhttp" && transport.getString("mode") == "packet-up")
            val host = hostname(transport.getString("host"))
            val path = transport.getString("path")
            require(path.startsWith("/") && path.length in 1..512 &&
                path.all { it.code in 33..126 && it != '#' && it != '?' })
            val alpn = tls.getJSONArray("alpn")
            require(tls.keys().asSequence().toSet() == setOf("server_name", "alpn"))
            require(alpn.length() == 1 && alpn.getString(0) == "h2")
            require(!profile.has("reality") && policy.getString("routing") == "full_tunnel" &&
                policy.getString("dns") == "remote")
            return XhttpProfile(address, port, id, hostname(tls.getString("server_name")), host, path, expiry)
        }

        private fun hostname(value: String): String {
            require(value.length in 1..253 && value == value.trim())
            require(value.split('.').all { label ->
                label.length in 1..63 && label.first().isLetterOrDigit() &&
                    label.last().isLetterOrDigit() && label.all { it in 'a'..'z' || it in 'A'..'Z' ||
                    it in '0'..'9' || it == '-' }
            })
            return value
        }
    }
}
