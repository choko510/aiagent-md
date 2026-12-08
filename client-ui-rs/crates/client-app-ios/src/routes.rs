//! Canonical Backend API routes and transport identity envelopes for `client-app-ios`.
//!
//! - On non-iOS hosts (`not(target_os = "ios")`), re-exports `client_transport::routes` directly
//!   as the single source of truth.
//! - On `target_os = "ios"`, provides an exact wire-compatible pure-Rust mirror so `aarch64-apple-ios`
//!   builds remain zero-stub and independent of host-only C/asm transport crates.

#[cfg(not(target_os = "ios"))]
pub use client_transport::routes::*;

#[cfg(target_os = "ios")]
mod ios_mirror {
    use serde::{Deserialize, Serialize};
    use std::sync::atomic::{AtomicU64, Ordering};

    pub const ROUTE_AUTH_LOGIN: &str = "/v1/auth/login";
    pub const ROUTE_AUTH_SESSION: &str = "/v1/auth/session";
    pub const ROUTE_MODELS: &str = "/v1/models";
    pub const ROUTE_MODELS_HEALTH: &str = "/v1/models/health";
    pub const ROUTE_UI_CHATS: &str = "/v1/ui/chats";
    pub const ROUTE_UI_SPACES: &str = "/v1/ui/spaces";
    pub const ROUTE_CHANNELS_STANDALONE: &str = "/v1/channels";
    pub const ROUTE_UI_NOTES: &str = "/v1/ui/notes";
    pub const ROUTE_UI_ACTIVITY: &str = "/v1/ui/activity";
    pub const ROUTE_WATCHES: &str = "/v1/watches";
    pub const ROUTE_MULTIMODAL_UPLOADS: &str = "/v1/multimodal/uploads";
    pub const ROUTE_ARTIFACTS_GENERATED: &str = "/v1/artifacts/generated";
    pub const ROUTE_UI_STUDIO_STATE: &str = "/v1/ui/studio/state";
    pub const ROUTE_UI_STUDIO_GENERATE: &str = "/v1/ui/studio/generate";
    pub const ROUTE_UI_STUDIO_SPACE_PROPOSAL: &str = "/v1/ui/studio/space-proposal";
    pub const ROUTE_UI_STUDIO_ROLLBACK: &str = "/v1/ui/studio/rollback";

    #[must_use]
    pub fn route_ui_chat(chat_id: &str) -> String {
        format!("{ROUTE_UI_CHATS}/{chat_id}")
    }

    #[must_use]
    pub fn route_ui_space(space_id: &str) -> String {
        format!("{ROUTE_UI_SPACES}/{space_id}")
    }

    #[must_use]
    pub fn route_ui_space_channels(space_id: &str) -> String {
        format!("{ROUTE_UI_SPACES}/{space_id}/channels")
    }

    #[must_use]
    pub fn route_ui_channel(channel_id: &str) -> String {
        format!("/v1/ui/channels/{channel_id}")
    }

    #[must_use]
    pub fn route_ui_channel_messages(channel_id: &str, query_string: Option<&str>) -> String {
        match query_string.filter(|q| !q.is_empty()) {
            Some(qs) => format!("/v1/ui/channels/{channel_id}/messages?{qs}"),
            None => format!("/v1/ui/channels/{channel_id}/messages"),
        }
    }

    #[must_use]
    pub fn route_ui_channel_stream(channel_id: &str, query_string: Option<&str>) -> String {
        match query_string.filter(|q| !q.is_empty()) {
            Some(qs) => format!("/v1/ui/channels/{channel_id}/stream?{qs}"),
            None => format!("/v1/ui/channels/{channel_id}/stream"),
        }
    }

    #[must_use]
    pub fn route_ui_channel_threads(channel_id: &str) -> String {
        format!("/v1/ui/channels/{channel_id}/threads")
    }

    #[must_use]
    pub fn route_ui_thread_messages(thread_id: &str, query_string: Option<&str>) -> String {
        match query_string.filter(|q| !q.is_empty()) {
            Some(qs) => format!("/v1/ui/threads/{thread_id}/messages?{qs}"),
            None => format!("/v1/ui/threads/{thread_id}/messages"),
        }
    }

    #[must_use]
    pub fn route_ui_note(note_id: &str) -> String {
        format!("{ROUTE_UI_NOTES}/{note_id}")
    }

    #[must_use]
    pub fn route_ui_notes_scoped(scope_kind: &str, scope_id: &str) -> String {
        format!("{ROUTE_UI_NOTES}?scopeKind={scope_kind}&scopeId={scope_id}")
    }

    #[must_use]
    pub fn route_ui_activity(filter: &str, limit: usize) -> String {
        format!("{ROUTE_UI_ACTIVITY}?filter={filter}&limit={limit}")
    }

    #[must_use]
    pub fn route_watch(watch_id: &str) -> String {
        format!("{ROUTE_WATCHES}/{watch_id}")
    }

