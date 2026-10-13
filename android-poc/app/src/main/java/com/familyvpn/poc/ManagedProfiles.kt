package com.familyvpn.poc

import org.json.JSONArray
import org.json.JSONObject

internal data class ProfileSetResponse(val value: JSONObject, val legacy: Boolean = false)
internal class ConnectionUnavailable : IllegalStateException("CONNECTION_UNAVAILABLE")
internal class ConnectionDisabled : IllegalStateException("CONNECTION_DISABLED")

/** Local cache is separate from authoritative status; disabled never uses cache. */
internal object ManagedProfiles {
    fun restoreSession(previous: SavedClient?, portal: String, username: String, refresh: String,
                       error: Exception): SavedClient? {
        val denied = error is ClientApiException && error.code == "VPN_ACCESS_DENIED"
        val temporary = error is java.io.IOException || (error is ClientApiException && error.status >= 500)
        if (previous?.portalUrl != portal || previous.username != username || (!denied && !temporary)) return null
        return previous.copy(refreshToken = refresh, pendingRequestId = null, authRequired = false,
                            accessDenied = previous.accessDenied || denied)
    }

    fun fetch(request: (String) -> JSONObject): ProfileSetResponse = try {
        ProfileSetResponse(request("/profiles"))
    } catch (error: ClientApiException) {
        if (error.status != 404 && error.status != 405) throw error
        ProfileSetResponse(legacy(request("/profile")), legacy = true)
    }

    fun legacy(profile: JSONObject) = JSONObject().put("schema_version", 1)
        .put("profile_set_id", profile.getString("profile_id")).put("default_connection_id", "primary")
        .put("connections", JSONArray().put(JSONObject().put("connection_id", "primary")
            .put("node_id", profile.getString("server_id")).put("display_name", "Primary")
            .put("status", "available").put("profile", profile)))

    fun entries(saved: SavedClient): List<JSONObject> {
        val array = saved.profileSet?.getJSONArray("connections") ?: JSONArray().put(JSONObject()
            .put("connection_id", "primary").put("node_id", saved.profile.optString("server_id", "primary"))
            .put("status", "available").put("profile", saved.profile))
        return (0 until array.length()).map { array.getJSONObject(it) }
    }

    fun owner(saved: SavedClient) = saved.portalUrl + "|" +
        (saved.profileSet?.getString("profile_set_id") ?: saved.profile.optString("profile_id"))

    fun merge(previous: SavedClient?, response: ProfileSetResponse, portal: String,
              refresh: String, username: String?): SavedClient {
        val raw = response.value
        require(raw.opt("schema_version") == 1 && raw.getString("default_connection_id") == "primary")
        val id = raw.getString("profile_set_id")
        require(id.isNotBlank())
        val same = previous != null && owner(previous) == "$portal|$id"
        val old = if (same) entries(checkNotNull(previous)).associateBy { it.getString("connection_id") } else emptyMap()
        val source = raw.getJSONArray("connections")
        require(source.length() in 1..2)
        val result = JSONArray()
        val roles = mutableSetOf<String>()
        val profileIds = mutableSetOf<String>()
        for (index in 0 until source.length()) {
            val entry = source.getJSONObject(index)
            val role = entry.getString("connection_id")
            val status = entry.getString("status")
            require(role in setOf("primary", "reserve") && roles.add(role))
            require(index != 0 || role == "primary")
            require(status in setOf("available", "disabled", "unavailable"))
            require(entry.getString("node_id") == "primary")
            val profile = entry.optJSONObject("profile")
            require((status == "available") == (profile != null))
            if (profile != null) {
                require(profile.opt("schema_version") == 1)
                val expiry = profile.opt("expires_at_ms")
                require((expiry is Int || expiry is Long) && (expiry as Number).toLong() >= 0)
                require(profile.getString("server_id") == entry.getString("node_id"))
                require(profile.getString("profile_id").isNotBlank())
                require(profileIds.add(profile.getString("profile_id")))
                require(role != "primary" || profile.getString("profile_id") == id)
                require(role != "reserve" || profile.getString("profile_id") != id)
                ClientProfile.buildConfig(profile)
            }
            val copy = JSONObject(entry.toString())
            val cached = profile ?: if (status == "unavailable") cached(old[role]) else null
            if (cached != null) copy.put("cached_profile", JSONObject(cached.toString()))
            result.put(copy)
        }
        // A legacy or accidentally incomplete catalog is not evidence of reserve revocation.
        old["reserve"]?.takeIf { "reserve" !in roles }?.let { reserve ->
            val copy = JSONObject(reserve.toString()).put("profile", JSONObject.NULL)
            copy.put("status", if (reserve.getString("status") == "disabled") "disabled" else "unavailable")
            result.put(copy)
        }
        val set = JSONObject().put("schema_version", 1).put("profile_set_id", id)
            .put("default_connection_id", "primary").put("connections", result)
            .put("connection_diagnostics", !response.legacy)
        val primary = result.getJSONObject(0).optJSONObject("profile") ?: old["primary"]?.let(::cached)
            ?: previous?.takeIf { same }?.profile
            ?: JSONObject().put("profile_id", id).put("display_name", username.orEmpty())
        return SavedClient(portal, refresh, primary,
            pendingRequestId = if (same) previous?.pendingRequestId else null,
            authRequired = if (same) previous?.authRequired ?: false else false,
            username = username, profileSet = set,
            selectedConnectionId = if (same) previous?.selectedConnectionId ?: "primary" else "primary")
    }

    private fun cached(entry: JSONObject?) = entry?.optJSONObject("profile") ?: entry?.optJSONObject("cached_profile")

    fun profile(saved: SavedClient, role: String = saved.selectedConnectionId, now: Long = System.currentTimeMillis()): JSONObject {
        if (saved.accessDenied) throw ConnectionDisabled()
        val entry = entries(saved).firstOrNull { it.getString("connection_id") == role } ?: throw ConnectionUnavailable()
        if (entry.getString("status") == "disabled") throw ConnectionDisabled()
        val profile = cached(entry) ?: throw ConnectionUnavailable()
        val expiry = profile.optLong("expires_at_ms", 0)
        if (expiry > 0 && expiry <= now) throw ConnectionDisabled()
        return JSONObject(profile.toString())
    }

    fun select(saved: SavedClient, role: String): SavedClient {
        require(role in setOf("primary", "reserve") && entries(saved).any { it.getString("connection_id") == role })
        return saved.copy(selectedConnectionId = role)
    }
}
