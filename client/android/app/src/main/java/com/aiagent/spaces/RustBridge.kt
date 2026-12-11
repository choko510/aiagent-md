package com.aiagent.spaces

/**
 * Thin JNI declaration surface for `libclient_app_android.so`.
 *
 * All state management, security invariants, background transport workers, incremental DOM
 * patching, attachment uploads, and IME guards live in the shared Rust core (`client-app-android`).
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
    external fun nativeDispatchWebViewJson(handle: Long, actionJson: String): String

    @JvmStatic
    external fun nativeLoginWithToken(handle: Long, originUrl: String, token: String): String

    @JvmStatic
    external fun nativeUploadAttachmentFile(
        handle: Long,
        filePath: String,
        fileName: String,
        mimeType: String,
        idempotencyKey: String
    ): String

    @JvmStatic
    external fun nativePollEventsJson(handle: Long): String

    @JvmStatic
    external fun nativeRenderSkeletonHtml(handle: Long): String

    @JvmStatic
    external fun nativeRenderPatchJson(handle: Long): String

    @JvmStatic
    external fun nativeOnLifecycleBackground(handle: Long): String

    @JvmStatic
    external fun nativeOnLifecycleResume(handle: Long): String

    @JvmStatic
    external fun nativeNotifyNetworkChanged(handle: Long): String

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

    @JvmStatic
    external fun nativePollV2Requests(handle: Long): String

    @JvmStatic
    external fun nativeDeliverV2Response(handle: Long, responseJson: String): String

    @JvmStatic
    external fun nativeRecordRenderTelemetry(
        handle: Long,
        extId: String,
        renderMs: Double,
        nowMs: Long,
        isBackground: Boolean,
        isLowPower: Boolean
    ): String

    @JvmStatic
    external fun nativeRecordRenderPhaseTelemetry(
        handle: Long,
        extId: String,
        irOrHtmlMs: Double,
        domApplyMs: Double,
        frameMs: Double,
        nowMs: Long,
        isBackground: Boolean,
        isLowPower: Boolean,
        isOsStall: Boolean
    ): String
}
