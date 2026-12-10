//! C-FFI entrypoints exposed to Swift/Objective-C via `include/client_app_ios.h`.
//!
//! Lifetime, ABA & concurrency guarantees:
//! - Every [`AiAgentIosSession`] handle is an opaque token encoding a strictly monotonic,
//!   never-reused `u64` handle ID (`NEXT_SESSION_HANDLE_ID`) mapped through a process-global
//!   synchronized `Mutex<HashMap<u64, Arc<SessionSlot>>>` registry.
//! - The opaque pointer token is NEVER dereferenced as heap memory and NEVER allocated/freed via
//!   `Box::into_raw`/`Box::from_raw`, making ABA handle reuse and use-after-free mathematically
//!   impossible across unlimited create/destroy cycles.
//! - Concurrent `dispatch` / `poll` / `render` / `dom_patch` / `submit` / `destroy` calls and
//!   delayed callbacks invoked after [`aiagent_ios_destroy_session`] fail closed cleanly.
//! - Every entrypoint is wrapped in `catch_unwind` and enforces a strict 4 MiB maximum C-string
//!   size and UTF-8 validation.
//! - All returned heap strings MUST be freed with [`aiagent_ios_free_string`].

use crate::session::{IosSecurityEffectsAck, IosSession};
use crate::shell_html::{render_ios_extensions_html, render_ios_theme_v2_cssom_json};
use crate::worker::{IosSseChunk, IosTransportResponse};
use std::collections::HashMap;
use std::ffi::{CString, c_char};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

/// Maximum accepted C-string input length across the C-FFI boundary (4 MiB).
pub const MAX_FFI_INPUT_BYTES: usize = 4 * 1024 * 1024;

static NEXT_SESSION_HANDLE_ID: AtomicU64 = AtomicU64::new(1);

struct SessionSlot {
    session: Mutex<Option<IosSession>>,
    generation: AtomicU64,
    destroyed: AtomicBool,
}

/// Opaque C-FFI handle type for an [`IosSession`].
///
/// Values of `*mut AiAgentIosSession` are opaque monotonic non-reused `u64` registry keys
/// and are never dereferenced as memory pointers.
#[repr(C)]
pub struct AiAgentIosSession {
    _private: [u8; 0],
}

fn session_registry() -> &'static Mutex<HashMap<u64, Arc<SessionSlot>>> {
    static REGISTRY: OnceLock<Mutex<HashMap<u64, Arc<SessionSlot>>>> = OnceLock::new();
    REGISTRY.get_or_init(|| Mutex::new(HashMap::new()))
}

#[inline]
fn handle_id_to_ptr(handle_id: u64) -> *mut AiAgentIosSession {
    let raw = usize::try_from(handle_id).unwrap_or(0);
    std::ptr::without_provenance_mut(raw)
}

#[inline]
fn ptr_to_handle_id(session: *mut AiAgentIosSession) -> Option<u64> {
    if session.is_null() {
        return None;
    }
    let id = session.addr() as u64;
    if id == 0 { None } else { Some(id) }
}

fn lookup_session_slot(session: *mut AiAgentIosSession) -> Option<Arc<SessionSlot>> {
    let key = ptr_to_handle_id(session)?;
    let reg = session_registry().lock().unwrap_or_else(|e| e.into_inner());
    let slot = reg.get(&key).cloned()?;
    if slot.destroyed.load(Ordering::SeqCst) {
        return None;
    }
    Some(slot)
}

fn with_live_session<F, R>(session: *mut AiAgentIosSession, f: F) -> Result<R, &'static str>
where
    F: FnOnce(&mut IosSession, u64) -> R,
{
    if session.is_null() {
        return Err("session pointer is null");
    }
    let Some(slot) = lookup_session_slot(session) else {
        return Err("session handle is destroyed or invalid");
    };
    let generation = slot.generation.load(Ordering::SeqCst);
    let mut guard = slot.session.lock().unwrap_or_else(|e| e.into_inner());
    if slot.destroyed.load(Ordering::SeqCst) {
        return Err("session handle is destroyed");
    }
    let Some(inner) = guard.as_mut() else {
        return Err("session handle is destroyed");
    };
    Ok(f(inner, generation))
}

