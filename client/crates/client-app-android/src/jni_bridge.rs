//! JNI entrypoints exported for `com.aiagent.spaces.RustBridge` (`libclient_app_android.so`).
//!
//! Uses `jni 0.22`'s `EnvUnowned::with_env` boundary so Rust panics are caught safely
//! and never unwind across JNI FFI frames.

use jni::EnvUnowned;
use jni::objects::{JClass, JString};
use jni::sys::{JNI_FALSE, JNI_TRUE, jboolean, jint, jlong};

use crate::{
    create_session, deliver_v2_response_json, destroy_session, dispatch_json,
    dispatch_webview_json, get_status_json, login_with_token_json, on_lifecycle_background,
    on_lifecycle_resume, on_network_changed, poll_events_json, poll_v2_requests_json,
    render_extensions_v2_html, render_patch_json, render_skeleton_html, should_submit_on_enter,
    upload_attachment_file_json, validate_origin_https_only,
};

#[inline]
fn decode_handle(handle: jlong) -> u64 {
    u64::try_from(handle).unwrap_or(0)
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeCreateSession<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
) -> jlong {
    unowned_env
        .with_env(|_env| -> Result<jlong, jni::errors::Error> { Ok(create_session() as jlong) })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeDispatchJson<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    action_json: JString<'caller>,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let payload: String = action_json.try_to_string(env)?;
            let response = dispatch_json(decode_handle(handle), &payload);
            JString::from_str(env, response)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeDispatchWebViewJson<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    action_json: JString<'caller>,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let payload: String = action_json.try_to_string(env)?;
            let response = dispatch_webview_json(decode_handle(handle), &payload);
            JString::from_str(env, response)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeLoginWithToken<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    origin_url: JString<'caller>,
    token: JString<'caller>,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let origin: String = origin_url.try_to_string(env)?;
            let tok: String = token.try_to_string(env)?;
            let response = login_with_token_json(decode_handle(handle), &origin, &tok);
            JString::from_str(env, response)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeUploadAttachmentFile<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    file_path: JString<'caller>,
    file_name: JString<'caller>,
    mime_type: JString<'caller>,
    idempotency_key: JString<'caller>,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let path: String = file_path.try_to_string(env)?;
            let name: String = file_name.try_to_string(env)?;
            let mime: String = mime_type.try_to_string(env)?;
            let idem: String = idempotency_key.try_to_string(env)?;
            let response =
                upload_attachment_file_json(decode_handle(handle), &path, &name, &mime, &idem);
            JString::from_str(env, response)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativePollEventsJson<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let events = poll_events_json(decode_handle(handle));
            JString::from_str(env, events)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeRenderSkeletonHtml<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let html = render_skeleton_html(decode_handle(handle));
            JString::from_str(env, html)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeRenderExtensionsV2Html<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let html = render_extensions_v2_html(decode_handle(handle));
            JString::from_str(env, html)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeRenderPatchJson<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let patch = render_patch_json(decode_handle(handle));
            JString::from_str(env, patch)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeOnLifecycleBackground<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let report = on_lifecycle_background(decode_handle(handle));
            JString::from_str(env, report)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeOnLifecycleResume<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let report = on_lifecycle_resume(decode_handle(handle));
            JString::from_str(env, report)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeDestroySession<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) {
    unowned_env
        .with_env(|_env| -> Result<(), jni::errors::Error> {
            destroy_session(decode_handle(handle));
            Ok(())
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeGetStatusJson<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let status = get_status_json(decode_handle(handle));
            JString::from_str(env, status)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeShouldSubmitOnEnter<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    is_composing: jboolean,
    key_code: jint,
    shift_key: jboolean,
    now_ms: jlong,
) -> jboolean {
    unowned_env
        .with_env(|_env| -> Result<jboolean, jni::errors::Error> {
            let submit = should_submit_on_enter(
                decode_handle(handle),
                is_composing != JNI_FALSE,
                key_code.max(0) as u32,
                shift_key != JNI_FALSE,
                now_ms.max(0) as u64,
            );
            Ok(if submit { JNI_TRUE } else { JNI_FALSE })
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeValidateOrigin<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    origin_url: JString<'caller>,
) -> jboolean {
    unowned_env
        .with_env(|env| -> Result<jboolean, jni::errors::Error> {
            let raw: String = origin_url.try_to_string(env)?;
            Ok(if validate_origin_https_only(&raw).is_ok() {
                JNI_TRUE
            } else {
                JNI_FALSE
            })
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativePollV2Requests<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let queued = poll_v2_requests_json(decode_handle(handle));
            JString::from_str(env, queued)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeDeliverV2Response<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    response_json: JString<'caller>,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let payload: String = response_json.try_to_string(env)?;
            let result = deliver_v2_response_json(decode_handle(handle), &payload);
            JString::from_str(env, result)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeRecordRenderTelemetry<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    ext_id: JString<'caller>,
    render_ms: jni::sys::jdouble,
    now_ms: jlong,
    is_background: jni::sys::jboolean,
    is_low_power: jni::sys::jboolean,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let ext: String = ext_id.try_to_string(env)?;
            let out = crate::record_render_telemetry_json(
                decode_handle(handle),
                &ext,
                render_ms,
                now_ms.max(0) as u64,
                is_background == JNI_TRUE,
                is_low_power == JNI_TRUE,
                false,
            );
            JString::from_str(env, out)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[allow(clippy::too_many_arguments)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeRecordRenderPhaseTelemetry<
    'caller,
>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
    ext_id: JString<'caller>,
    ir_or_html_ms: jni::sys::jdouble,
    dom_apply_ms: jni::sys::jdouble,
    frame_ms: jni::sys::jdouble,
    now_ms: jlong,
    is_background: jni::sys::jboolean,
    is_low_power: jni::sys::jboolean,
    is_os_stall: jni::sys::jboolean,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let ext: String = ext_id.try_to_string(env)?;
            let out = crate::record_render_phase_telemetry_json(
                decode_handle(handle),
                &ext,
                ir_or_html_ms,
                dom_apply_ms,
                frame_ms,
                now_ms.max(0) as u64,
                is_background == JNI_TRUE,
                is_low_power == JNI_TRUE,
                is_os_stall == JNI_TRUE,
            );
            JString::from_str(env, out)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_spaces_RustBridge_nativeNotifyNetworkChanged<'caller>(
    mut unowned_env: EnvUnowned<'caller>,
    _class: JClass<'caller>,
    handle: jlong,
) -> JString<'caller> {
    unowned_env
        .with_env(|env| -> Result<JString<'caller>, jni::errors::Error> {
            let report = on_network_changed(decode_handle(handle));
            JString::from_str(env, report)
        })
        .resolve::<jni::errors::ThrowRuntimeExAndDefault>()
}

#[cfg(test)]
mod tests {
    use super::decode_handle;

    #[test]
    fn decode_handle_is_non_recursive_and_rejects_non_positive() {
        assert_eq!(decode_handle(-1), 0);
        assert_eq!(decode_handle(i64::MIN), 0);
        assert_eq!(decode_handle(0), 0);
        assert_eq!(decode_handle(1), 1);
        assert_eq!(decode_handle(42), 42);
        assert_eq!(decode_handle(i64::MAX), i64::MAX as u64);
    }
}
