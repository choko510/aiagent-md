//! C-FFI entrypoints exposed to Swift/Objective-C via `include/client_app_ios.h`.
//!
//! All returned heap strings MUST be freed with [`aiagent_ios_free_string`].
//! All session pointers MUST be destroyed with [`aiagent_ios_destroy_session`].

use crate::session::IosSession;
use std::ffi::{CStr, CString, c_char};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::ptr;
use std::sync::Mutex;

/// Opaque C-FFI handle to an [`IosSession`].
pub struct AiAgentIosSession {
    inner: Mutex<IosSession>,
}

fn to_c_string_ptr(s: String) -> *mut c_char {
    let sanitized = if s.contains('\0') {
        s.replace('\0', "")
    } else {
        s
    };
    match CString::new(sanitized) {
        Ok(cstr) => cstr.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

fn json_error_ptr(msg: &str) -> *mut c_char {
    let payload = serde_json::json!({
        "ok": false,
        "error": msg,
    });
    to_c_string_ptr(payload.to_string())
}

/// Creates a new iOS session for an HTTPS-only backend `base_url`.
///
/// Returns `NULL` if `base_url` is null, invalid UTF-8, or violates strict HTTPS-only validation.
///
/// # Safety
/// `base_url` must be a valid NUL-terminated UTF-8 C string or `NULL`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_create_session(
    base_url: *const c_char,
) -> *mut AiAgentIosSession {
    if base_url.is_null() {
        return ptr::null_mut();
    }
    let result = catch_unwind(|| {
        // SAFETY: caller guarantees `base_url` is a valid NUL-terminated C string.
        let raw = unsafe { CStr::from_ptr(base_url) };
        let url_str = raw.to_str().ok()?;
        let session = IosSession::new(url_str).ok()?;
        Some(Box::into_raw(Box::new(AiAgentIosSession { inner: Mutex::new(session) })))
    });
    match result {
        Ok(Some(ptr)) => ptr,
        _ => ptr::null_mut(),
    }
}

/// Dispatches a JSON-encoded action into the Rust session and returns a JSON response string.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`], and `action_json`
/// must be a valid NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_dispatch_json(
    session: *mut AiAgentIosSession,
    action_json: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if action_json.is_null() {
        return json_error_ptr("action_json pointer is null");
    }

    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees exclusive access to `session` and valid C string `action_json`.
        let handle = unsafe { &*session };
        let raw = unsafe { CStr::from_ptr(action_json) };
        let Ok(json_str) = raw.to_str() else {
            return json_error_ptr("action_json is not valid UTF-8");
        };
        let response = handle.inner.lock().unwrap_or_else(|e| e.into_inner()).dispatch_json(json_str);
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize response: {err}")),
        }
    }));

    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_dispatch_json"))
}

/// Verifies Keychain-stored credentials against the real backend `GET /v1/auth/session` endpoint
/// on the background transport worker.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`].
/// `bearer_token` and `csrf_token` may be `NULL` or valid NUL-terminated UTF-8 C strings.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_verify_session(
    session: *mut AiAgentIosSession,
    bearer_token: *const c_char,
    csrf_token: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees exclusive access to `session` and valid optional C strings.
        let handle = unsafe { &*session };
        let bearer = if bearer_token.is_null() {
            None
        } else {
            match unsafe { CStr::from_ptr(bearer_token) }.to_str() {
                Ok(s) => Some(s.to_owned()),
                Err(_) => return json_error_ptr("bearer_token is not valid UTF-8"),
            }
        };
        let csrf = if csrf_token.is_null() {
            None
        } else {
            match unsafe { CStr::from_ptr(csrf_token) }.to_str() {
                Ok(s) => Some(s.to_owned()),
                Err(_) => return json_error_ptr("csrf_token is not valid UTF-8"),
            }
        };
        let response = handle.inner.lock().unwrap_or_else(|e| e.into_inner()).verify_session_with_server(bearer, None, csrf);
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize response: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_verify_session"))
}

/// Polls pending asynchronous backend events from the background worker without blocking.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_poll_events_json(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees exclusive access to `session`.
        let handle = unsafe { &*session };
        let response = handle.inner.lock().unwrap_or_else(|e| e.into_inner()).poll_events();
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize poll response: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_poll_events_json"))
}

/// Renders the Rust-authored zero-React shell HTML document for `aiagent-app://`.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_render_shell_html(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return ptr::null_mut();
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid pointer to `AiAgentIosSession`.
        let handle = unsafe { &*session };
        to_c_string_ptr(handle.inner.lock().unwrap_or_else(|e| e.into_inner()).render_shell_html())
    }));
    result.unwrap_or(ptr::null_mut())
}

/// Handles iOS `.background` transition: cancels SSE, disconnects Observe WS, wipes Observe frames,
/// and marks re-authorization required on next resume.
///
/// Returns a JSON lifecycle report that must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_on_background(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees exclusive access to `session`.
        let handle = unsafe { &*session };
        let report = handle.inner.lock().unwrap_or_else(|e| e.into_inner()).on_background();
        match serde_json::to_string(&report) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize lifecycle report: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_on_background"))
}

/// Handles iOS `.active` resume transition: enforces server re-verification before reconnecting
/// SSE or Observe streams.
///
/// Returns a JSON lifecycle report that must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a valid pointer from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_on_resume(session: *mut AiAgentIosSession) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees exclusive access to `session`.
        let handle = unsafe { &*session };
        let report = handle.inner.lock().unwrap_or_else(|e| e.into_inner()).on_resume();
        match serde_json::to_string(&report) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize lifecycle report: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_on_resume"))
}

/// Destroys an iOS session handle, cancels SSE streams, and zeroizes all sensitive in-memory buffers.
///
/// Safe to call with `NULL` (no-op).
///
/// # Safety
/// `session` must be `NULL` or a pointer returned by [`aiagent_ios_create_session`] that has not
/// already been destroyed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_destroy_session(session: *mut AiAgentIosSession) {
    if session.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller transfers ownership back to Rust for destruction.
        let boxed = unsafe { Box::from_raw(session) };
        let mut guard = boxed.inner.lock().unwrap_or_else(|e| e.into_inner());
        guard.cancel_active_sse_stream();
        guard.app.browser_observe.wipe();
        drop(guard);
        drop(boxed);
    }));
}

/// Frees a NUL-terminated UTF-8 string returned by any `aiagent_ios_*` function.
///
/// Safe to call with `NULL` (no-op).
///
/// # Safety
/// `ptr` must be `NULL` or a pointer returned by an `aiagent_ios_*` function that has not
/// already been freed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_free_string(ptr: *mut c_char) {
    if ptr.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: `ptr` was allocated via `CString::into_raw`.
        unsafe {
            let _ = CString::from_raw(ptr);
        }
    }));
}
