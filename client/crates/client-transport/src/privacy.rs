//! Typed wire DTOs for the CAMP-K Phase K2 / R16 Privacy Lifecycle API (`/v1/privacy/*`).
//!
//! Aligned 1-to-1 with `backend/migrations/0071_camp_k2_privacy_lifecycle.up.sql`
//! and the `/v1/privacy/*` REST endpoints:
//! - `GET  /v1/privacy/inventory`
//! - `GET  /v1/privacy/jobs`
//! - `GET  /v1/privacy/jobs/{job_id}`
//! - `POST /v1/privacy/dsar/export`
//! - `POST /v1/privacy/dsar/{job_id}/cancel`
//! - `GET  /v1/privacy/dsar/{job_id}/download`
//! - `POST /v1/privacy/erasure/preview`
//! - `POST /v1/privacy/erasure/{job_id}/confirm`
//! - `POST /v1/privacy/erasure/{job_id}/retry`
//! - `GET  /v1/privacy/legal-holds`
//! - `POST /v1/privacy/legal-holds`
//! - `POST /v1/privacy/legal-holds/{hold_id}/release`
//! - `GET  /v1/privacy/retention-policies`
//! - `PUT  /v1/privacy/retention-policies`
//! - `POST /v1/privacy/retention-gc/run`
//!
//! Pure serde structs — compiles on all targets (`x86_64`, `wasm32-unknown-unknown`,
//! `aarch64-apple-ios`, Android) with zero OS-specific dependencies.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt;

/// Minimum allowed retention period in days (matches `privacy_retention_policies` CHECK constraint).
pub const PRIVACY_MIN_RETENTION_DAYS: u32 = 1;
/// Maximum allowed retention period in days (matches `privacy_retention_policies` CHECK constraint).
pub const PRIVACY_MAX_RETENTION_DAYS: u32 = 3650;

const fn default_true() -> bool {
    true
}

/// Scope level targeted by a privacy job, legal hold, or inventory query.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacySubjectType {
    User,
    Workspace,
    Tenant,
}

/// Kind of durable privacy lifecycle job recorded in `agent.privacy_jobs`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyJobKind {
    DsarExport,
    Erasure,
    RetentionGc,
}

/// Lifecycle state of a privacy job recorded in `agent.privacy_jobs`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyJobStatus {
    Previewed,
    Queued,
    Running,
    Completed,
    Partial,
    Cancelled,
    BlockedLegalHold,
    Failed,
}

impl PrivacyJobStatus {
    /// Canonical wire string representation matching backend `agent.privacy_jobs.status`.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Previewed => "previewed",
            Self::Queued => "queued",
            Self::Running => "running",
            Self::Completed => "completed",
            Self::Partial => "partial",
            Self::Cancelled => "cancelled",
            Self::BlockedLegalHold => "blocked_legal_hold",
            Self::Failed => "failed",
        }
    }
}

/// Governed data category matching `agent.privacy_retention_policies.data_category`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyDataCategory {
    Messages,
    Runs,
    DomainEvents,
    Artifacts,
    Memories,
    AuditLogs,
    PrivacyJobs,
}

/// Summary of a durable privacy job (`GET /v1/privacy/jobs`, `GET /v1/privacy/jobs/{job_id}`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyJobSummary {
    #[serde(alias = "jobId", alias = "job_id")]
    pub id: String,
    pub kind: PrivacyJobKind,
    #[serde(alias = "subject_type")]
    pub subject_type: PrivacySubjectType,
    #[serde(alias = "subject_id")]
    pub subject_id: String,
    pub status: PrivacyJobStatus,
    #[serde(default, alias = "preview_json")]
    pub preview: Value,
    #[serde(default, alias = "receipt_json")]
    pub receipt: Value,
    #[serde(default, alias = "error_code")]
    pub error_code: Option<String>,
    #[serde(default, alias = "created_by")]
    pub created_by: Option<String>,
    #[serde(default, alias = "created_at")]
    pub created_at: Option<String>,
    #[serde(default, alias = "started_at")]
    pub started_at: Option<String>,
    #[serde(default, alias = "completed_at")]
    pub completed_at: Option<String>,
}

/// `GET /v1/privacy/jobs` response envelope.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyJobsListResponse {
    #[serde(default, alias = "items")]
    pub jobs: Vec<PrivacyJobSummary>,
}

/// `GET /v1/privacy/jobs/{job_id}` response envelope.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyJobDetailResponse {
    pub job: PrivacyJobSummary,
}

