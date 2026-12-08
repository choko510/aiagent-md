package com.aiagent.spaces

/**
 * Thin JNI declaration surface for `libclient_app_android.so`.
 *
 * All state management, security invariants, background transport workers, DOM rendering,
 * and IME guards live in the shared Rust core (`client-app-android`).
 */
object RustBridge {
    init {
        System.loadLibrary("client_app_android")
    }

    @JvmStatic
    external fun nativeCreateSession(): Long

    @JvmStatic
    external fun nativeDispatchJson(handle: Long, actionJson: String): String

    @JvmStatic
    external fun nativePollEventsJson(handle: Long): String

    @JvmStatic
    external fun nativeRenderShellHtml(handle: Long): String

    @JvmStatic
    external fun nativeOnLifecycleBackground(handle: Long): String

    @JvmStatic
    external fun nativeOnLifecycleResume(handle: Long): String

    @JvmStatic
    external fun nativeDestroySession(handle: Long)

    @JvmStatic
    external fun nativeGetStatusJson(handle: Long): String

    @JvmStatic
    external fun nativeShouldSubmitOnEnter(
        handle: Long,
        isComposing: Boolean,
        keyCode: Int,
        shiftKey: Boolean,
        nowMs: Long
    ): Boolean

    @JvmStatic
    external fun nativeValidateOrigin(originUrl: String): Boolean
}
