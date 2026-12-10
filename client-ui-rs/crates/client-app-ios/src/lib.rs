//! Rust-first shared core and C-FFI staticlib (`client-app-ios`) for the Spaces V8 iOS app.
//!
//! Shares `client-core`, `client-view-model`, `client-theme`, `client-ui-model`, and
//! implements the production `AppleUrlSessionTransportQueue` C-FFI bridge for iOS `URLSession`.

pub mod dom_patch;
pub mod ffi;
pub mod parity;
pub mod routes;
pub mod session;
pub mod shell_html;
pub mod transport_policy;
pub mod worker;

pub use dom_patch::{
    MobileDomAttributes, MobileDomPatch, MobileDomPatchItem, MobileDomPatchRegion,
    MobileDomPatchTracker, MobileDomShellSnapshot, build_ios_dom_snapshot,
};
pub use ffi::{
    AiAgentIosSession, MAX_FFI_INPUT_BYTES, aiagent_ios_ack_security_effects_json,
    aiagent_ios_capture_attachment_snapshot_json, aiagent_ios_create_session,
    aiagent_ios_destroy_session, aiagent_ios_dispatch_json, aiagent_ios_free_string,
    aiagent_ios_on_background, aiagent_ios_on_resume, aiagent_ios_poll_dom_patch_json,
    aiagent_ios_poll_events_json, aiagent_ios_poll_transport_requests_json,
    aiagent_ios_record_render_phase_telemetry, aiagent_ios_record_render_telemetry,
    aiagent_ios_render_shell_css, aiagent_ios_render_shell_html, aiagent_ios_render_shell_js,
    aiagent_ios_reset_dom_patch_tracker, aiagent_ios_submit_sse_event_json,
    aiagent_ios_submit_transport_response_json, aiagent_ios_verify_session,
};
pub use parity::{
    IOS_WEBVIEW_PARITY_ALLOWED_ACTIONS, IosParityAction, IosParityController,
    IosParityDispatchResult, IosParityTransportRequest, IosStudioParityState, IosStudioReleaseItem,
    IosStudioTier, IosWatchItem,
};
pub use routes::{
    SessionInstanceId, TransportIdentityEnvelope, TransportIdentityMismatch, TransportInstanceId,
};
pub use session::{
    IosAction, IosDispatchResponse, IosLifecycleReport, IosPollEventsResponse,
    IosPolledEventSummary, IosSecurityEffectsAck, IosSecurityEffectsBatch, IosSecurityInvariants,
    IosSession, IosSessionSnapshot, IosTaskControlRecord, IosTaskControlStatus, IosThemePreset,
    MIN_TOUCH_TARGET_PT, SafeAreaInsets,
};
pub use shell_html::render_ios_shell_html;
pub use transport_policy::{
    IOS_APP_SCHEME, IOS_KEYCHAIN_ACCESSIBILITY, IosKeychainContract, is_allowed_webview_navigation,
    validate_https_origin, validate_session_origin,
};
pub use worker::{
    ATTACHMENT_STREAM_BUFFER_BYTES, AppleUrlSessionTransportQueue, AttachmentOperationSnapshot,
    AttachmentScopeFence, AttachmentScopeMismatch, DEFAULT_ATTACHMENT_CHUNK_BYTES,
    IosPollTransportRequestsResponse, IosSseChunk, IosTransportRequest, IosTransportResponse,
    IosTransportSubmitResult, MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_CHUNK_BYTES, MAX_RETRY_ATTEMPTS,
    StreamingSha256, cleanup_staged_attachment_file, compute_backoff_ms,
    next_attachment_operation_id, verify_staged_attachment_slice,
};