/// Reads a NUL-terminated UTF-8 C string with a strict upper bound (`max_bytes`).
///
/// # Safety
/// `ptr` must be non-null and point to readable NUL-terminated memory (or at least `max_bytes + 1`
/// readable bytes if not NUL-terminated within the bound).
unsafe fn read_bounded_c_str(ptr: *const c_char, max_bytes: usize) -> Result<String, &'static str> {
    if ptr.is_null() {
        return Err("input pointer is null");
    }
    let byte_ptr = ptr.cast::<u8>();
    let mut len = 0usize;
    while len <= max_bytes {
        // SAFETY: caller guarantees `ptr` points to a valid NUL-terminated C string.
        let b = unsafe { *byte_ptr.add(len) };
        if b == 0 {
            // SAFETY: `len` bytes are valid non-NUL bytes before the terminator.
            let slice = unsafe { std::slice::from_raw_parts(byte_ptr, len) };
            return std::str::from_utf8(slice)
                .map(str::to_owned)
                .map_err(|_| "input is not valid UTF-8");
        }
        len += 1;
    }
    Err("input exceeds maximum allowed size (4 MiB)")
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
/// Returns an opaque monotonic non-reused handle, or `NULL` if `base_url` is null, oversized,
/// invalid UTF-8, or violates strict HTTPS-only validation.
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
        let url_str = unsafe { read_bounded_c_str(base_url, 4096) }.ok()?;
        let session = IosSession::new(&url_str).ok()?;
        let slot = Arc::new(SessionSlot {
            session: Mutex::new(Some(session)),
            generation: AtomicU64::new(1),
            destroyed: AtomicBool::new(false),
        });
        let handle_id = NEXT_SESSION_HANDLE_ID.fetch_add(1, Ordering::Relaxed);
        let handle_ptr = handle_id_to_ptr(handle_id);
        if handle_ptr.is_null() {
            return None;
        }
        let mut reg = session_registry().lock().unwrap_or_else(|e| e.into_inner());
        reg.insert(handle_id, slot);
        Some(handle_ptr)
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
/// `session` must be a handle from [`aiagent_ios_create_session`] (destroyed handles are rejected safely),
/// and `action_json` must be a valid NUL-terminated UTF-8 C string.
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
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let json_str = match unsafe { read_bounded_c_str(action_json, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        let response = match with_live_session(session, |inner, _| inner.dispatch_json(&json_str)) {
            Ok(resp) => resp,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize response: {err}")),
        }
    }));

    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_dispatch_json"))
}

/// Verifies Keychain-stored credentials against the real backend `GET /v1/auth/session` endpoint.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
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
        let bearer = if bearer_token.is_null() {
            None
        } else {
            match unsafe { read_bounded_c_str(bearer_token, 16 * 1024) } {
                Ok(s) => Some(s),
                Err(err) => return json_error_ptr(err),
            }
        };
        let csrf = if csrf_token.is_null() {
            None
        } else {
            match unsafe { read_bounded_c_str(csrf_token, 16 * 1024) } {
                Ok(s) => Some(s),
                Err(err) => return json_error_ptr(err),
            }
        };
        let response = match with_live_session(session, |inner, _| {
            inner.verify_session_with_server(bearer, None, csrf)
        }) {
            Ok(resp) => resp,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize response: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_verify_session"))
}

/// Polls pending asynchronous backend events without blocking.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_poll_events_json(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let response = match with_live_session(session, |inner, _| inner.poll_events()) {
            Ok(resp) => resp,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize poll response: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_poll_events_json"))
}

/// Acknowledges completion of host-side security/resource-cleanup effects
/// (`purge_secret_store`, `purge_all_kv`, `purge_kv_prefixes`, `revoke_object_urls`).
///
/// Unacknowledged effects remain queued for retry on subsequent polls.
/// The returned JSON string contains the remaining `pending_security_effects` and must be
/// freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`], and `ack_json` must be
/// a valid NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_ack_security_effects_json(
    session: *mut AiAgentIosSession,
    ack_json: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if ack_json.is_null() {
        return json_error_ptr("ack_json pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let json_str = match unsafe { read_bounded_c_str(ack_json, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        let ack: IosSecurityEffectsAck = match serde_json::from_str(&json_str) {
            Ok(parsed) => parsed,
            Err(err) => {
                return json_error_ptr(&format!("invalid security effects ack JSON: {err}"));
            }
        };
        let remaining =
            match with_live_session(session, |inner, _| inner.ack_security_effects(&ack)) {
                Ok(rem) => rem,
                Err(err) => return json_error_ptr(err),
            };
        match serde_json::to_string(&serde_json::json!({
            "ok": true,
            "pending_security_effects": remaining,
        })) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize security effects ack: {err}")),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_ack_security_effects_json")
    })
}

