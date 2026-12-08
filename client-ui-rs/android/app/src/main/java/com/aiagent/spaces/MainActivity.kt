package com.aiagent.spaces

import android.annotation.SuppressLint
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.view.View
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewAssetLoader
import org.json.JSONObject
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Thin Android OS host bridging WebViewAssetLoader, Edge-to-Edge WindowInsets,
 * predictive back gestures, SAF document picker, Gboard Japanese IME, Keystore
 * server-verified session auth (off main thread), and Activity lifecycle hooks
 * into the shared Rust core (`RustBridge`).
 *
 * Zero business logic, zero main-thread network I/O, and zero external React site wrapping.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var secretStore: KeystoreSecretStore
    private lateinit var assetLoader: WebViewAssetLoader

    private val workerExecutor: ExecutorService = Executors.newSingleThreadExecutor()
    private val pollExecutor: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor()
    private var pollFuture: ScheduledFuture<*>? = null

    @Volatile
    private var sessionHandle: Long = 0L
    private var hasBackgroundedOnce: Boolean = false
    private var pendingWebFileCallback: ValueCallback<Array<Uri>>? = null

    private val openDocumentLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri: Uri? ->
        val webCallback = pendingWebFileCallback
        pendingWebFileCallback = null
        if (webCallback != null) {
            webCallback.onReceiveValue(if (uri != null) arrayOf(uri) else emptyArray())
        }
        if (uri != null && sessionHandle != 0L) {
            notifyRustAttachmentPicked(uri)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)

        secretStore = KeystoreSecretStore(applicationContext)
        sessionHandle = RustBridge.nativeCreateSession()

        assetLoader = WebViewAssetLoader.Builder()
            .setDomain(ASSET_DOMAIN)
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        webView = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = false
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.setSupportMultipleWindows(false)
            settings.mixedContentMode = android.webkit.WebSettings.MIXED_CONTENT_NEVER_ALLOW

            // Preserve native Gboard Japanese IME InputConnection & composition events.
            isFocusable = true
            isFocusableInTouchMode = true

            addJavascriptInterface(WebAppBridge(), "AiAgentBridge")

            webViewClient = object : WebViewClient() {
                override fun shouldInterceptRequest(
                    view: WebView,
                    request: WebResourceRequest
                ): WebResourceResponse? {
                    return assetLoader.shouldInterceptRequest(request.url)
                }

                override fun shouldOverrideUrlLoading(
                    view: WebView,
                    request: WebResourceRequest
                ): Boolean {
                    val uri = request.url
                    val isLocalBundledAsset = uri.scheme == "https" &&
                        uri.host == ASSET_DOMAIN &&
                        (uri.path?.startsWith("/assets/") == true)
                    // Fail closed: reject all arbitrary external URL navigations inside WebView.
                    return !isLocalBundledAsset
                }
            }

            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    webView: WebView?,
                    filePathCallback: ValueCallback<Array<Uri>>?,
                    fileChooserParams: FileChooserParams?
                ): Boolean {
                    pendingWebFileCallback?.onReceiveValue(null)
                    pendingWebFileCallback = filePathCallback
                    val mimeTypes = fileChooserParams?.acceptTypes
                        ?.filter { it.isNotBlank() }
                        ?.toTypedArray()
                        ?.takeIf { it.isNotEmpty() }
                        ?: arrayOf("*/*")
                    openDocumentLauncher.launch(mimeTypes)
                    return true
                }
            }
        }

        setContentView(webView)
        applyEdgeToEdgeInsets(webView)
        registerBackGestureHandler()

        webView.loadUrl(LOCAL_SHELL_URL)

        // Verify stored Keystore credentials against the real backend on a background thread.
        verifyStoredSessionInBackground()
        startEventPolling()
    }

    private fun verifyStoredSessionInBackground() {
        val handle = sessionHandle
        if (handle == 0L) return

        workerExecutor.execute {
            val savedOrigin = runCatching { secretStore.getSecret(KEY_BACKEND_ORIGIN) }.getOrNull()
            if (!savedOrigin.isNullOrBlank()) {
                val originPayload = JSONObject()
                    .put("type", "set_backend_origin")
                    .put("origin_url", savedOrigin)
                    .toString()
                RustBridge.nativeDispatchJson(handle, originPayload)
            }

            val bearerToken = runCatching { secretStore.getSecret(KEY_BEARER_TOKEN) }.getOrNull()
            val sessionCookie = runCatching { secretStore.getSecret(KEY_SESSION_COOKIE) }.getOrNull()
            val csrfToken = runCatching { secretStore.getSecret(KEY_CSRF_TOKEN) }.getOrNull()

            if (bearerToken.isNullOrBlank() && sessionCookie.isNullOrBlank()) {
                refreshRustDom()
                return@execute
            }

            val verifyPayload = JSONObject()
                .put("type", "verify_session_with_server")
                .apply {
                    if (!bearerToken.isNullOrBlank()) put("bearer_token", bearerToken)
                    if (!sessionCookie.isNullOrBlank()) put("session_cookie", sessionCookie)
                    if (!csrfToken.isNullOrBlank()) put("csrf_token", csrfToken)
                }
                .toString()
            RustBridge.nativeDispatchJson(handle, verifyPayload)

            // Wait for real GET /v1/auth/session response on background thread (zero main-thread I/O).
            val deadlineMs = System.currentTimeMillis() + 5_000L
            while (System.currentTimeMillis() < deadlineMs && sessionHandle == handle) {
                val polled = RustBridge.nativePollEventsJson(handle)
                if (polled.contains("session_verified") || polled.contains("session_verification_failed")) {
                    break
                }
                try {
                    Thread.sleep(50L)
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    break
                }
            }
            refreshRustDom()
        }
    }

    private fun startEventPolling() {
        stopEventPolling()
        pollFuture = pollExecutor.scheduleWithFixedDelay(
            {
                val handle = sessionHandle
                if (handle == 0L) return@scheduleWithFixedDelay
                val raw = runCatching { RustBridge.nativePollEventsJson(handle) }.getOrNull()
                    ?: return@scheduleWithFixedDelay
                val count = runCatching { JSONObject(raw).optInt("eventCount", 0) }.getOrDefault(0)
                if (count > 0) {
                    refreshRustDom()
                }
            },
            250L,
            250L,
            TimeUnit.MILLISECONDS
        )
    }

    private fun stopEventPolling() {
        pollFuture?.cancel(false)
        pollFuture = null
    }

    private fun applyEdgeToEdgeInsets(targetView: View) {
        ViewCompat.setOnApplyWindowInsetsListener(targetView) { view, windowInsets ->
            val systemBars = windowInsets.getInsets(WindowInsetsCompat.Type.systemBars())
            val imeInsets = windowInsets.getInsets(WindowInsetsCompat.Type.ime())
            val bottomInset = maxOf(systemBars.bottom, imeInsets.bottom)

            view.setPadding(systemBars.left, systemBars.top, systemBars.right, bottomInset)
            pushSafeAreaInsetsToDom(systemBars.top, bottomInset, imeInsets.bottom)
            windowInsets
        }
    }

    private fun pushSafeAreaInsetsToDom(topPx: Int, bottomPx: Int, imePx: Int) {
        val density = resources.displayMetrics.density.coerceAtLeast(1f)
        val topDp = (topPx / density).toInt()
        val bottomDp = (bottomPx / density).toInt()
        val imeDp = (imePx / density).toInt()
        webView.post {
            webView.evaluateJavascript(
                "window.__v8ApplyInsets && window.__v8ApplyInsets($topDp, $bottomDp, $imeDp);",
                null
            )
        }
    }

    private fun registerBackGestureHandler() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (sessionHandle == 0L) {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                    return
                }
                val raw = RustBridge.nativeDispatchJson(
                    sessionHandle,
                    """{"type":"back_pressed"}"""
                )
                val consumed = runCatching { JSONObject(raw).optBoolean("consumed", false) }
                    .getOrDefault(false)
                if (consumed) {
                    refreshRustDom()
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })
    }

    override fun onStop() {
        super.onStop()
        stopEventPolling()
        if (sessionHandle != 0L) {
            hasBackgroundedOnce = true
            // Cancels real SSE stream via AtomicBool, disconnects Observe WS, and wipes Observe frames in Rust.
            RustBridge.nativeOnLifecycleBackground(sessionHandle)
            refreshRustDom()
        }
    }

    override fun onResume() {
        super.onResume()
        if (sessionHandle != 0L) {
            if (hasBackgroundedOnce) {
                // Sets requires_reauth = true and triggers real server GET /v1/auth/session verification off main thread.
                RustBridge.nativeOnLifecycleResume(sessionHandle)
                refreshRustDom()
                verifyStoredSessionInBackground()
            }
            startEventPolling()
        }
    }

    override fun onDestroy() {
        stopEventPolling()
        workerExecutor.shutdownNow()
        pollExecutor.shutdownNow()
        pendingWebFileCallback?.onReceiveValue(null)
        pendingWebFileCallback = null
        val handle = sessionHandle
        sessionHandle = 0L
        if (handle != 0L) {
            RustBridge.nativeDestroySession(handle)
        }
        webView.destroy()
        super.onDestroy()
    }

    private fun notifyRustAttachmentPicked(uri: Uri) {
        var fileName = "attachment"
        var byteSize = 1L
        val mimeType = contentResolver.getType(uri) ?: "application/octet-stream"
        contentResolver.query(uri, null, null, null, null)?.use { cursor ->
            val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
            val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
            if (cursor.moveToFirst()) {
                if (nameIdx >= 0) {
                    fileName = cursor.getString(nameIdx) ?: fileName
                }
                if (sizeIdx >= 0) {
                    byteSize = cursor.getLong(sizeIdx).coerceAtLeast(1L)
                }
            }
        }
        val payload = JSONObject()
            .put("type", "attach_file_metadata")
            .put("file_name", fileName)
            .put("mime_type", mimeType)
            .put("byte_size", byteSize)
            .toString()
        val handle = sessionHandle
        if (handle != 0L) {
            workerExecutor.execute {
                RustBridge.nativeDispatchJson(handle, payload)
                refreshRustDom()
            }
        }
    }

    private fun refreshRustDom() {
        webView.post {
            webView.evaluateJavascript("window.__v8Refresh && window.__v8Refresh();", null)
        }
    }

    private inner class WebAppBridge {
        @JavascriptInterface
        fun renderShellHtml(): String {
            return if (sessionHandle != 0L) {
                RustBridge.nativeRenderShellHtml(sessionHandle)
            } else {
                ""
            }
        }

        @JavascriptInterface
        fun dispatchJson(actionJson: String): String {
            if (sessionHandle == 0L) {
                return """{"ok":false,"error":"session_not_ready"}"""
            }
            // Reject privileged auth/reauth/observe-override actions from WebView JS (must be native Keystore + server verified).
            val lower = actionJson.lowercase()
            if (
                lower.contains("reauthorize_session") ||
                lower.contains("authenticate_session") ||
                lower.contains("enable_observe") ||
                lower.contains("acknowledge_reauth") ||
                lower.contains("verify_session_with_server")
            ) {
                return """{"ok":false,"error":"privileged_action_denied_from_webview"}"""
            }
            return RustBridge.nativeDispatchJson(sessionHandle, actionJson)
        }

        @JavascriptInterface
        fun pollEventsJson(): String {
            return if (sessionHandle != 0L) {
                RustBridge.nativePollEventsJson(sessionHandle)
            } else {
                """{"ok":false,"error":"session_not_ready"}"""
            }
        }

        @JavascriptInterface
        fun shouldSubmitOnEnter(
            isComposing: Boolean,
            keyCode: Int,
            shiftKey: Boolean,
            nowMs: Long
        ): Boolean {
            return sessionHandle != 0L && RustBridge.nativeShouldSubmitOnEnter(
                sessionHandle,
                isComposing,
                keyCode,
                shiftKey,
                nowMs
            )
        }

        @JavascriptInterface
        fun openDocumentPicker() {
            runOnUiThread {
                openDocumentLauncher.launch(arrayOf("*/*"))
            }
        }

        @JavascriptInterface
        fun validateOrigin(originUrl: String): Boolean {
            return RustBridge.nativeValidateOrigin(originUrl)
        }

        @JavascriptInterface
        fun storeSecret(key: String, value: String): Boolean {
            return runCatching {
                secretStore.putSecret(key, value)
                true
            }.getOrDefault(false)
        }

        @JavascriptInterface
        fun hasSecret(key: String): Boolean {
            return runCatching { secretStore.getSecret(key) != null }.getOrDefault(false)
        }
    }

    companion object {
        private const val ASSET_DOMAIN = "appassets.androidplatform.net"
        private const val LOCAL_SHELL_URL =
            "https://appassets.androidplatform.net/assets/spaces_v8_mobile.html"
        private const val KEY_BACKEND_ORIGIN = "aiagent.backend.origin"
        private const val KEY_BEARER_TOKEN = "aiagent.session.bearer_token"
        private const val KEY_SESSION_COOKIE = "aiagent.session.cookie"
        private const val KEY_CSRF_TOKEN = "aiagent.session.csrf_token"
    }
}
