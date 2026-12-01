package com.familyvpn.poc

import org.json.JSONObject

internal object XhttpProfileChecks {
    fun run() {
        fun profile() = JSONObject("""
            {"schema_version":2,"expires_at_ms":2000,
             "endpoint":{"address":"other.example.org","port":8443},
             "vless":{"uuid":"aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee","encryption":"none","flow":null},
             "transport":{"type":"xhttp","mode":"packet-up","host":"http.example.org","path":"/different/"},
             "tls":{"server_name":"tls.example.org","alpn":["h2"]},
             "policy":{"routing":"full_tunnel","dns":"remote"}}
        """)
        val parsed = XhttpProfile.parse(profile(), 1000)
        check(parsed.address == "other.example.org" && parsed.port == 8443)
        check(parsed.serverName == "tls.example.org" && parsed.host == "http.example.org" &&
            parsed.path == "/different/")
        fun reject(change: (JSONObject) -> Unit) {
            val value = profile()
            change(value)
            check(runCatching { XhttpProfile.parse(value, 1000) }.isFailure)
        }
        reject { it.put("expires_at_ms", 1000) }
        reject { it.put("schema_version", 1) }
        reject { it.getJSONObject("tls").put("allow_insecure", true) }
        reject { it.getJSONObject("tls").getJSONArray("alpn").put("h3") }
        reject { it.getJSONObject("transport").put("mode", "stream-up") }
        reject { it.getJSONObject("transport").put("path", "/bad\npath") }
        reject { it.getJSONObject("endpoint").put("address", "user@host.example.org") }
        reject { it.getJSONObject("endpoint").put("port", 65536) }
        reject { it.getJSONObject("vless").put("uuid", "1-2-3-4-5") }
        reject { it.getJSONObject("vless").put("flow", "xtls-rprx-vision") }
        reject { it.put("reality", JSONObject()) }
        reject { it.getJSONObject("policy").put("routing", "direct") }
    }
}
