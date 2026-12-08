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

/**
 * Thin Android OS host bridging WebViewAssetLoader, Edge-to-Edge WindowInsets,
 * predictive back gestures, SAF document picker, Gboard Japanese IME, and
 * Activity lifecycle hooks into the shared Rust core (`RustBridge`).
 *
 * Zero business logic and zero external React site wrapping.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var secretStore: KeystoreSecretStore
    private lateinit var assetLoader: WebViewAssetLoader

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
        if (sessionHandle != 0L) {
            hasBackgroundedOnce = true
            // Disconnects SSE/Observe WS and immediately zeroizes/wipes Observe frames in Rust.
            RustBridge.nativeOnLifecycleBackground(sessionHandle)
            refreshRustDom()
        }
    }

    override fun onResume() {
        super.onResume()
        if (sessionHandle != 0L && hasBackgroundedOnce) {
            // Requires session re-authorization before SSE/Observe streams can reconnect.
            RustBridge.nativeOnLifecycleResume(sessionHandle)
            refreshRustDom()
        }
    }

    override fun onDestroy() {
        pendingWebFileCallback?.onReceiveValue(null)
        pendingWebFileCallback = null
        if (sessionHandle != 0L) {
            RustBridge.nativeDestroySession(sessionHandle)
            sessionHandle = 0L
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
        RustBridge.nativeDispatchJson(sessionHandle, payload)
        refreshRustDom()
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
            // Reject privileged auth/reauth/observe-override actions from WebView JS (must be native Keystore-verified).
            val lower = actionJson.lowercase()
            if (lower.contains("reauthorize_session") || lower.contains("authenticate_session") || lower.contains("enable_observe")) {
                return """{"ok":false,"error":"privileged_action_denied_from_webview"}"""
            }
            return RustBridge.nativeDispatchJson(sessionHandle, actionJson)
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
    }
}
