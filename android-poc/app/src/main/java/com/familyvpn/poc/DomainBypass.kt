package com.familyvpn.poc

import java.net.IDN
import java.net.URI
import java.util.Locale
import org.json.JSONArray
import org.json.JSONObject

internal object DomainNormalizer {
    fun normalize(input: String): String {
        val value = input.trim()
        require(value.isNotEmpty() && value.none { it.isWhitespace() })
        val uri = URI(if (value.contains("://")) value else "https://$value")
        require(uri.scheme.lowercase(Locale.ROOT) in setOf("http", "https"))
        val authority = uri.rawAuthority ?: throw IllegalArgumentException("INVALID_DOMAIN")
        require('@' !in authority && '[' !in authority && ']' !in authority && '%' !in authority)
        val parts = authority.split(':')
        require(parts.size <= 2)
        if (parts.size == 2) require(parts[1].toIntOrNull() in 1..65535)
        val host = IDN.toASCII(parts[0].removeSuffix("."), IDN.USE_STD3_ASCII_RULES).lowercase(Locale.ROOT)
        val labels = host.split('.')
        require(host.length <= 253 && labels.size >= 2 && labels.last().any { it in 'a'..'z' })
        require(labels.all { it.length in 1..63 && it.matches(Regex("[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")) })
        require(labels.none { it.startsWith("xn--") && IDN.toUnicode(it) == it })
        return host
    }

    fun matches(host: String, domain: String, subdomains: Boolean): Boolean {
        val name = normalize(host)
        return name == domain || (subdomains && name.endsWith(".$domain"))
    }
}

internal data class BypassSettings(
    val applications: Set<String> = emptySet(),
    val domains: Set<String> = emptySet(),
    val includeSubdomains: Boolean = true,
)

internal class DomainBypassUnsupported : IllegalArgumentException("DOMAIN_BYPASS_UNSUPPORTED")

internal object DomainBypassRules {
    fun apply(config: JSONObject, domains: Set<String>, subdomains: Boolean) {
        if (domains.isEmpty()) return
        val normalized = domains.map(DomainNormalizer::normalize).toSortedSet()
        val dns = config.optJSONObject("dns") ?: throw DomainBypassUnsupported()
        if ((dns.optJSONArray("servers")?.length() ?: 0) == 0) throw DomainBypassUnsupported()
        val outbounds = config.getJSONArray("outbounds")
        val tags = (0 until outbounds.length()).map { outbounds.getJSONObject(it).optString("tag") }.toSet()
        var directTag = "family-domain-direct"
        var index = 1
        while (directTag in tags) directTag = "family-domain-direct-${index++}"
        outbounds.put(JSONObject().put("type", "direct").put("tag", directTag))
        dns.put("reverse_mapping", true)
        val route = config.optJSONObject("route") ?: JSONObject().also { config.put("route", it) }
        val previous = route.optJSONArray("rules") ?: JSONArray()
        val rules = JSONArray()
            .put(JSONObject().put("protocol", "dns").put("action", "hijack-dns"))
            .put(JSONObject().put("action", "sniff").put("sniffer", JSONArray(listOf("http", "tls", "quic"))).put("timeout", "300ms"))
            .put(JSONObject().put(if (subdomains) "domain_suffix" else "domain", JSONArray(normalized.toList()))
                .put("action", "route").put("outbound", directTag))
        for (i in 0 until previous.length()) rules.put(previous.get(i))
        route.put("rules", rules)
    }
}
