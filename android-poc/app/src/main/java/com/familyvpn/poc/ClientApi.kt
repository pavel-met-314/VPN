package com.familyvpn.poc

import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL

internal class ClientApiException(val status: Int, val code: String, val retryAfterMs: Long = 0) : Exception(code)

internal interface DiagnosticClient {
    fun refresh(refreshToken: String, requestId: String): JSONObject
    fun diagnosticIncident(accessToken: String, report: JSONObject): JSONObject
    fun diagnosticRead(accessToken: String, incidentId: String): JSONObject = JSONObject()
    fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject): JSONObject
}

internal class ClientApi(portalUrl: String) : DiagnosticClient {
    val baseUrl: String

    init {
        val uri = URI(portalUrl.trim().trimEnd('/'))
        require(uri.scheme == "https" && !uri.host.isNullOrBlank() && uri.userInfo == null) {
            "Portal URL must use HTTPS"
        }
        require(uri.path.isNullOrEmpty() && uri.query == null && uri.fragment == null) {
            "Enter only the portal origin"
        }
        baseUrl = uri.toString()
    }

    fun login(username: String, password: String): JSONObject = request(
        "POST", "/sessions",
        JSONObject()
            .put("username", username)
            .put("password", password)
            .put("device_name", "Android phone"),
    )

    override fun refresh(refreshToken: String, requestId: String): JSONObject {
        require(requestId.matches(Regex("[a-f0-9]{32}")))
        return try {
            request("POST", "/sessions/refresh-safe",
                JSONObject().put("refresh_token", refreshToken).put("refresh_request_id", requestId))
        } catch (error: ClientApiException) {
            if (error.status == 404 || error.status == 405) throw ClientApiException(503, "BACKEND_UPDATE_REQUIRED")
            throw error
        }
    }

    fun profile(accessToken: String): JSONObject =
        request("GET", "/profile", bearer = accessToken)

    fun xhttpPilot(accessToken: String): JSONObject =
        request("GET", "/profile/xhttp-pilot", bearer = accessToken)

    fun profiles(accessToken: String): ProfileSetResponse = ManagedProfiles.fetch {
        request("GET", it, bearer = accessToken)
    }

    fun logout(accessToken: String) {
        request("DELETE", "/sessions/current", bearer = accessToken)
    }
    override fun diagnosticIncident(accessToken: String, report: JSONObject): JSONObject =
        request("POST", "/diagnostics/incidents", report, accessToken)
    override fun diagnosticRead(accessToken: String, incidentId: String): JSONObject {
        require(incidentId.matches(Regex("[a-f0-9]{32}")))
        return request("GET", "/diagnostics/incidents/$incidentId", bearer = accessToken)
    }
    override fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject): JSONObject {
        require(incidentId.matches(Regex("[a-f0-9]{32}")))
        return request("POST", "/diagnostics/incidents/$incidentId/recovery", report, accessToken)
    }

    private fun request(
        method: String,
        path: String,
        body: JSONObject? = null,
        bearer: String? = null,
    ): JSONObject {
        val connection = (URL("$baseUrl/portal/api/client/v1$path").openConnection()
            as HttpURLConnection)
        try {
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 10_000
            connection.readTimeout = 10_000
            connection.setRequestProperty("Accept", "application/json")
            if (bearer != null) connection.setRequestProperty("Authorization", "Bearer $bearer")
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val status = connection.responseCode
            if (status == 204) return JSONObject()
            val text = (if (status in 200..299) connection.inputStream else connection.errorStream)
                ?.use { it.bufferedReader(Charsets.UTF_8).readText() }.orEmpty()
            if (status !in 200..299) {
                val code = runCatching {
                    JSONObject(text).getJSONObject("detail").getString("code")
                }.getOrDefault("HTTP_$status")
                throw ClientApiException(status, code, (connection.getHeaderField("Retry-After")?.toLongOrNull() ?: 0).coerceIn(0, 86400) * 1000)
            }
            return JSONObject(text)
        } finally {
            connection.disconnect()
        }
    }
}