/// Summary of a legal hold (`GET /v1/privacy/legal-holds`, `POST /v1/privacy/legal-holds`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LegalHoldSummary {
    #[serde(alias = "holdId", alias = "hold_id")]
    pub id: String,
    #[serde(alias = "subject_type")]
    pub subject_type: PrivacySubjectType,
    #[serde(alias = "subject_id")]
    pub subject_id: String,
    pub reason: String,
    #[serde(default, alias = "placed_by")]
    pub placed_by: Option<String>,
    #[serde(default, alias = "placed_at")]
    pub placed_at: Option<String>,
    #[serde(default, alias = "released_at")]
    pub released_at: Option<String>,
    #[serde(default, alias = "released_by")]
    pub released_by: Option<String>,
}

impl LegalHoldSummary {
    /// Returns `true` when the legal hold has not been released.
    #[must_use]
    pub fn is_active(&self) -> bool {
        self.released_at.is_none()
    }
}

/// `GET /v1/privacy/legal-holds` response envelope.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LegalHoldsListResponse {
    #[serde(default, alias = "legal_holds", alias = "holds", alias = "items")]
    pub legal_holds: Vec<LegalHoldSummary>,
}

/// `POST /v1/privacy/legal-holds` request body.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CreateLegalHoldRequest {
    pub subject_type: PrivacySubjectType,
    pub subject_id: String,
    pub reason: String,
}

/// `POST /v1/privacy/legal-holds/{hold_id}/release` response envelope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReleaseLegalHoldResponse {
    #[serde(alias = "legal_hold")]
    pub legal_hold: LegalHoldSummary,
}

/// Summary of a per-category retention policy (`GET/PUT /v1/privacy/retention-policies`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetentionPolicySummary {
    #[serde(default)]
    pub id: Option<String>,
    #[serde(alias = "data_category")]
    pub data_category: PrivacyDataCategory,
    #[serde(alias = "retention_days")]
    pub retention_days: u32,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default, alias = "updated_by")]
    pub updated_by: Option<String>,
    #[serde(default, alias = "updated_at")]
    pub updated_at: Option<String>,
}

/// `GET /v1/privacy/retention-policies` response envelope.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetentionPoliciesListResponse {
    #[serde(
        default,
        alias = "retentionPolicies",
        alias = "retention_policies",
        alias = "items"
    )]
    pub policies: Vec<RetentionPolicySummary>,
}

/// `PUT /v1/privacy/retention-policies` request body.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateRetentionPolicyRequest {
    pub data_category: PrivacyDataCategory,
    pub retention_days: u32,
    pub enabled: bool,
}

/// `POST /v1/privacy/retention-gc/run` request body.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunRetentionGcRequest {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub batch_limit: Option<u32>,
}

/// `POST /v1/privacy/retention-gc/run` response.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunRetentionGcResponse {
    #[serde(default, alias = "job_id", alias = "id")]
    pub job_id: Option<String>,
    #[serde(default)]
    pub status: Option<PrivacyJobStatus>,
    #[serde(default, alias = "deleted_counts")]
    pub deleted_counts: BTreeMap<String, u64>,
    #[serde(default, alias = "total_deleted_rows")]
    pub total_deleted_rows: u64,
    #[serde(default)]
    pub deferred: bool,
    #[serde(default, alias = "retry_after_s")]
    pub retry_after_s: Option<u64>,
    #[serde(default, alias = "skipped_legal_hold")]
    pub skipped_legal_hold: bool,
}

/// Single category entry inside `GET /v1/privacy/inventory`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyInventoryCategory {
    #[serde(alias = "data_category")]
    pub data_category: PrivacyDataCategory,
    #[serde(default, alias = "record_count")]
    pub record_count: u64,
    #[serde(default, alias = "retention_days")]
    pub retention_days: Option<u32>,
}

/// `GET /v1/privacy/inventory` response.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyInventoryResponse {
    #[serde(default, alias = "tenant_id")]
    pub tenant_id: Option<String>,
    #[serde(default, alias = "subject_type")]
    pub subject_type: Option<PrivacySubjectType>,
    #[serde(default, alias = "subject_id")]
    pub subject_id: Option<String>,
    #[serde(default, alias = "inventory")]
    pub categories: Vec<PrivacyInventoryCategory>,
    #[serde(default, alias = "active_legal_hold_count")]
    pub active_legal_hold_count: usize,
    #[serde(default, alias = "generated_at")]
    pub generated_at: Option<String>,
}

/// `POST /v1/privacy/dsar/export` request body.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DsarExportRequest {
    pub subject_type: PrivacySubjectType,
    pub subject_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub categories: Option<Vec<PrivacyDataCategory>>,
}

