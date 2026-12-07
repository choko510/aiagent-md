use std::ffi::{CStr, CString, c_char, c_void};
use std::sync::{Mutex, OnceLock};

use poc_core::{V8AppState, render_safe_markdown_html};

static GLOBAL_STATE: OnceLock<Mutex<V8AppState>> = OnceLock::new();

fn with_state<F, R>(f: F) -> R
where
    F: FnOnce(&mut V8AppState) -> R,
{
    let lock = GLOBAL_STATE.get_or_init(|| Mutex::new(V8AppState::new()));
    let mut guard = lock.lock().expect("poc-android-jni state lock poisoned");
    f(&mut guard)
}

fn to_c_string_ptr(s: String) -> *mut c_char {
    CString::new(s)
        .unwrap_or_else(|_| CString::new("{\"error\":\"nul_byte\"}").expect("static valid"))
        .into_raw()
}

/// Frees a C string allocated by this library.
///
/// # Safety
/// `ptr` must have been returned by one of the `r0_poc_*` functions in this library and not freed yet.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn r0_poc_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        // SAFETY: Caller guarantees `ptr` came from `CString::into_raw`.
        unsafe {
            let _ = CString::from_raw(ptr);
        }
    }
}

/// Returns current V8 state snapshot JSON (theme from `client-theme`, queue from `client-ui-model`).
#[unsafe(no_mangle)]
pub extern "C" fn r0_poc_status_json() -> *mut c_char {
    with_state(|st| to_c_string_ptr(st.status_json()))
}

/// Seeds 10,000 variable-height messages and returns visible window JSON for the given scroll offset.
#[unsafe(no_mangle)]
pub extern "C" fn r0_poc_seed_10k_and_query(
    scroll_top: u64,
    viewport_height: u64,
) -> *mut c_char {
    with_state(|st| {
        st.select_space("dev");
        st.feed.seed_synthetic_10k();
        let w = st.feed.visible_range(scroll_top, viewport_height, 3);
        let out = serde_json::json!({
            "feed_count": st.feed.len(),
            "window": w,
            "theme_id": st.theme_id,
        });
        to_c_string_ptr(out.to_string())
    })
}

/// Evaluates Japanese IME Enter guard from native Kotlin/Swift/WebView bridge.
#[unsafe(no_mangle)]
pub extern "C" fn r0_poc_should_submit_on_enter(
    event_is_composing: bool,
    key_code: u32,
    shift_key: bool,
    now_ms: u64,
) -> bool {
    with_state(|st| {
        st.composer
            .should_submit_on_enter(event_is_composing, key_code, shift_key, now_ms)
    })
}

/// Renders safe Markdown to HTML via the shared Rust core.
///
/// # Safety
/// `markdown_utf8` must be a valid, NUL-terminated UTF-8 C string or null.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn r0_poc_render_markdown_html(markdown_utf8: *const c_char) -> *mut c_char {
    if markdown_utf8.is_null() {
        return to_c_string_ptr(String::new());
    }
    // SAFETY: Caller guarantees valid NUL-terminated pointer.
    let cstr = unsafe { CStr::from_ptr(markdown_utf8) };
    let text = cstr.to_string_lossy();
    to_c_string_ptr(render_safe_markdown_html(&text))
}

/// Minimal JNI entrypoint stub (`com.aiagent.r0poc.RustCoreBridge.nativeReady()`)
/// proving standard JNI `cdylib` symbol export for Android `System.loadLibrary("poc_android_jni")`.
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_aiagent_r0poc_RustCoreBridge_nativeReady(
    _env: *mut c_void,
    _class: *mut c_void,
) -> u8 {
    with_state(|st| if st.spaces.is_empty() { 0 } else { 1 })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ffi_roundtrip_works() {
        let ptr = r0_poc_seed_10k_and_query(120_000, 800);
        assert!(!ptr.is_null());
        let json_str = unsafe { CStr::from_ptr(ptr) }.to_str().unwrap().to_string();
        unsafe { r0_poc_free_string(ptr) };
        assert!(json_str.contains("\"feed_count\":10000"));
        assert_eq!(
            Java_com_aiagent_r0poc_RustCoreBridge_nativeReady(
                std::ptr::null_mut(),
                std::ptr::null_mut()
            ),
            1
        );
    }
}
