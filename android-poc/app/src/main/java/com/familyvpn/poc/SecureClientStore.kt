package com.familyvpn.poc

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import org.json.JSONObject
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal data class SavedClient(
    val portalUrl: String,
    val refreshToken: String,
    val profile: JSONObject,
    val pendingRequestId: String? = null,
    val authRequired: Boolean = false,
    val username: String? = null,
    val profileSet: JSONObject? = null,
    val selectedConnectionId: String = "primary",
    val accessDenied: Boolean = false,
)

internal object SecureClientStore {
    private const val KEY_ALIAS = "family_vpn_client_v1"
    private const val FILE_NAME = "client-state.bin"

    @Synchronized fun load(context: Context): SavedClient? {
        val file = File(context.filesDir, FILE_NAME)
        if (!file.isFile && !File(context.filesDir, "$FILE_NAME.bak").isFile) return null
        val bytes = AtomicFile(file).readFully()
        require(bytes.size > 13) { "Invalid saved profile" }
        val iv = bytes.copyOfRange(0, 12)
        val encrypted = bytes.copyOfRange(12, bytes.size)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, iv))
        val data = JSONObject(cipher.doFinal(encrypted).toString(Charsets.UTF_8))
        return SavedClient(
            portalUrl = data.getString("portal_url"),
            refreshToken = data.getString("refresh_token"),
            profile = data.getJSONObject("profile"),
            pendingRequestId = data.optString("pending_request_id").takeIf { it.isNotEmpty() },
            authRequired = data.optBoolean("auth_required"),
            username = data.optString("username").takeIf { it.isNotEmpty() },
            profileSet = data.optJSONObject("profile_set"),
            selectedConnectionId = data.optString("selected_connection_id", "primary"),
            accessDenied = data.optBoolean("access_denied"),
        )
    }

    @Synchronized fun save(context: Context, value: SavedClient) {
        val data = JSONObject()
            .put("portal_url", value.portalUrl)
            .put("refresh_token", value.refreshToken)
            .put("profile", value.profile)
            .put("pending_request_id", value.pendingRequestId)
            .put("auth_required", value.authRequired)
            .put("username", value.username)
            .put("profile_set", value.profileSet)
            .put("selected_connection_id", value.selectedConnectionId)
            .put("access_denied", value.accessDenied)
            .toString().toByteArray(Charsets.UTF_8)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        val encrypted = cipher.iv + cipher.doFinal(data)
        val file = AtomicFile(File(context.filesDir, FILE_NAME))
        val stream = file.startWrite()
        try {
            stream.write(encrypted)
            stream.fd.sync()
            file.finishWrite(stream)
        } catch (error: Exception) {
            file.failWrite(stream)
            throw error
        }
        // AtomicFile может лишь залогировать ошибку rename: проверяем завершённый commit.
        check(file.readFully().contentEquals(encrypted)) { "Saved client commit failed" }
    }

    @Synchronized fun clear(context: Context) {
        AtomicFile(File(context.filesDir, FILE_NAME)).delete()
    }

    @Synchronized fun update(context: Context,
        persist: (Context, SavedClient) -> Unit = ::save,
        transform: (SavedClient) -> SavedClient): SavedClient {
        val value = transform(checkNotNull(load(context)))
        persist(context, value)
        return value
    }

    @Synchronized
    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(KEY_ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build(),
        )
        return generator.generateKey()
    }
}
