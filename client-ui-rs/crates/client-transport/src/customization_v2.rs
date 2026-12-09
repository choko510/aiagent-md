//! Typed route constants, path builders, and request/response DTOs for all
//! AI Customization Platform 2.0 `/v1/ui/v2/*` endpoints, aligned 100% with
//! `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py`.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

// ============================================================================
// Canonical `/v1/ui/v2/*` Route Constants & Path Builders
// ============================================================================

pub const ROUTE_UI_V2_STATE: &str = "/v1/ui/v2/state";
pub const ROUTE_UI_V2_REFERENCE_EXTENSIONS: &str = "/v1/ui/v2/reference-extensions";
pub const ROUTE_UI_V2_RELEASES: &str = "/v1/ui/v2/releases";
pub const ROUTE_UI_V2_INSTALLATIONS: &str = "/v1/ui/v2/state";
pub const ROUTE_UI_V2_COMPOSE: &str = "/v1/ui/v2/compose/preview";
pub const ROUTE_UI_V2_COMPOSE_PREVIEW: &str = "/v1/ui/v2/compose/preview";
pub const ROUTE_UI_V2_ACTIVATE: &str = "/v1/ui/v2/releases/{release_id}/activate";
pub const ROUTE_UI_V2_PROMOTE_LKG: &str = "/v1/ui/v2/lkg/promote";
pub const ROUTE_UI_V2_ROLLBACK: &str = "/v1/ui/v2/rollback";
pub const ROUTE_UI_V2_STUDIO_GENERATE: &str = "/v1/ui/v2/studio/generate";
pub const ROUTE_UI_V2_STUDIO_PATCH: &str = "/v1/ui/v2/studio/patch";
pub const ROUTE_UI_V2_IMPORT: &str = "/v1/ui/v2/releases/import";
pub const ROUTE_UI_V2_DEVICES_SYNC: &str = "/v1/ui/v2/devices/sync";
pub const ROUTE_UI_V2_MARKETPLACE_PUBLISH: &str = "/v1/ui/v2/marketplace/publish";
pub const ROUTE_UI_V2_MARKETPLACE_PACKAGES: &str = "/v1/ui/v2/marketplace/packages";
pub const ROUTE_UI_V2_CAPABILITIES_EXECUTE: &str = "/v1/ui/v2/capabilities/execute";

#[must_use]
pub fn route_ui_v2_release_approve(release_id: &str) -> String {
    format!("/v1/ui/v2/releases/{release_id}/approve")
}

#[must_use]
pub fn route_ui_v2_release_activate(release_id: &str) -> String {
    format!("/v1/ui/v2/releases/{release_id}/activate")
}

#[must_use]
pub fn route_ui_v2_extension_disable(ext_id: &str) -> String {
    format!("/v1/ui/v2/extensions/{ext_id}/disable")
}

#[must_use]
pub fn route_ui_v2_release_disable(ext_id: &str) -> String {
    route_ui_v2_extension_disable(ext_id)
}

#[must_use]
pub fn route_ui_v2_extension_quarantine(ext_id: &str) -> String {
    format!("/v1/ui/v2/extensions/{ext_id}/quarantine")
}

#[must_use]
pub fn route_ui_v2_release_quarantine(ext_id: &str) -> String {
    route_ui_v2_extension_quarantine(ext_id)
}

#[must_use]
pub fn route_ui_v2_release_revoke(release_id: &str) -> String {
    format!("/v1/ui/v2/releases/{release_id}/revoke")
}

#[must_use]
pub fn route_ui_v2_release_export(release_id: &str) -> String {
    format!("/v1/ui/v2/releases/{release_id}/export")
}

#[must_use]
pub fn route_ui_v2_sync_device(_device_id: &str) -> String {
    ROUTE_UI_V2_DEVICES_SYNC.to_string()
}

#[must_use]
pub fn route_ui_v2_kv_list(ext_id: &str) -> String {
    format!("/v1/ui/v2/kv/{ext_id}")
}

#[must_use]
pub fn route_ui_v2_extension_storage_key(ext_id: &str, key: &str) -> String {
    format!("/v1/ui/v2/kv/{ext_id}/{key}")
}

#[must_use]
pub fn route_ui_v2_marketplace_install(package_id: &str) -> String {
    format!("/v1/ui/v2/marketplace/packages/{package_id}/install")
}