/// Polls queued HTTP/SSE transport requests for Swift `URLSession` execution.
///
/// Returns a JSON `IosPollTransportRequestsResponse` containing `requests`, `identity`,
/// `generation`, `session_epoch`, and `cancelled_before_generation`.
/// Must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_poll_transport_requests_json(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let response = match with_live_session(session, |inner, _| inner.poll_transport_requests())
        {
            Ok(resp) => resp,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&response) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize transport requests: {err}")),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_poll_transport_requests_json")
    })
}

/// Submits a raw HTTP response from Swift `URLSession` into the Rust transport state machine.
///
/// Must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`], and `response_json`
/// must be a valid NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_submit_transport_response_json(
    session: *mut AiAgentIosSession,
    response_json: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if response_json.is_null() {
        return json_error_ptr("response_json pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let json_str = match unsafe { read_bounded_c_str(response_json, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        let parsed: IosTransportResponse = match serde_json::from_str(&json_str) {
            Ok(r) => r,
            Err(err) => return json_error_ptr(&format!("invalid transport response JSON: {err}")),
        };
        let submit_res =
            match with_live_session(session, |inner, _| inner.submit_transport_response(parsed)) {
                Ok(resp) => resp,
                Err(err) => return json_error_ptr(err),
            };
        match serde_json::to_string(&submit_res) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize submit result: {err}")),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_submit_transport_response_json")
    })
}

/// Submits a raw SSE chunk, handshake status, or disconnect event from Swift `URLSessionDataDelegate`
/// into the Rust Durable SSE state machine.
///
/// Must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`], and `event_json`
/// must be a valid NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_submit_sse_event_json(
    session: *mut AiAgentIosSession,
    event_json: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if event_json.is_null() {
        return json_error_ptr("event_json pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let json_str = match unsafe { read_bounded_c_str(event_json, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        let parsed: IosSseChunk = match serde_json::from_str(&json_str) {
            Ok(ev) => ev,
            Err(err) => return json_error_ptr(&format!("invalid SSE event JSON: {err}")),
        };
        let submit_res = match with_live_session(session, |inner, _| inner.submit_sse_chunk(parsed))
        {
            Ok(resp) => resp,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&submit_res) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize SSE submit result: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_submit_sse_event_json"))
}

/// Renders the Rust-authored zero-React shell HTML document for `aiagent-app://`.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
/// Returns `NULL` if `session` is null or destroyed.
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_render_shell_html(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return ptr::null_mut();
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        match with_live_session(session, |inner, _| {
            inner.reset_dom_patch_tracker();
            let _ = inner.compute_dom_patch();
            inner.render_shell_html()
        }) {
            Ok(html) => to_c_string_ptr(html),
            Err(_) => ptr::null_mut(),
        }
    }));
    result.unwrap_or(ptr::null_mut())
}

/// Renders the static local-scheme stylesheet (`aiagent-app://shell/app.css`) for hardened CSP.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_render_shell_css(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return ptr::null_mut();
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        match with_live_session(session, |inner, _| inner.render_shell_css()) {
            Ok(css) => to_c_string_ptr(css),
            Err(_) => ptr::null_mut(),
        }
    }));
    result.unwrap_or(ptr::null_mut())
}

/// Renders the static local-scheme script (`aiagent-app://shell/app.js`) for hardened CSP.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
#[unsafe(no_mangle)]
pub extern "C" fn aiagent_ios_render_shell_js() -> *mut c_char {
    let result = catch_unwind(AssertUnwindSafe(|| {
        to_c_string_ptr(IosSession::render_shell_js())
    }));
    result.unwrap_or(ptr::null_mut())
}

/// Computes and returns a minimal incremental [`crate::dom_patch::MobileDomPatch`] JSON payload
/// for `window.aiagentApplyDomPatch(...)` in iOS WKWebView without full WebView reload.
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_poll_dom_patch_json(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let patch = match with_live_session(session, |inner, _| inner.compute_dom_patch()) {
            Ok(p) => p,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&patch) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize DOM patch: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_poll_dom_patch_json"))
}

/// Resets the incremental DOM patch tracker (e.g., before a full WebView skeleton remount).
///
/// # Safety
/// `session` must be `NULL` or a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_reset_dom_patch_tracker(session: *mut AiAgentIosSession) {
    if session.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        let _ = with_live_session(session, |inner, _| {
            inner.reset_dom_patch_tracker();
        });
    }));
}

