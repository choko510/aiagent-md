use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ItemsEnvelope<T> {
    #[serde(default)]
    pub schema_version: Option<String>,
    pub items: Vec<T>,
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AuthSessionDto {
    #[serde(default)]
    pub schema_version: Option<String>,
    pub authenticated: bool,
    #[serde(default)]
    pub auth_mode: Option<String>,
    #[serde(default)]
    pub tenant_id: Option<String>,
    #[serde(default)]
    pub user_id: Option<String>,
    #[serde(default)]
    pub workspace_id: Option<String>,
    #[serde(default)]
    pub csrf_token: Option<String>,
    #[serde(default)]
    pub expires_at: Option<String>,
}

impl fmt::Debug for AuthSessionDto {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AuthSessionDto")
            .field("schema_version", &self.schema_version)
            .field("authenticated", &self.authenticated)
            .field("auth_mode", &self.auth_mode)
            .field("tenant_id", &self.tenant_id)
            .field("user_id", &self.user_id)
            .field("workspace_id", &self.workspace_id)
            .field(
                "csrf_token",
                &self.csrf_token.as_ref().map(|_| "<REDACTED>"),
            )
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PersonalChatDto {
    pub id: String,
    #[serde(default)]
    pub kind: Option<String>,
    pub title: String,
    #[serde(default)]
    pub icon: Option<String>,
    #[serde(default)]
    pub accent: Option<String>,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub archived: bool,
    #[serde(default)]
    pub revision: i64,
    #[serde(default)]
    pub default_channel_id: Option<String>,
    #[serde(default)]
    pub created_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpaceDto {
    pub id: String,
    #[serde(default)]
    pub kind: Option<String>,
    pub name: String,
    #[serde(default)]
    pub icon: Option<String>,
    #[serde(default)]
    pub accent: Option<String>,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub archived: bool,
    #[serde(default)]
    pub revision: i64,
    #[serde(default)]
    pub default_channel_id: Option<String>,
    #[serde(default)]
    pub channel_count: i64,
    #[serde(default)]
    pub created_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChannelDto {
    pub id: String,
    pub space_id: String,
    #[serde(default)]
    pub kind: String,
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub origin_channel_id: Option<String>,
    #[serde(default)]
    pub origin_message_id: Option<String>,
    #[serde(default)]
    pub is_default: bool,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub archived: bool,
    #[serde(default)]
    pub revision: i64,
    #[serde(default)]
    pub created_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MessageDto {
    pub id: String,
    pub space_id: String,
    pub channel_id: String,
    #[serde(default)]
    pub thread_id: Option<String>,
    pub role: String,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub task_id: Option<String>,
    #[serde(default)]
    pub run_id: Option<String>,
    #[serde(default)]
    pub artifact_ids: Vec<String>,
    #[serde(default)]
    pub ui_surface: Option<Value>,
    #[serde(default)]
    pub proposal_id: Option<String>,
    #[serde(default)]
    pub idempotency_key: Option<String>,
    #[serde(default)]
    pub created_at: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivityBadgeCounts {
    #[serde(default)]
    pub pending_approvals: u64,
    #[serde(default)]
    pub running_runs: u64,
    #[serde(default)]
    pub active_watches: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivityItemDto {
    pub id: String,
    pub kind: String,
    #[serde(default)]
    pub task_id: Option<String>,
    #[serde(default)]
    pub run_id: Option<String>,
    #[serde(default)]
    pub watch_id: Option<String>,
    #[serde(default)]
    pub tool_key: Option<String>,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub reconciliation_required: bool,
    #[serde(default)]
    pub unknown_effect_count: u64,
    #[serde(default)]
    pub stale: bool,
    #[serde(default)]
    pub timed_out: bool,
    #[serde(default)]
    pub space_id: Option<String>,
    #[serde(default)]
    pub channel_id: Option<String>,
    #[serde(default)]
    pub chat_id: Option<String>,
    #[serde(default)]
    pub thread_id: Option<String>,
    #[serde(default)]
    pub created_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivityResponseDto {
    #[serde(default)]
    pub schema_version: Option<String>,
    #[serde(default)]
    pub filter: String,
    #[serde(default)]
    pub badge_counts: ActivityBadgeCounts,
    #[serde(default)]
    pub items: Vec<ActivityItemDto>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioReleaseDto {
    pub id: String,
    #[serde(default)]
    pub draft_id: Option<String>,
    pub package_kind: String,
    pub extension_id: String,
    pub version: String,
    pub title: String,
    pub status: String,
    #[serde(default)]
    pub artifact: Value,
    #[serde(default)]
    pub artifact_sha256: Option<String>,
    #[serde(default)]
    pub requested_capabilities: Vec<String>,
    #[serde(default)]
    pub approved_capabilities: Vec<String>,
    #[serde(default)]
    pub is_lkg: bool,
    #[serde(default)]
    pub crash_count: u64,
    #[serde(default)]
    pub quarantine_reason: Option<String>,
    #[serde(default)]
    pub revocation_epoch: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioQuarantineEventDto {
    pub release_id: String,
    pub extension_id: String,
    pub package_kind: String,
    #[serde(default)]
    pub crash_count: u64,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioPolicyDto {
    #[serde(default)]
    pub wasm_enabled: bool,
    #[serde(default)]
    pub tier2_disabled_reason: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioStateDto {
    #[serde(default)]
    pub schema_version: Option<String>,
    #[serde(default)]
    pub active_theme_release: Option<StudioReleaseDto>,
    #[serde(default)]
    pub active_widget_releases: Vec<StudioReleaseDto>,
    #[serde(default)]
    pub lkg_theme_release: Option<StudioReleaseDto>,
    #[serde(default)]
    pub revocation_epoch: u64,
    #[serde(default)]
    pub quarantine_events: Vec<StudioQuarantineEventDto>,
    #[serde(default)]
    pub policy: StudioPolicyDto,
}