/// `POST /v1/privacy/dsar/export` response (supports both async `queued`/`running` and completed jobs).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DsarExportResponse {
    #[serde(alias = "job_id", alias = "id")]
    pub job_id: String,
    pub status: PrivacyJobStatus,
    #[serde(alias = "subject_type")]
    pub subject_type: PrivacySubjectType,
    #[serde(alias = "subject_id")]
    pub subject_id: String,
    #[serde(default, alias = "progress_pct")]
    pub progress_pct: Option<u8>,
    #[serde(default)]
    pub cancelable: bool,
    #[serde(default, alias = "bundle_sha256")]
    pub bundle_sha256: Option<String>,
    #[serde(default, alias = "download_url")]
    pub download_url: Option<String>,
    #[serde(default, alias = "record_counts")]
    pub record_counts: BTreeMap<String, u64>,
    #[serde(default, alias = "created_at")]
    pub created_at: Option<String>,
}

/// `POST /v1/privacy/dsar/{job_id}/cancel` response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DsarCancelResponse {
    #[serde(alias = "job_id", alias = "id")]
    pub job_id: String,
    pub status: PrivacyJobStatus,
    #[serde(default, alias = "cancelled_at")]
    pub cancelled_at: Option<String>,
    #[serde(default)]
    pub message: Option<String>,
}

/// `GET /v1/privacy/dsar/{job_id}/download` response metadata/payload.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DsarDownloadResponse {
    #[serde(alias = "job_id", alias = "id")]
    pub job_id: String,
    #[serde(default, alias = "bundle_sha256")]
    pub bundle_sha256: Option<String>,
    #[serde(default, alias = "download_url")]
    pub download_url: Option<String>,
    #[serde(default, alias = "content_type")]
    pub content_type: Option<String>,
    #[serde(default, alias = "bytes_size")]
    pub bytes_size: Option<u64>,
    #[serde(default)]
    pub bundle: Option<Value>,
}

/// `POST /v1/privacy/erasure/preview` request body.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ErasurePreviewRequest {
    pub subject_type: PrivacySubjectType,
    pub subject_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub categories: Option<Vec<PrivacyDataCategory>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// `POST /v1/privacy/erasure/preview` response.
///
/// Manual `Debug` redacts `confirm_token` so one-time erasure confirmation tokens
/// cannot leak into logs or crash dumps.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ErasurePreviewResponse {
    #[serde(alias = "job_id", alias = "id")]
    pub job_id: String,
    pub status: PrivacyJobStatus,
    #[serde(alias = "subject_type")]
    pub subject_type: PrivacySubjectType,
    #[serde(alias = "subject_id")]
    pub subject_id: String,
    #[serde(default, alias = "confirm_token")]
    pub confirm_token: Option<String>,
    #[serde(default, alias = "blocked_by_legal_hold")]
    pub blocked_by_legal_hold: bool,
    #[serde(default, alias = "blocking_hold_ids")]
    pub blocking_hold_ids: Vec<String>,
    #[serde(default, alias = "active_legal_holds")]
    pub active_legal_holds: Vec<LegalHoldSummary>,
    #[serde(default, alias = "estimated_counts")]
    pub estimated_counts: BTreeMap<String, u64>,
    #[serde(default, alias = "expires_at")]
    pub expires_at: Option<String>,
}

impl fmt::Debug for ErasurePreviewResponse {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ErasurePreviewResponse")
            .field("job_id", &self.job_id)
            .field("status", &self.status)
            .field("subject_type", &self.subject_type)
            .field("subject_id", &self.subject_id)
            .field(
                "confirm_token",
                &self.confirm_token.as_ref().map(|_| "<REDACTED>"),
            )
            .field("blocked_by_legal_hold", &self.blocked_by_legal_hold)
            .field("blocking_hold_ids", &self.blocking_hold_ids)
            .field("active_legal_holds", &self.active_legal_holds)
            .field("estimated_counts", &self.estimated_counts)
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

/// `POST /v1/privacy/erasure/{job_id}/confirm` request body.
///
/// Manual `Debug` redacts `confirm_token`.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ErasureConfirmRequest {
    #[serde(alias = "confirm_token")]
    pub confirm_token: String,
}

impl fmt::Debug for ErasureConfirmRequest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ErasureConfirmRequest")
            .field("confirm_token", &"<REDACTED>")
            .finish()
    }
}

/// `POST /v1/privacy/erasure/{job_id}/confirm` and `POST /v1/privacy/erasure/{job_id}/retry` response.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ErasureConfirmResponse {
    #[serde(alias = "job_id", alias = "id")]
    pub job_id: String,
    pub status: PrivacyJobStatus,
    #[serde(default, alias = "receipt_json")]
    pub receipt: Value,
    #[serde(default)]
    pub retryable: bool,
    #[serde(default, alias = "failed_stores")]
    pub failed_stores: Vec<String>,
    #[serde(default, alias = "blocked_by_legal_hold")]
    pub blocked_by_legal_hold: bool,
    #[serde(default, alias = "error_code")]
    pub error_code: Option<String>,
    #[serde(default, alias = "completed_at")]
    pub completed_at: Option<String>,
}