/// Captures an immutable `AttachmentOperationSnapshot` JSON bound to the live session,
/// transport instance, auth/revocation epochs, origin, principal, workspace scope, and draft.
///
/// Fails closed if the session is null, destroyed, or not server-verified.
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_capture_attachment_snapshot_json(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let snap_res = match with_live_session(session, |inner, _| {
            inner.capture_attachment_operation_snapshot()
        }) {
            Ok(res) => res,
            Err(err) => return json_error_ptr(err),
        };
        match snap_res {
            Ok(snapshot) => {
                let payload = serde_json::json!({
                    "ok": true,
                    "snapshot": snapshot,
                });
                to_c_string_ptr(payload.to_string())
            }
            Err(err) => json_error_ptr(&err),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_capture_attachment_snapshot_json")
    })
}

/// Handles iOS `.background` transition: cancels all transport tasks & SSE, disconnects Observe WS,
/// wipes Observe frames, and marks re-authorization required on next resume.
///
/// Returns a JSON lifecycle report that must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_on_background(session: *mut AiAgentIosSession) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let report = match with_live_session(session, |inner, _| inner.on_background()) {
            Ok(rep) => rep,
            Err(err) => return json_error_ptr(err),
        };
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
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_on_resume(session: *mut AiAgentIosSession) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let report = match with_live_session(session, |inner, _| inner.on_resume()) {
            Ok(rep) => rep,
            Err(err) => return json_error_ptr(err),
        };
        match serde_json::to_string(&report) {
            Ok(serialized) => to_c_string_ptr(serialized),
            Err(err) => json_error_ptr(&format!("failed to serialize lifecycle report: {err}")),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_on_resume"))
}

/// Destroys an iOS session handle, cancels SSE & transport tasks, and zeroizes all sensitive in-memory state.
///
/// Safe to call with `NULL` or repeatedly on an already-destroyed handle (idempotent no-op).
/// Destroyed handle IDs are never reused (ABA-proof).
///
/// # Safety
/// `session` must be `NULL` or a handle returned by [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_destroy_session(session: *mut AiAgentIosSession) {
    let Some(key) = ptr_to_handle_id(session) else {
        return;
    };
    let _ = catch_unwind(AssertUnwindSafe(|| {
        let removed = {
            let mut reg = session_registry().lock().unwrap_or_else(|e| e.into_inner());
            reg.remove(&key)
        };
        let Some(slot) = removed else {
            return;
        };
        slot.destroyed.store(true, Ordering::SeqCst);
        slot.generation.fetch_add(1, Ordering::SeqCst);
        {
            let mut guard = slot.session.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(mut inner) = guard.take() {
                inner.cancel_all_transport();
                inner.app.browser_observe.wipe();
            }
        }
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

/// Applies a Customization Platform 2.0 JSON payload (Theme v2 patch, active Tier 1 extensions,
/// Studio 2.0 sheet state, or Safe Mode flags) to the live iOS session.
///
/// Returns a JSON envelope containing `summary` and CSP-safe `cssom` properties for WKWebView.
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`]; `payload_json` must be a valid
/// NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_apply_customization_v2_json(
    session: *mut AiAgentIosSession,
    payload_json: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: `payload_json` is validated by `read_bounded_c_str`.
        let raw = match unsafe { read_bounded_c_str(payload_json, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        let outcome = match with_live_session(session, |inner, _| {
            let v2 = &mut inner.customization_v2;
            let summary = v2.apply_json_payload(&raw)?;
            let cssom_json = render_ios_theme_v2_cssom_json(v2);
            let cssom_val: serde_json::Value =
                serde_json::from_str(&cssom_json).unwrap_or(serde_json::Value::Null);
            Ok::<_, String>((summary, cssom_val))
        }) {
            Ok(res) => res,
            Err(err) => return json_error_ptr(err),
        };
        match outcome {
            Ok((summary, cssom)) => {
                let envelope = serde_json::json!({
                    "ok": true,
                    "summary": summary,
                    "cssom": cssom,
                });
                to_c_string_ptr(envelope.to_string())
            }
            Err(err) => json_error_ptr(&err),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_apply_customization_v2_json")
    })
}

/// Renders the current iOS Customization Platform 2.0 adaptive HTML fragment (16 slots,
/// active Tier 1 extensions with `[Extension: <displayName>]` provenance chrome, Studio 2.0 sheet,
/// Extension Manager, and always-reachable Safe Mode / Recovery bar).
///
/// The returned string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_render_extensions_html(
    session: *mut AiAgentIosSession,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        match with_live_session(session, |inner, _| {
            render_ios_extensions_html(&inner.customization_v2)
        }) {
            Ok(html) => to_c_string_ptr(html),
            Err(err) => json_error_ptr(err),
        }
    }));
    result
        .unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_render_extensions_html"))
}

/// Immediately activates Safe Mode on the live iOS session, independent of the Extension Host,
/// pausing all extension slots while keeping the Protected Recovery bar and Extension Manager reachable.
///
/// `reason` may be `NULL` (defaults to a user-requested recovery message).
/// The returned JSON string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`]; `reason` must be `NULL` or a valid
/// NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_enter_safe_mode(
    session: *mut AiAgentIosSession,
    reason: *const c_char,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        let reason_str = if reason.is_null() {
            "User-requested Safe Mode recovery".to_string()
        } else {
            // SAFETY: `reason` is non-null and bounded by `read_bounded_c_str`.
            match unsafe { read_bounded_c_str(reason, MAX_FFI_INPUT_BYTES) } {
                Ok(s) => s,
                Err(err) => return json_error_ptr(err),
            }
        };
        match with_live_session(session, |inner, _| {
            let v2 = &mut inner.customization_v2;
            v2.enter_safe_mode(reason_str);
            let html = render_ios_extensions_html(v2);
            let active_reason = v2.safe_mode.reason.clone().unwrap_or_default();
            (active_reason, html)
        }) {
            Ok((active_reason, html)) => {
                let payload = serde_json::json!({
                    "ok": true,
                    "safeMode": true,
                    "reason": active_reason,
                    "html": html,
                });
                to_c_string_ptr(payload.to_string())
            }
            Err(err) => json_error_ptr(err),
        }
    }));
    result.unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_enter_safe_mode"))
}

