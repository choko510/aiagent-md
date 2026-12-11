//! Shared OS-independent Rust Effect Executor (`client-runtime`).
//!
//! Connects [`client_core`] (`AppState` / `Action` / `Effect`) to
//! [`client_transport`] (`ProductClient` / TLS / SSE / Observe WS) with strict
//! session/revocation/identity/scope fencing, secret redaction in `Debug`, and
//! exhaustive `Effect` handling.

pub mod artifact;
pub mod executor;
pub mod mapping;
pub mod observe;
pub mod scope;
pub mod studio;
pub mod sync;

pub use artifact::{
    ArtifactError, ArtifactPolicy, ArtifactPreviewDisposition, DEFAULT_MAX_ARTIFACT_DOWNLOAD_BYTES,
    DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES, classify_artifact_preview, fetch_artifact_download,
    fetch_artifact_preview, is_raw_html_or_active_script,
};
pub use client_transport::routes::{
    SessionInstanceId, TransportIdentityEnvelope, TransportIdentityMismatch, TransportInstanceId,
};
pub use executor::{
    EffectExecutionReport, RuntimeCommand, RuntimeEvent, RuntimeExecutor, RuntimeWorker,
    WakeupCallback,
};
pub use mapping::{
    chat_sse_to_incoming_event, core_to_dto_message, dto_to_core_activity,
    dto_to_core_activity_item, dto_to_core_channel, dto_to_core_chat,
    dto_to_core_device_capabilities, dto_to_core_device_consent, dto_to_core_device_detail,
    dto_to_core_device_dispatch, dto_to_core_device_summary, dto_to_core_message, dto_to_core_note,
    dto_to_core_page_info, dto_to_core_pairing_session, dto_to_core_space,
    dto_to_core_studio_release, dto_to_core_thread, make_login_action,
};
#[cfg(feature = "allow-loopback-http")]
pub use observe::stream_loopback_observe_ws;
pub use observe::{
    ObserveConnectRequest, ObservePolicy, ObserveStreamControl, decode_observe_binary_to_action,
    decode_observe_status_to_action, parse_observe_freshness, prepare_observe_handshake,
    validate_observe_ws_url, wire_meta_to_core,
};
pub use client_transport::{ServerConnectionState, ServerProfile};
pub use scope::{
    RuntimeCredentials, RuntimeScope, RuntimeScopeEnvelope, build_runtime_client,
    build_runtime_client_with_options, build_runtime_client_with_store, is_stale_envelope,
    is_stale_epoch,
};
pub use studio::{
    StudioRuntimeCommand, StudioRuntimeError, StudioRuntimeOutcome, execute_studio_runtime_command,
};
pub use sync::{
    LiveSyncPayload, ModelCatalogDto, ModelCatalogEntryDto, SyncFailure, fetch_model_catalog,
    perform_full_sync,
};
