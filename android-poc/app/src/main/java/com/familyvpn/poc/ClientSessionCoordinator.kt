package com.familyvpn.poc

import android.content.Context
import android.os.SystemClock
import org.json.JSONObject
import java.security.SecureRandom

/** Единственный владелец ротации: durable pending раньше любого запроса. */
internal object ClientSessionCoordinator {
    val lock = Any()
    private var cachedAccess: String? = null
    private var cachedRefresh: String? = null
    private var cachedOwner: String? = null
    private var validUntil = 0L

    // UI читает только короткий storage lock, никогда не ждёт сетевую операцию.
    fun requiresLogin(context: Context): Boolean = SecureClientStore.load(context)?.authRequired == true ||
        context.getSharedPreferences("app_settings", 0).getBoolean("client_refresh_uncertain", false)

    fun requireLogin(context: Context, value: Boolean) = synchronized(lock) {
        if (SecureClientStore.load(context) != null) SecureClientStore.update(context) { it.copy(authRequired = value) }
        check(context.getSharedPreferences("app_settings", 0).edit()
            .putBoolean("client_refresh_uncertain", false).commit())
        if (value) forgetAccess()
    }

    fun forgetAccess() = synchronized(lock) {
        cachedAccess = null; cachedRefresh = null; cachedOwner = null; validUntil = 0
    }

    fun loginProfile(
        previous: SavedClient?, portalUrl: String, username: String,
        fetch: () -> JSONObject, validate: (JSONObject) -> Unit,
    ): JSONObject {
        if (previous?.portalUrl == portalUrl && previous.username == username) return previous.profile
        val candidate = fetch()
        val previousId = previous?.profile?.optString("profile_id").orEmpty()
        if (previous?.portalUrl == portalUrl && previousId.isNotEmpty() &&
            previousId == candidate.optString("profile_id")) return previous.profile
        validate(candidate)
        return candidate
    }

    fun access(
        context: Context, api: DiagnosticClient,
        persist: (Context, SavedClient) -> Unit = SecureClientStore::save,
    ): String = synchronized(lock) {
        var saved = SecureClientStore.load(context) ?: throw ClientApiException(401, "AUTH_REQUIRED")
        if (requiresLogin(context)) throw ClientApiException(401, "AUTH_REQUIRED")
        if (saved.pendingRequestId == null && cachedRefresh == saved.refreshToken &&
            cachedOwner == DiagnosticRepository.owner(saved) && SystemClock.elapsedRealtime() < validUntil) {
            return@synchronized checkNotNull(cachedAccess)
        }
        forgetAccess()
        // Replay может вернуть уже истёкший access: сначала фиксируем successor, затем ротируем.
        repeat(2) {
            val id = saved.pendingRequestId ?: ByteArray(16).also { SecureRandom().nextBytes(it) }
                .joinToString("") { "%02x".format(it.toInt() and 255) }
            if (saved.pendingRequestId == null) {
                saved = SecureClientStore.update(context, persist) { current ->
                    check(DiagnosticRepository.owner(current) == DiagnosticRepository.owner(saved) && current.refreshToken == saved.refreshToken)
                    current.copy(pendingRequestId = id)
                }
            }
            val tokens = try { api.refresh(saved.refreshToken, id) } catch (error: ClientApiException) {
                if (error.code == "AUTH_REQUIRED") requireLogin(context, true)
                throw error
            }
            if (tokens.optString("refresh_request_id") != id) {
                requireLogin(context, true)
                throw ClientApiException(401, "AUTH_REQUIRED")
            }
            val refresh = tokens.getString("refresh_token")
            val access = tokens.getString("access_token")
            val ttl = tokens.getLong("expires_in")
            require(ttl in 0..900 && refresh.isNotEmpty() && access.isNotEmpty())
            saved = SecureClientStore.update(context, persist) { current ->
                check(DiagnosticRepository.owner(current) == DiagnosticRepository.owner(saved) && current.refreshToken == saved.refreshToken)
                current.copy(refreshToken = refresh, pendingRequestId = null)
            }
            if (ttl > 0) {
                cachedAccess = access; cachedRefresh = refresh; cachedOwner = DiagnosticRepository.owner(saved)
                validUntil = SystemClock.elapsedRealtime() + (ttl * 1000 - 5_000).coerceAtLeast(0)
                return@synchronized access
            }
        }
        throw java.io.IOException("Access expired during refresh")
    }

    fun <T> authorized(context: Context, api: DiagnosticClient, action: (String) -> T): T = synchronized(lock) {
        try { action(access(context, api)) } catch (error: ClientApiException) {
            if (error.code != "AUTH_REQUIRED" || requiresLogin(context)) throw error
            forgetAccess()
            try { action(access(context, api)) } catch (retry: ClientApiException) {
                if (retry.code == "AUTH_REQUIRED") requireLogin(context, true)
                throw retry
            }
        }
    }
}