/// Records throttled live render telemetry for an extension on iOS (R11-04).
///
/// Background, low-power, and OS-stall frames are explicitly excluded from blaming extensions.
/// Single-extension overload quarantines only the offending extension without triggering global Safe Mode.
/// The returned JSON string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`]; `extension_id` must be a valid
/// NUL-terminated UTF-8 C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_record_render_telemetry(
    session: *mut AiAgentIosSession,
    extension_id: *const c_char,
    render_ms: f32,
    is_background: bool,
    is_low_power: bool,
    is_os_stall: bool,
    now_ms: u64,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if extension_id.is_null() {
        return json_error_ptr("extension_id pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let ext_id = match unsafe { read_bounded_c_str(extension_id, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        match with_live_session(session, |inner, _| {
            inner.record_render_telemetry(
                &ext_id,
                render_ms,
                is_background,
                is_low_power,
                is_os_stall,
                now_ms,
            )
        }) {
            Ok(payload) => to_c_string_ptr(payload.to_string()),
            Err(err) => json_error_ptr(err),
        }
    }));
    result
        .unwrap_or_else(|_| json_error_ptr("internal panic in aiagent_ios_record_render_telemetry"))
}

/// Records per-extension phase-accurate render telemetry (`ir_or_html_ms`, `dom_apply_ms`,
/// `frame_ms`) into `ExtensionWatchdog` without equal-split cross-blame (R12-05).
/// The returned JSON string must be freed with [`aiagent_ios_free_string`].
///
/// # Safety
/// `session` must be a handle from [`aiagent_ios_create_session`]; `extension_id` must be a valid
/// NUL-terminated UTF-8 C string.
#[allow(clippy::too_many_arguments)]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn aiagent_ios_record_render_phase_telemetry(
    session: *mut AiAgentIosSession,
    extension_id: *const c_char,
    ir_or_html_ms: f32,
    dom_apply_ms: f32,
    frame_ms: f32,
    is_background: bool,
    is_low_power: bool,
    is_os_stall: bool,
    now_ms: u64,
) -> *mut c_char {
    if session.is_null() {
        return json_error_ptr("session pointer is null");
    }
    if extension_id.is_null() {
        return json_error_ptr("extension_id pointer is null");
    }
    let result = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: caller guarantees valid NUL-terminated C string.
        let ext_id = match unsafe { read_bounded_c_str(extension_id, MAX_FFI_INPUT_BYTES) } {
            Ok(s) => s,
            Err(err) => return json_error_ptr(err),
        };
        match with_live_session(session, |inner, _| {
            inner.record_render_phase_telemetry(
                &ext_id,
                ir_or_html_ms,
                dom_apply_ms,
                frame_ms,
                is_background,
                is_low_power,
                is_os_stall,
                now_ms,
            )
        }) {
            Ok(payload) => to_c_string_ptr(payload.to_string()),
            Err(err) => json_error_ptr(err),
        }
    }));
    result.unwrap_or_else(|_| {
        json_error_ptr("internal panic in aiagent_ios_record_render_phase_telemetry")
    })
}
