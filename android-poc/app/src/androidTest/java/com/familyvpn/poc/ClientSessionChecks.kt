package com.familyvpn.poc

import android.app.Instrumentation
import org.json.JSONObject
import java.io.IOException

/** Только synthetic данные в собственной disposable debug-установке. */
internal class ClientSessionChecks(private val instrumentation: Instrumentation) {
    fun restartPhase(phase: String) = synchronized(ClientSessionCoordinator.lock) {
        val context = instrumentation.targetContext
        check(BuildConfig.DEBUG && context.packageName.endsWith(".debug"))
        val prefs = context.getSharedPreferences("session_restart_test", 0)
        val client = object : DiagnosticClient {
            override fun refresh(refreshToken: String, requestId: String): JSONObject {
                check(refreshToken == "restart-synthetic-source")
                if (phase == "prepare") throw IOException("Synthetic lost response")
                check(requestId == prefs.getString("pending", null))
                return JSONObject().put("refresh_token", "restart-synthetic-next").put("access_token", "restart-synthetic-access")
                    .put("refresh_request_id", requestId).put("expires_in", 900)
            }
            override fun diagnosticIncident(accessToken: String, report: JSONObject) = JSONObject()
            override fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject) = JSONObject()
        }
        if (phase == "prepare") {
            check(SecureClientStore.load(context) == null)
            SecureClientStore.save(context, SavedClient("https://session-restart-test.invalid", "restart-synthetic-source",
                JSONObject().put("profile_id", "restart-synthetic-owner")))
            check(runCatching { ClientSessionCoordinator.access(context, client) }.isFailure)
            check(prefs.edit().putString("pending", SecureClientStore.load(context)!!.pendingRequestId).commit())
        } else {
            check(phase == "resume")
            try {
                check(SecureClientStore.load(context)!!.pendingRequestId == prefs.getString("pending", null))
                ClientSessionCoordinator.access(context, client)
                val saved = checkNotNull(SecureClientStore.load(context))
                check(saved.pendingRequestId == null && saved.refreshToken == "restart-synthetic-next")
                check(saved.profile.getString("profile_id") == "restart-synthetic-owner")
            } finally {
                SecureClientStore.clear(context); ClientSessionCoordinator.requireLogin(context, false)
                ClientSessionCoordinator.forgetAccess(); prefs.edit().clear().commit()
            }
        }
    }

    fun run() = synchronized(ClientSessionCoordinator.lock) {
        val context = instrumentation.targetContext
        check(BuildConfig.DEBUG && context.packageName.endsWith(".debug"))
        check(SecureClientStore.load(context) == null)
        val original = SavedClient("https://portal.example", "test-source", JSONObject()
            .put("profile_id", "session-test-owner").put("display_name", "Synthetic"))
        var calls = 0
        var timeout = false
        var expired = false
        var auth = false
        var missingEndpoint = false
        val seen = mutableListOf<Pair<String, String>>()
        val client = object : DiagnosticClient {
            override fun refresh(refreshToken: String, requestId: String): JSONObject {
                calls++
                val disk = checkNotNull(SecureClientStore.load(context))
                check(disk.refreshToken == refreshToken && disk.pendingRequestId == requestId)
                check(requestId.matches(Regex("[a-f0-9]{32}")))
                seen.add(refreshToken to requestId)
                if (timeout) throw IOException("Synthetic dropped response")
                if (auth) throw ClientApiException(401, "AUTH_REQUIRED")
                if (missingEndpoint) throw ClientApiException(503, "BACKEND_UPDATE_REQUIRED")
                return JSONObject().put("refresh_token", "$refreshToken-next").put("access_token", "test-access-$refreshToken")
                    .put("refresh_request_id", requestId).put("expires_in", if (expired && refreshToken == original.refreshToken) 0 else 900)
            }
            override fun diagnosticIncident(accessToken: String, report: JSONObject) = JSONObject()
            override fun diagnosticRecovery(accessToken: String, incidentId: String, report: JSONObject) = JSONObject()
        }
        fun fails(action: () -> Unit) { check(runCatching { action() }.isFailure) }
        fun reset() { SecureClientStore.save(context, original); ClientSessionCoordinator.forgetAccess(); seen.clear(); calls = 0 }
        try {
            val theme = AppPreferences.theme(context)
            val language = AppPreferences.language(context)
            reset()
            // Этот тестовый поток держит operation lock; UI status-read обязан завершиться.
            instrumentation.runOnMainSync {
                val start = android.os.SystemClock.elapsedRealtime()
                check(!ClientSessionCoordinator.requiresLogin(context))
                check(android.os.SystemClock.elapsedRealtime() - start < 500)
            }
            check(SecureClientStore.load(context)!!.pendingRequestId == null)
            fails { ClientSessionCoordinator.access(context, client) { _, _ -> throw IOException("Synthetic pending write failure") } }
            check(calls == 0 && SecureClientStore.load(context)!!.refreshToken == original.refreshToken)
            timeout = true
            fails { ClientSessionCoordinator.access(context, client) }
            val pending = checkNotNull(SecureClientStore.load(context)!!.pendingRequestId)
            check(!ClientSessionCoordinator.requiresLogin(context))
            // Эмуляция потери process memory: состояние операции читается снова с диска.
            ClientSessionCoordinator.forgetAccess(); timeout = false
            ClientSessionCoordinator.access(context, client)
            check(seen[0] == seen[1] && seen[1].second == pending)
            val count = calls
            ClientSessionCoordinator.access(context, client)
            check(calls == count) { "Access must be reused only from memory" }
            reset()
            var writes = 0
            fails { ClientSessionCoordinator.access(context, client) { target, value ->
                writes++
                if (writes == 2) throw IOException("Synthetic successor commit failure")
                SecureClientStore.save(target, value)
            } }
            check(SecureClientStore.load(context)!!.pendingRequestId != null)
            ClientSessionCoordinator.forgetAccess()
            ClientSessionCoordinator.access(context, client)
            check(seen[0] == seen[1])
            reset(); expired = true
            ClientSessionCoordinator.access(context, client)
            check(calls == 2 && seen[1].first == "test-source-next" && seen[0].second != seen[1].second)
            expired = false; reset(); missingEndpoint = true
            fails { ClientSessionCoordinator.access(context, client) }
            check(!ClientSessionCoordinator.requiresLogin(context) && SecureClientStore.load(context)!!.pendingRequestId != null)
            missingEndpoint = false; reset(); auth = true
            fails { ClientSessionCoordinator.access(context, client) }
            check(ClientSessionCoordinator.requiresLogin(context))
            check(SecureClientStore.load(context)!!.profile.toString() == original.profile.toString())
            val authCalls = calls
            fails { ClientSessionCoordinator.access(context, client) }
            check(calls == authCalls)
            auth = false; reset()
            context.getSharedPreferences("app_settings", 0).edit().putBoolean("client_refresh_uncertain", true).commit()
            fails { ClientSessionCoordinator.access(context, client) }
            check(calls == 0 && SecureClientStore.load(context)!!.profile.toString() == original.profile.toString())
            ClientSessionCoordinator.requireLogin(context, false)
            check(AppPreferences.theme(context) == theme && AppPreferences.language(context) == language)
            var fetches = 0
            var validations = 0
            val known = original.copy(username = "alice")
            fun select(previous: SavedClient, username: String, candidate: JSONObject, portal: String = original.portalUrl) =
                ClientSessionCoordinator.loginProfile(previous, portal, username, { fetches++; candidate }, { validations++ })
            check(select(known, "alice", JSONObject()) === original.profile)
            check(fetches == 0 && validations == 0)
            val changedSame = JSONObject(original.profile.toString()).put("display_name", "New server label")
            check(select(original, "alice", changedSame) === original.profile)
            check(fetches == 1 && validations == 0)
            val foreign = JSONObject().put("profile_id", "foreign-owner")
            check(select(original, "bob", foreign) === foreign && validations == 1)
            check(select(known, "alice", changedSame, "https://other.example") === changedSame && validations == 2)
            fails { ClientSessionCoordinator.loginProfile(original, original.portalUrl, "alice", { throw IOException("Synthetic identity unavailable") }, {}) }
            check(SecureClientStore.load(context)!!.profile.toString() == original.profile.toString())
        } finally {
            SecureClientStore.clear(context); ClientSessionCoordinator.requireLogin(context, false); ClientSessionCoordinator.forgetAccess()
        }
    }
}