// ============================================================================
// Platform 2.0 DTOs
// ============================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceConfigHeadDto {
    pub config_revision: u64,
    pub revocation_epoch: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active_snapshot_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lkg_snapshot_id: Option<String>,
    pub host_policy_version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionInstallationDto {
    pub extension_id: String,
    pub package_kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active_release_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lkg_release_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub previous_release_id: Option<String>,
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pinned_version: Option<String>,
    pub auto_update_policy: String,
    pub install_source: String,
    #[serde(default)]
    pub quarantined: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub quarantine_reason: Option<String>,
    #[serde(default)]
    pub crash_count: u32,
    pub revision: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigSnapshotDto {
    pub id: String,
    pub parent_revision: u64,
    pub config_revision: u64,
    pub snapshot_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub theme_release_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub theme_sha256: Option<String>,
    #[serde(default)]
    pub active_releases: Vec<Value>,
    #[serde(default)]
    pub composition_plan: Value,
    #[serde(default)]
    pub diagnostics: Vec<CompositionDiagnosticDto>,
    pub host_policy_version: String,
    pub revocation_epoch: u64,
    pub status: String,
    pub is_lkg: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CompositionDiagnosticDto {
    pub severity: String,
    pub category: String,
    pub code: String,
    pub message: String,
    #[serde(default)]
    pub extensions: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub suggested_resolution: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlatformV2StateDto {
    pub head: WorkspaceConfigHeadDto,
    #[serde(default)]
    pub installations: Vec<ExtensionInstallationDto>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active_snapshot: Option<ConfigSnapshotDto>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lkg_snapshot: Option<ConfigSnapshotDto>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ComposeV2Request {
    pub platform: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub viewport_width_px: Option<u32>,
    #[serde(default)]
    pub release_ids: Vec<String>,
    #[serde(default)]
    pub exclusive_owners: BTreeMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ComposeV2Response {
    pub config_revision: u64,
    pub snapshot_sha256: String,
    pub can_auto_activate: bool,
    pub has_blocked: bool,
    pub has_user_decision: bool,
    #[serde(default)]
    pub diagnostics: Vec<CompositionDiagnosticDto>,
    #[serde(default)]
    pub composition_plan: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivateV2Request {
    pub expected_artifact_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_config_revision: Option<u64>,
    #[serde(default)]
    pub exclusive_owners: BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PromoteLkgV2Request {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_config_revision: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RollbackV2Request {
    pub confirm_reauth: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_revision: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_config_revision: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioV2GenerateRequest {
    pub package_kind: String,
    pub prompt: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub extension_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_slot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub requested_capabilities: Option<Vec<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioV2PatchRequest {
    pub base_release_id: String,
    pub expected_base_artifact_sha256: String,
    pub prompt: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub add_capabilities: Option<Vec<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioV2GenerateResponse {
    pub draft_id: String,
    pub release_id: String,
    pub extension_id: String,
    pub version: String,
    pub status: String,
    pub artifact_sha256: String,
    #[serde(default)]
    pub requested_capabilities: Vec<String>,
    #[serde(default)]
    pub diagnostics: Vec<CompositionDiagnosticDto>,
    pub manifest: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReleaseApproveV2Request {
    pub expected_artifact_sha256: String,
    #[serde(default)]
    pub approved_capabilities: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReleaseReasonV2Request {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_config_revision: Option<u64>,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReleaseExportV2Response {
    pub extension_id: String,
    pub version: String,
    pub package_kind: String,
    pub artifact_sha256: String,
    pub manifest: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportExtensionV2Request {
    pub package_kind: String,
    pub manifest: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_artifact_sha256: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceSyncV2Request {
    pub device_id: String,
    pub platform: String,
    pub applied_config_revision: u64,
    pub applied_revocation_epoch: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub applied_snapshot_id: Option<String>,
    pub safe_mode_active: bool,
    #[serde(default)]
    pub device_overrides: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceSyncV2Response {
    pub device_id: String,
    pub desired_config_revision: u64,
    pub desired_revocation_epoch: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub desired_snapshot: Option<ConfigSnapshotDto>,
    #[serde(default)]
    pub revoked_release_ids: Vec<String>,
    #[serde(default)]
    pub revoked_artifact_hashes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionStoragePutRequest {
    pub value: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_revision: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionStorageEntryDto {
    pub extension_id: String,
    pub storage_key: String,
    pub value: Value,
    pub revision: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MarketplacePackageV2Dto {
    pub id: String,
    pub extension_id: String,
    pub version: String,
    pub package_kind: String,
    pub visibility: String,
    pub publisher: String,
    pub license: String,
    pub artifact_sha256: String,
    #[serde(default)]
    pub manifest: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub published_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilityExecuteV2Request {
    pub extension_id: String,
    pub release_sha256: String,
    pub capability_id: String,
    pub revocation_epoch: u64,
    #[serde(default)]
    pub payload: Value,
    #[serde(default)]
    pub user_confirmed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idempotency_key: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_binding_sha256: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilityExecuteV2Response {
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(default)]
    pub retry_allowed: bool,
}
