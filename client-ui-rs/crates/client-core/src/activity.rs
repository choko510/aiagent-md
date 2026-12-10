use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Default maximum in-memory artifact preview size (10 MiB).
pub const DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES: u64 = 10 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActivityFilter {
    #[default]
    All,
    Running,
    Watch,
    Approval,
    Completed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActivityItemKind {
    Run,
    Watch,
    Approval,
    Completed,
    System,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivityItem {
    pub id: String,
    pub kind: ActivityItemKind,
    pub title: String,
    pub status: String,
    pub created_at: String,
    pub task_id: Option<String>,
    pub channel_id: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActivityBadgeCounts {
    pub pending_approvals: u32,
    pub running_runs: u32,
    pub active_watches: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WatchStatus {
    Active,
    Paused,
    Retired,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WatchItem {
    pub watch_id: String,
    pub title: String,
    pub status: WatchStatus,
    pub last_triggered_at: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunStatus {
    Queued,
    Running,
    Paused,
    Completed,
    Partial,
    Failed,
    Cancelled,
    Expired,
    BudgetExhausted,
    Unknown,
}

impl RunStatus {
    /// Parses backend or SSE run status strings (case-insensitive) into the canonical
    /// `RunStatus`, covering all backend terminal states (`SUCCEEDED`, `PARTIAL`, `FAILED`,
    /// `CANCELLED`, `EXPIRED`, `BUDGET_EXHAUSTED`) and legacy aliases.
    #[must_use]
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_uppercase().as_str() {
            "QUEUED" | "PENDING" => Self::Queued,
            "RUNNING" | "IN_PROGRESS" | "STREAMING" | "CANCELLING" | "CANCELING" => Self::Running,
            "PAUSED" | "WAITING_APPROVAL" | "AWAITING_APPROVAL" => Self::Paused,
            "SUCCEEDED" | "COMPLETED" | "DONE" => Self::Completed,
            "PARTIAL" => Self::Partial,
            "FAILED" | "ERROR" => Self::Failed,
            "CANCELLED" | "CANCELED" => Self::Cancelled,
            "EXPIRED" | "TIMED_OUT" | "TIMEOUT" => Self::Expired,
            "BUDGET_EXHAUSTED" => Self::BudgetExhausted,
            _ => Self::Unknown,
        }
    }

    #[must_use]
    pub const fn is_terminal(self) -> bool {
        matches!(
            self,
            Self::Completed
                | Self::Partial
                | Self::Failed
                | Self::Cancelled
                | Self::Expired
                | Self::BudgetExhausted
        )
    }

    #[must_use]
    pub const fn as_canonical_str(self) -> &'static str {
        match self {
            Self::Queued => "QUEUED",
            Self::Running => "RUNNING",
            Self::Paused => "PAUSED",
            Self::Completed => "SUCCEEDED",
            Self::Partial => "PARTIAL",
            Self::Failed => "FAILED",
            Self::Cancelled => "CANCELLED",
            Self::Expired => "EXPIRED",
            Self::BudgetExhausted => "BUDGET_EXHAUSTED",
            Self::Unknown => "UNKNOWN",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunItem {
    pub run_id: String,
    pub task_id: String,
    pub status: RunStatus,
    pub started_at: String,
    pub updated_at: String,
}

/// Fail-closed approval lifecycle state.
///
/// Transport failures, timeouts, or expired deadlines NEVER produce a fake
/// `Approved` or `Rejected` state; they transition to `Expired`, `TimedOut`, or
/// `UnknownRequiresReconcile`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalStatus {
    Pending,
    Submitting,
    Approved,
    Rejected,
    Expired,
    TimedOut,
    UnknownRequiresReconcile,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalItem {
    pub approval_id: String,
    pub task_id: String,
    pub summary: String,
    pub request_sha256: String,
    pub record_version: u64,
    pub goal_revision: u64,
    pub expires_at_ms: Option<u64>,
    pub status: ApprovalStatus,
    pub idempotency_key: Option<String>,
    pub last_error: Option<String>,
}

impl ApprovalItem {
    /// Returns `true` only when the approval is still `Pending` and not expired.
    #[must_use]
    pub fn is_actionable(&self, now_ms: u64) -> bool {
        if self.status != ApprovalStatus::Pending {
            return false;
        }
        self.expires_at_ms.is_none_or(|exp| now_ms < exp)
    }

    pub fn expire_if_past(&mut self, now_ms: u64) -> bool {
        if matches!(
            self.status,
            ApprovalStatus::Pending | ApprovalStatus::Submitting
        ) && self.expires_at_ms.is_some_and(|exp| now_ms >= exp)
        {
            self.status = ApprovalStatus::Expired;
            self.last_error = Some("approval expired before confirmation".to_owned());
            return true;
        }
        false
    }

    pub fn mark_timed_out(&mut self, reason: String) {
        if !matches!(
            self.status,
            ApprovalStatus::Approved | ApprovalStatus::Rejected
        ) {
            self.status = ApprovalStatus::TimedOut;
            self.last_error = Some(reason);
        }
    }

    pub fn mark_unknown_requires_reconcile(&mut self, reason: String) {
        if !matches!(
            self.status,
            ApprovalStatus::Approved | ApprovalStatus::Rejected
        ) {
            self.status = ApprovalStatus::UnknownRequiresReconcile;
            self.last_error = Some(reason);
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactPreviewState {
    #[default]
    NotLoaded,
    Loading,
    Loaded {
        mime_type: String,
        bytes: Vec<u8>,
    },
    TooLarge {
        byte_length: u64,
        max_bytes: u64,
    },
    Error {
        reason: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactDownloadState {
    #[default]
    Idle,
    Downloading {
        downloaded_bytes: u64,
        total_bytes: Option<u64>,
    },
    Completed,
    Failed {
        reason: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactItem {
    pub artifact_id: String,
    pub file_name: String,
    pub mime_type: String,
    pub byte_length: u64,
    pub preview_state: ArtifactPreviewState,
    pub download_state: ArtifactDownloadState,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NotificationItem {
    pub id: String,
    pub title: String,
    pub body: String,
    pub read: bool,
    pub created_at: String,
}

/// Workspace-scoped activity feed, watches, runs, fail-closed approvals, artifacts, and notifications.
#[derive(Debug, Clone)]
pub struct WorkspaceActivityState {
    pub filter: ActivityFilter,
    pub badge_counts: ActivityBadgeCounts,
    pub feed: Vec<ActivityItem>,
    pub watches: BTreeMap<String, WatchItem>,
    pub runs: BTreeMap<String, RunItem>,
    pub approvals: BTreeMap<String, ApprovalItem>,
    pub artifacts: BTreeMap<String, ArtifactItem>,
    pub max_artifact_preview_bytes: u64,
    pub notifications: Vec<NotificationItem>,
}

impl Default for WorkspaceActivityState {
    fn default() -> Self {
        Self {
            filter: ActivityFilter::All,
            badge_counts: ActivityBadgeCounts::default(),
            feed: Vec::new(),
            watches: BTreeMap::new(),
            runs: BTreeMap::new(),
            approvals: BTreeMap::new(),
            artifacts: BTreeMap::new(),
            max_artifact_preview_bytes: DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES,
            notifications: Vec::new(),
        }
    }
}

impl WorkspaceActivityState {
    pub fn upsert_approval(&mut self, item: ApprovalItem) {
        self.approvals.insert(item.approval_id.clone(), item);
        self.recompute_badges();
    }

    pub fn tick_expirations(&mut self, now_ms: u64) -> usize {
        let mut expired_count = 0;
        for approval in self.approvals.values_mut() {
            if approval.expire_if_past(now_ms) {
                expired_count += 1;
            }
        }
        if expired_count > 0 {
            self.recompute_badges();
        }
        expired_count
    }

    /// Loads an artifact preview only if within `max_artifact_preview_bytes`.
    pub fn apply_artifact_preview(&mut self, artifact_id: &str, mime_type: String, bytes: Vec<u8>) {
        let max_bytes = self.max_artifact_preview_bytes;
        if let Some(artifact) = self.artifacts.get_mut(artifact_id) {
            let byte_length = bytes.len() as u64;
            if byte_length > max_bytes || artifact.byte_length > max_bytes {
                artifact.preview_state = ArtifactPreviewState::TooLarge {
                    byte_length: byte_length.max(artifact.byte_length),
                    max_bytes,
                };
            } else {
                artifact.preview_state = ArtifactPreviewState::Loaded { mime_type, bytes };
            }
        }
    }

    pub fn recompute_badges(&mut self) {
        self.badge_counts.pending_approvals = self
            .approvals
            .values()
            .filter(|a| a.status == ApprovalStatus::Pending)
            .count() as u32;
        self.badge_counts.running_runs = self
            .runs
            .values()
            .filter(|r| matches!(r.status, RunStatus::Queued | RunStatus::Running))
            .count() as u32;
        self.badge_counts.active_watches = self
            .watches
            .values()
            .filter(|w| w.status == WatchStatus::Active)
            .count() as u32;
    }

    pub fn purge(&mut self) {
        self.filter = ActivityFilter::All;
        self.badge_counts = ActivityBadgeCounts::default();
        self.feed.clear();
        self.watches.clear();
        self.runs.clear();
        self.approvals.clear();
        self.artifacts.clear();
        self.notifications.clear();
    }
}
