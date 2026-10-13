package com.familyvpn.poc

/** Conclusions describe observations, never infer a carrier block or a broken VPS. */
internal object DiagnosticAssessment {
    fun classify(directOk: Boolean, profileOk: Boolean, profileDnsFailed: Boolean, serverTcpOk: Boolean): String = when {
        directOk && profileOk -> "CONTROL_REACHABLE_DURING_TEST"
        directOk && profileDnsFailed && serverTcpOk -> "PROFILE_DNS_PATH"
        directOk && !profileOk -> "PROFILE_PATH"
        else -> "UNDETERMINED"
    }
    fun explanation(code: String, russian: Boolean): String = if (russian) when (code) {
        "PROFILE_DNS_PATH" -> "Прямой HTTPS работает хотя бы для одного адреса. DNS обоих контрольных адресов через профиль не прошёл, проверенный TCP-порт сервера доступен. Проверить DNS ядра и историю VPS. Причина отказа DNS пока не установлена."
        "PROFILE_PATH" -> "Прямой HTTPS работает хотя бы для одного адреса, оба HTTPS-запроса через профиль не прошли. Проверить неудачные этапы DNS/TCP/TLS и историю VPS. Блокировка оператором не доказана."
        "CONTROL_REACHABLE_DURING_TEST" -> "На каждом пути доступен хотя бы один контрольный адрес. Сбой мог пройти до диагностики; обход доменов может дать прямой маршрут. Работа прокси не доказана."
        else -> "Недостаточно сопоставимых результатов. Проверить пропущенные и неудачные этапы; после смены сети повторить диагностику. Причина не установлена."
    } else when (code) {
        "PROFILE_DNS_PATH" -> "Direct HTTPS works for at least one target. Both profile DNS probes failed; the tested server TCP port is reachable. Check core DNS and VPS history. The underlying cause is unknown."
        "PROFILE_PATH" -> "Direct HTTPS works for at least one target, both profile HTTPS probes failed. Check DNS/TCP/TLS failures and VPS history. Carrier blocking is not proven."
        "CONTROL_REACHABLE_DURING_TEST" -> "At least one target is reachable on each path. The fault may have recovered; bypass rules may route directly. Proxy health is not proven."
        else -> "Insufficient comparable evidence. Check skipped or failed phases; repeat after network changes. Root cause is unknown."
    }
    fun coreCategory(message: String): String {
        val text = message.lowercase()
        return when {
            "dns" in text && listOf("timeout", "failed", "error").any { it in text } -> "DNS_UPSTREAM_ERROR"
            listOf("tls", "certificate", "handshake").any { it in text } -> "TLS_ERROR"
            "connection refused" in text -> "CONNECTION_REFUSED"
            "timeout" in text || "deadline exceeded" in text -> "CONNECT_TIMEOUT"
            else -> "UNCLASSIFIED"
        }
    }
}
