//! Rust-first shared core and C-FFI staticlib (`client-app-ios`) for the Spaces V8 iOS app.
//!
//! Shares `client-core`, `client-view-model`, `client-theme`, `client-ui-model`, and
//! `client-transport` (strict HTTPS origin and Keychain policy contracts).

pub mod ffi;
pub mod session;
pub mod shell_html;
pub mod transport_policy;

pub use ffi::{
    AiAgentIosSession, aiagent_ios_create_session, aiagent_ios_destroy_session,
    aiagent_ios_dispatch_json, aiagent_ios_free_string, aiagent_ios_on_background,
    aiagent_ios_on_resume, aiagent_ios_render_shell_html,
};
pub use session::{
    IosAction, IosDispatchResponse, IosLifecycleReport, IosSecurityInvariants, IosSession,
    IosSessionSnapshot, IosThemePreset, MIN_TOUCH_TARGET_PT, SafeAreaInsets,
};
pub use shell_html::render_ios_shell_html;
pub use transport_policy::{
    IOS_APP_SCHEME, IOS_KEYCHAIN_ACCESSIBILITY, IosKeychainContract, is_allowed_webview_navigation,
    validate_https_origin,
};
