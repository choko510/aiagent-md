package com.aiagent.spaces

import android.content.Context
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.security.keystore.StrongBoxUnavailableException
import java.io.File
import java.nio.charset.StandardCharsets
import java.security.KeyStore
import java.security.MessageDigest
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Origin-bound session credential bundle persisted exclusively in Android Keystore (AES-256-GCM).
 */
data class StoredSessionCredentials(
    val origin: String,
    val bearerToken: String?,
    val sessionCookie: String?,
    val csrfToken: String?
)

/**
 * Android Keystore (AES-256-GCM) encrypted secret store for session tokens and credentials.
 *
 * Plaintext SharedPreferences are strictly forbidden. Ciphertext blobs are stored under
 * `context.noBackupFilesDir` (excluded from cloud backup, paired with `android:allowBackup="false"`).
 * Credentials are strictly bound to a single normalized backend origin; switching origins purges
 * all previous credentials fail-closed.
 */
class KeystoreSecretStore(
    context: Context,
    private val keyAlias: String = DEFAULT_KEY_ALIAS
) {
    private val storageDir: File = File(context.noBackupFilesDir, "aiagent_keystore_secrets").apply {
        if (!exists()) {
            mkdirs()
        }
    }

    @Synchronized
    fun putSecret(key: String, plaintext: String) {
        validateKey(key)
        val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateSecretKey())
        val iv = cipher.iv
        require(iv.size == GCM_IV_LENGTH_BYTES) { "Unexpected GCM IV length: ${iv.size}" }
        val ciphertext = cipher.doFinal(plaintext.toByteArray(StandardCharsets.UTF_8))

        val blob = ByteArray(iv.size + ciphertext.size)
        System.arraycopy(iv, 0, blob, 0, iv.size)
        System.arraycopy(ciphertext, 0, blob, iv.size, ciphertext.size)
        fileForKey(key).writeBytes(blob)
    }

    @Synchronized
    fun getSecret(key: String): String? {
        validateKey(key)
        val file = fileForKey(key)
        if (!file.exists()) {
            return null
        }
        val blob = file.readBytes()
        if (blob.size <= GCM_IV_LENGTH_BYTES) {
            return null
        }
        val iv = blob.copyOfRange(0, GCM_IV_LENGTH_BYTES)
        val ciphertext = blob.copyOfRange(GCM_IV_LENGTH_BYTES, blob.size)

        val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
        val spec = GCMParameterSpec(GCM_TAG_LENGTH_BITS, iv)
        cipher.init(Cipher.DECRYPT_MODE, getOrCreateSecretKey(), spec)
        val plainBytes = cipher.doFinal(ciphertext)
        return try {
            String(plainBytes, StandardCharsets.UTF_8)
        } finally {
            plainBytes.fill(0)
        }
    }

    @Synchronized
    fun deleteSecret(key: String) {
        validateKey(key)
        val file = fileForKey(key)
        if (file.exists()) {
            file.delete()
        }
    }

    @Synchronized
    fun purgeAll() {
        storageDir.listFiles()?.forEach { it.delete() }
    }

    /**
     * Persists server-verified credentials strictly scoped to [normalizedOrigin].
     * Preserves credentials stored for other origins/profiles so multi-server switching
     * does not wipe saved sessions; only explicit remove/logout purges an origin.
     */
    @Synchronized
    fun saveVerifiedSession(
        normalizedOrigin: String,
        bearerToken: String?,
        sessionCookie: String? = null,
        csrfToken: String? = null
    ) {
        val originHash = originDigest(normalizedOrigin)
        putSecret(KEY_ACTIVE_ORIGIN, normalizedOrigin)
        putSecret(KEY_ACTIVE_ORIGIN_HASH, originHash)
        if (!bearerToken.isNullOrBlank()) {
            putSecret(scopedKey(originHash, "bearer"), bearerToken)
        } else {
            deleteSecret(scopedKey(originHash, "bearer"))
        }
        if (!sessionCookie.isNullOrBlank()) {
            putSecret(scopedKey(originHash, "cookie"), sessionCookie)
        } else {
            deleteSecret(scopedKey(originHash, "cookie"))
        }
        if (!csrfToken.isNullOrBlank()) {
            putSecret(scopedKey(originHash, "csrf"), csrfToken)
        } else {
            deleteSecret(scopedKey(originHash, "csrf"))
        }
    }

    /**
     * Loads credentials strictly bound to a specific [normalizedOrigin] without disturbing other origins.
     */
    @Synchronized
    fun loadVerifiedSessionForOrigin(normalizedOrigin: String): StoredSessionCredentials? {
        val origin = normalizedOrigin.trim()
        if (origin.isEmpty()) {
            return null
        }
        val originHash = originDigest(origin)
        val bearer = runCatching { getSecret(scopedKey(originHash, "bearer")) }.getOrNull()
        val cookie = runCatching { getSecret(scopedKey(originHash, "cookie")) }.getOrNull()
        val csrf = runCatching { getSecret(scopedKey(originHash, "csrf")) }.getOrNull()
        if (bearer.isNullOrBlank() && cookie.isNullOrBlank()) {
            return null
        }
        return StoredSessionCredentials(
            origin = origin,
            bearerToken = bearer,
            sessionCookie = cookie,
            csrfToken = csrf
        )
    }

    /**
     * Removes credentials for a single [normalizedOrigin] (used on explicit profile removal or logout).
     */
    @Synchronized
    fun clearOriginCredentials(normalizedOrigin: String) {
        val origin = normalizedOrigin.trim()
        if (origin.isEmpty()) return
        val originHash = originDigest(origin)
        deleteSecret(scopedKey(originHash, "bearer"))
        deleteSecret(scopedKey(originHash, "cookie"))
        deleteSecret(scopedKey(originHash, "csrf"))
        if (getSavedOrigin() == origin) {
            deleteSecret(KEY_ACTIVE_ORIGIN)
            deleteSecret(KEY_ACTIVE_ORIGIN_HASH)
        }
    }

    /**
     * Loads credentials bound to the currently stored origin.
     * Returns null if origin metadata is absent or integrity hash mismatches.
     */
    @Synchronized
    fun loadVerifiedSession(): StoredSessionCredentials? {
        val origin = runCatching { getSecret(KEY_ACTIVE_ORIGIN) }.getOrNull()?.trim()
        if (origin.isNullOrEmpty()) {
            return null
        }
        val expectedHash = originDigest(origin)
        val storedHash = runCatching { getSecret(KEY_ACTIVE_ORIGIN_HASH) }.getOrNull()
        if (storedHash != expectedHash) {
            purgeAll()
            return null
        }
        val bearer = runCatching { getSecret(scopedKey(expectedHash, "bearer")) }.getOrNull()
        val cookie = runCatching { getSecret(scopedKey(expectedHash, "cookie")) }.getOrNull()
        val csrf = runCatching { getSecret(scopedKey(expectedHash, "csrf")) }.getOrNull()
        if (bearer.isNullOrBlank() && cookie.isNullOrBlank()) {
            return null
        }
        return StoredSessionCredentials(
            origin = origin,
            bearerToken = bearer,
            sessionCookie = cookie,
            csrfToken = csrf
        )
    }

    /**
     * Returns only the last configured backend origin (for pre-filling the native login form).
     */
    @Synchronized
    fun getSavedOrigin(): String? {
        return runCatching { getSecret(KEY_ACTIVE_ORIGIN) }.getOrNull()?.trim()?.takeIf { it.isNotEmpty() }
    }

    /**
     * Purges all session secrets (used on logout or backend origin change).
     */
    @Synchronized
    fun clearSessionCredentials() {
        purgeAll()
    }

    private fun getOrCreateSecretKey(): SecretKey {
        val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = keyStore.getKey(keyAlias, null) as? SecretKey
        if (existing != null) {
            return existing
        }
        return generateSecretKey(preferStrongBox = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P)
    }

    private fun generateSecretKey(preferStrongBox: Boolean): SecretKey {
        val keyGenerator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val builder = KeyGenParameterSpec.Builder(
            keyAlias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setKeySize(256)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setRandomizedEncryptionRequired(true)

        if (preferStrongBox && Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            builder.setIsStrongBoxBacked(true)
        }

        return try {
            keyGenerator.init(builder.build())
            keyGenerator.generateKey()
        } catch (ex: StrongBoxUnavailableException) {
            if (preferStrongBox) {
                generateSecretKey(preferStrongBox = false)
            } else {
                throw ex
            }
        }
    }

    private fun validateKey(key: String) {
        require(key.isNotEmpty() && key.length <= 128) { "Invalid secret key length" }
        require(key.all { it.isLetterOrDigit() || it in setOf('.', '-', '_', ':') }) {
            "Invalid characters in secret key"
        }
    }

    private fun originDigest(origin: String): String {
        return MessageDigest.getInstance("SHA-256")
            .digest(origin.toByteArray(StandardCharsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
            .take(32)
    }

    private fun scopedKey(originHash: String, suffix: String): String {
        return "aiagent.origin.$originHash.$suffix"
    }

    private fun fileForKey(key: String): File {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(key.toByteArray(StandardCharsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
        return File(storageDir, "$digest.enc")
    }

    companion object {
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val DEFAULT_KEY_ALIAS = "aiagent.android.keystore.session"
        private const val AES_GCM_TRANSFORMATION = "AES/GCM/NoPadding"
        private const val GCM_IV_LENGTH_BYTES = 12
        private const val GCM_TAG_LENGTH_BITS = 128

        private const val KEY_ACTIVE_ORIGIN = "aiagent.backend.origin"
        private const val KEY_ACTIVE_ORIGIN_HASH = "aiagent.backend.origin_hash"
    }
}