    #[must_use]
    pub fn route_watch_action(watch_id: &str, action: &str) -> String {
        format!("{ROUTE_WATCHES}/{watch_id}/{action}")
    }

    #[must_use]
    pub fn route_task_action(task_id: &str, action: &str) -> String {
        format!("/v1/tasks/{task_id}/{action}")
    }

    #[must_use]
    pub fn route_approval_decision(approval_id: &str) -> String {
        format!("/v1/approvals/{approval_id}/decision")
    }

    #[must_use]
    pub fn route_multimodal_upload_chunk(upload_id: &str, chunk_index: usize) -> String {
        format!("{ROUTE_MULTIMODAL_UPLOADS}/{upload_id}/chunks/{chunk_index}")
    }

    #[must_use]
    pub fn route_multimodal_upload_complete(upload_id: &str) -> String {
        format!("{ROUTE_MULTIMODAL_UPLOADS}/{upload_id}/complete")
    }

    #[must_use]
    pub fn route_artifact_download(artifact_id: &str) -> String {
        format!("{ROUTE_ARTIFACTS_GENERATED}/{artifact_id}/download")
    }

    #[must_use]
    pub fn route_studio_release_action(release_id: &str, action: &str) -> String {
        format!("/v1/ui/studio/releases/{release_id}/{action}")
    }

    static NEXT_SESSION_INSTANCE_ID: AtomicU64 = AtomicU64::new(1);
    static NEXT_TRANSPORT_INSTANCE_ID: AtomicU64 = AtomicU64::new(1);

    #[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
    #[serde(transparent)]
    pub struct SessionInstanceId(u64);

    impl SessionInstanceId {
        #[must_use]
        pub fn next() -> Self {
            Self(NEXT_SESSION_INSTANCE_ID.fetch_add(1, Ordering::Relaxed))
        }

        #[must_use]
        pub const fn from_raw(raw: u64) -> Self {
            Self(raw)
        }

        #[must_use]
        pub const fn as_u64(self) -> u64 {
            self.0
        }
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
    #[serde(transparent)]
    pub struct TransportInstanceId(u64);

    impl TransportInstanceId {
        #[must_use]
        pub fn next() -> Self {
            Self(NEXT_TRANSPORT_INSTANCE_ID.fetch_add(1, Ordering::Relaxed))
        }

        #[must_use]
        pub const fn from_raw(raw: u64) -> Self {
            Self(raw)
        }

        #[must_use]
        pub const fn as_u64(self) -> u64 {
            self.0
        }
    }

    #[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
    #[serde(rename_all = "snake_case")]
    pub enum TransportIdentityMismatch {
        SessionInstanceMismatch {
            expected: SessionInstanceId,
            actual: SessionInstanceId,
        },
        TransportInstanceMismatch {
            expected: TransportInstanceId,
            actual: TransportInstanceId,
        },
        GenerationMismatch {
            expected: u64,
            actual: u64,
        },
        OriginMismatch {
            expected: String,
            actual: String,
        },
    }

    #[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
    #[serde(rename_all = "camelCase")]
    pub struct TransportIdentityEnvelope {
        pub session_instance_id: SessionInstanceId,
        pub transport_instance_id: TransportInstanceId,
        pub session_generation: u64,
        pub canonical_origin: String,
    }

    impl TransportIdentityEnvelope {
        #[must_use]
        pub fn new(
            session_instance_id: SessionInstanceId,
            transport_instance_id: TransportInstanceId,
            session_generation: u64,
            canonical_origin: impl Into<String>,
        ) -> Self {
            Self {
                session_instance_id,
                transport_instance_id,
                session_generation,
                canonical_origin: canonical_origin.into(),
            }
        }

        pub fn verify_match(&self, incoming: &Self) -> Result<(), TransportIdentityMismatch> {
            if self.session_instance_id != incoming.session_instance_id {
                return Err(TransportIdentityMismatch::SessionInstanceMismatch {
                    expected: self.session_instance_id,
                    actual: incoming.session_instance_id,
                });
            }
            if self.transport_instance_id != incoming.transport_instance_id {
                return Err(TransportIdentityMismatch::TransportInstanceMismatch {
                    expected: self.transport_instance_id,
                    actual: incoming.transport_instance_id,
                });
            }
            if self.session_generation != incoming.session_generation {
                return Err(TransportIdentityMismatch::GenerationMismatch {
                    expected: self.session_generation,
                    actual: incoming.session_generation,
                });
            }
            if self.canonical_origin != incoming.canonical_origin {
                return Err(TransportIdentityMismatch::OriginMismatch {
                    expected: self.canonical_origin.clone(),
                    actual: incoming.canonical_origin.clone(),
                });
            }
            Ok(())
        }
    }
}

#[cfg(target_os = "ios")]
pub use ios_mirror::*;
