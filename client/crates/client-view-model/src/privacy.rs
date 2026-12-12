//! Renderer-agnostic ViewModel state & action machine for CAMP-K Phase K2 / R16
//! Privacy Lifecycle Controls (`/v1/privacy/*`).
//!
//! Enforces a strict two-step erasure workflow (preview -> explicit irreversibility
//! acknowledgment + confirmation phrase -> confirm with server-issued one-time token)
//! so no UI target (`egui`, Web WASM, Android, iOS) can ever trigger a one-click
//! destructive delete.

use crate::markdown::HtmlEscaped;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt::{self, Write as _};

/// Minimum allowed retention period in days (matches backend `privacy_retention_policies`).
pub const MIN_RETENTION_DAYS: u32 = 1;
/// Maximum allowed retention period in days (matches backend `privacy_retention_policies`).
pub const MAX_RETENTION_DAYS: u32 = 3650;
/// Explicit confirmation phrase required alongside irreversibility acknowledgment before
/// confirming permanent erasure.
pub const ERASURE_CONFIRMATION_PHRASE: &str = "ERASE";
/// Explanation displayed to non-admin `member` users when admin privacy controls are gated.
pub const PRIVACY_ADMIN_GATE_MESSAGE: &str = "Admin or compliance role required to modify retention policies, manage legal holds, or trigger retention GC.";

/// Visual badge tone for privacy job & legal hold indicators across platforms.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyBadgeTone {
    Success,
    Neutral,
    Info,
    Warning,
    Danger,
}

/// View-layer representation of a privacy job row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyJobItemViewModel {
    pub id: String,
    pub kind: String,
    pub subject_type: String,
    pub subject_id: String,
    pub status: String,
    pub badge_tone: PrivacyBadgeTone,
    pub error_code: Option<String>,
    pub created_at: Option<String>,
    pub completed_at: Option<String>,
}

impl PrivacyJobItemViewModel {
    /// Derives a consistent badge tone for a backend privacy job status string.
    #[must_use]
    pub fn tone_for_status(status: &str) -> PrivacyBadgeTone {
        match status {
            "completed" => PrivacyBadgeTone::Success,
            "previewed" | "queued" | "running" => PrivacyBadgeTone::Info,
            "blocked_legal_hold" | "partial" => PrivacyBadgeTone::Warning,
            "failed" => PrivacyBadgeTone::Danger,
            "cancelled" => PrivacyBadgeTone::Neutral,
            _ => PrivacyBadgeTone::Neutral,
        }
    }
}

/// View-layer representation of a legal hold row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LegalHoldItemViewModel {
    pub id: String,
    pub subject_type: String,
    pub subject_id: String,
    pub reason: String,
    pub placed_at: Option<String>,
    pub released_at: Option<String>,
    pub active: bool,
    pub badge_tone: PrivacyBadgeTone,
}

/// View-layer representation of a data category retention policy row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetentionPolicyItemViewModel {
    pub data_category: String,
    pub retention_days: u32,
    pub enabled: bool,
    pub updated_at: Option<String>,
}

/// Structured input for [`PrivacyViewModelState::apply_erasure_preview`].
///
/// Manual `Debug` redacts `confirm_token` so one-time erasure tokens never leak into logs.
#[derive(Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ErasurePreviewInput {
    pub job_id: String,
    pub subject_type: String,
    pub subject_id: String,
    pub blocked_by_legal_hold: bool,
    pub blocking_hold_ids: Vec<String>,
    pub confirm_token: Option<String>,
    pub estimated_counts: BTreeMap<String, u64>,
}

impl fmt::Debug for ErasurePreviewInput {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ErasurePreviewInput")
            .field("job_id", &self.job_id)
            .field("subject_type", &self.subject_type)
            .field("subject_id", &self.subject_id)
            .field("blocked_by_legal_hold", &self.blocked_by_legal_hold)
            .field("blocking_hold_ids", &self.blocking_hold_ids)
            .field(
                "confirm_token",
                &self.confirm_token.as_ref().map(|_| "<REDACTED>"),
            )
            .field("estimated_counts", &self.estimated_counts)
            .finish()
    }
}

/// DSAR export workflow state (supports async `queued`/`running`, `cancelled`, and `completed`).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "state")]
pub enum DsarExportViewState {
    #[default]
    Idle,
    Submitting {
        subject_type: String,
        subject_id: String,
    },
    InProgress {
        job_id: String,
        status: String,
        progress_pct: Option<u8>,
        cancelable: bool,
    },
    Ready {
        job_id: String,
        status: String,
        bundle_sha256: Option<String>,
        download_url: Option<String>,
    },
    Cancelled {
        job_id: String,
    },
    Failed {
        error: String,
    },
}

/// Two-step erasure preview + explicit confirmation + durable partial/retry state machine.
///
/// Manual `Debug` redacts `confirm_token` when in `AwaitingExplicitConfirmation`.
#[derive(Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "state")]
pub enum ErasureWorkflowState {
    #[default]
    Idle,
    PreviewLoading {
        subject_type: String,
        subject_id: String,
    },
    PreviewBlockedByLegalHold {
        job_id: String,
        subject_type: String,
        subject_id: String,
        blocking_hold_ids: Vec<String>,
    },
    AwaitingExplicitConfirmation {
        job_id: String,
        subject_type: String,
        subject_id: String,
        confirm_token: String,
        estimated_counts: BTreeMap<String, u64>,
        total_estimated_records: u64,
        acknowledged_irreversible: bool,
        confirmation_text: String,
    },
    Confirming {
        job_id: String,
    },
    PartialFailure {
        job_id: String,
        completed_summary: String,
        failed_stores: Vec<String>,
        retryable: bool,
    },
    Completed {
        job_id: String,
        receipt_summary: String,
    },
    Failed {
        job_id: Option<String>,
        error: String,
    },
}

impl fmt::Debug for ErasureWorkflowState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Idle => f.write_str("Idle"),
            Self::PreviewLoading {
                subject_type,
                subject_id,
            } => f
                .debug_struct("PreviewLoading")
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .finish(),
            Self::PreviewBlockedByLegalHold {
                job_id,
                subject_type,
                subject_id,
                blocking_hold_ids,
            } => f
                .debug_struct("PreviewBlockedByLegalHold")
                .field("job_id", job_id)
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .field("blocking_hold_ids", blocking_hold_ids)
                .finish(),
            Self::AwaitingExplicitConfirmation {
                job_id,
                subject_type,
                subject_id,
                confirm_token: _,
                estimated_counts,
                total_estimated_records,
                acknowledged_irreversible,
                confirmation_text,
            } => f
                .debug_struct("AwaitingExplicitConfirmation")
                .field("job_id", job_id)
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .field("confirm_token", &"<REDACTED>")
                .field("estimated_counts", estimated_counts)
                .field("total_estimated_records", total_estimated_records)
                .field("acknowledged_irreversible", acknowledged_irreversible)
                .field("confirmation_text", confirmation_text)
                .finish(),
            Self::Confirming { job_id } => f
                .debug_struct("Confirming")
                .field("job_id", job_id)
                .finish(),
            Self::PartialFailure {
                job_id,
                completed_summary,
                failed_stores,
                retryable,
            } => f
                .debug_struct("PartialFailure")
                .field("job_id", job_id)
                .field("completed_summary", completed_summary)
                .field("failed_stores", failed_stores)
                .field("retryable", retryable)
                .finish(),
            Self::Completed {
                job_id,
                receipt_summary,
            } => f
                .debug_struct("Completed")
                .field("job_id", job_id)
                .field("receipt_summary", receipt_summary)
                .finish(),
            Self::Failed { job_id, error } => f
                .debug_struct("Failed")
                .field("job_id", job_id)
                .field("error", error)
                .finish(),
        }
    }
}

/// Outbound intent emitted by [`PrivacyViewModelState`] for the runtime/transport layer to execute.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum PrivacyActionIntent {
    RefreshAll,
    TriggerDsarExport {
        subject_type: String,
        subject_id: String,
    },
    CancelDsarExport {
        job_id: String,
    },
    DownloadDsarExport {
        job_id: String,
        download_url: String,
    },
    PreviewErasure {
        subject_type: String,
        subject_id: String,
        reason: Option<String>,
    },
    ConfirmErasure {
        job_id: String,
        confirm_token: String,
    },
    RetryErasure {
        job_id: String,
    },
    UpdateRetentionPolicy {
        data_category: String,
        retention_days: u32,
        enabled: bool,
    },
    PlaceLegalHold {
        subject_type: String,
        subject_id: String,
        reason: String,
    },
    ReleaseLegalHold {
        hold_id: String,
    },
    TriggerRetentionGc {
        batch_limit: Option<u32>,
    },
}

impl fmt::Debug for PrivacyActionIntent {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::RefreshAll => f.write_str("RefreshAll"),
            Self::TriggerDsarExport {
                subject_type,
                subject_id,
            } => f
                .debug_struct("TriggerDsarExport")
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .finish(),
            Self::CancelDsarExport { job_id } => f
                .debug_struct("CancelDsarExport")
                .field("job_id", job_id)
                .finish(),
            Self::DownloadDsarExport {
                job_id,
                download_url,
            } => f
                .debug_struct("DownloadDsarExport")
                .field("job_id", job_id)
                .field("download_url", download_url)
                .finish(),
            Self::PreviewErasure {
                subject_type,
                subject_id,
                reason,
            } => f
                .debug_struct("PreviewErasure")
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .field("reason", reason)
                .finish(),
            Self::ConfirmErasure {
                job_id,
                confirm_token: _,
            } => f
                .debug_struct("ConfirmErasure")
                .field("job_id", job_id)
                .field("confirm_token", &"<REDACTED>")
                .finish(),
            Self::RetryErasure { job_id } => f
                .debug_struct("RetryErasure")
                .field("job_id", job_id)
                .finish(),
            Self::UpdateRetentionPolicy {
                data_category,
                retention_days,
                enabled,
            } => f
                .debug_struct("UpdateRetentionPolicy")
                .field("data_category", data_category)
                .field("retention_days", retention_days)
                .field("enabled", enabled)
                .finish(),
            Self::PlaceLegalHold {
                subject_type,
                subject_id,
                reason,
            } => f
                .debug_struct("PlaceLegalHold")
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .field("reason", reason)
                .finish(),
            Self::ReleaseLegalHold { hold_id } => f
                .debug_struct("ReleaseLegalHold")
                .field("hold_id", hold_id)
                .finish(),
            Self::TriggerRetentionGc { batch_limit } => f
                .debug_struct("TriggerRetentionGc")
                .field("batch_limit", batch_limit)
                .finish(),
        }
    }
}

/// Domain validation errors returned when a UI action violates privacy lifecycle invariants.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyWorkflowError {
    EmptySubjectId,
    EmptyDataCategory,
    EmptyReason,
    EmptyHoldId,
    AdminRoleRequired,
    DsarNotCancelable,
    DsarNotReadyForDownload,
    PreviewRequiredBeforeConfirm,
    ExplicitAcknowledgmentRequired,
    ConfirmationTextMismatch { expected: String },
    ErasureNotRetryable,
    BlockedByActiveLegalHold { blocking_hold_ids: Vec<String> },
    InvalidRetentionDays { requested: u32, min: u32, max: u32 },
}

/// Mutable Privacy Control state owned by the client shell/runtime.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyViewModelState {
    pub loading: bool,
    pub error_banner: Option<String>,
    /// True only when the authenticated caller holds an admin/compliance privacy role.
    /// Defaults to `false` (fail-closed) so `member` users never see admin mutations enabled.
    pub is_privacy_admin: bool,
    pub jobs: Vec<PrivacyJobItemViewModel>,
    pub legal_holds: Vec<LegalHoldItemViewModel>,
    pub retention_policies: Vec<RetentionPolicyItemViewModel>,
    pub dsar_export: DsarExportViewState,
    pub erasure: ErasureWorkflowState,
    pub last_retention_gc_summary: Option<String>,
}

impl PrivacyViewModelState {
    /// Creates an empty, idle privacy view model state (non-admin by default).
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Sets whether the authenticated caller has privacy admin/compliance privileges.
    pub fn set_privacy_admin(&mut self, is_admin: bool) {
        self.is_privacy_admin = is_admin;
    }

    /// Replaces the displayed privacy jobs list.
    pub fn set_jobs(&mut self, jobs: Vec<PrivacyJobItemViewModel>) {
        self.jobs = jobs;
    }

    /// Replaces the displayed legal holds list.
    pub fn set_legal_holds(&mut self, holds: Vec<LegalHoldItemViewModel>) {
        self.legal_holds = holds;
    }

    /// Replaces the displayed retention policies list.
    pub fn set_retention_policies(&mut self, policies: Vec<RetentionPolicyItemViewModel>) {
        self.retention_policies = policies;
    }

    /// Triggers a DSAR export request intent for the given subject.
    pub fn trigger_dsar_export(
        &mut self,
        subject_type: impl Into<String>,
        subject_id: impl Into<String>,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        let subject_type = subject_type.into();
        let subject_id = subject_id.into();
        if subject_id.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptySubjectId);
        }
        self.dsar_export = DsarExportViewState::Submitting {
            subject_type: subject_type.clone(),
            subject_id: subject_id.clone(),
        };
        Ok(PrivacyActionIntent::TriggerDsarExport {
            subject_type,
            subject_id,
        })
    }

    /// Applies an async DSAR export progress update (`queued` or `running`).
    pub fn apply_dsar_export_progress(
        &mut self,
        job_id: impl Into<String>,
        status: impl Into<String>,
        progress_pct: Option<u8>,
        cancelable: bool,
    ) {
        self.dsar_export = DsarExportViewState::InProgress {
            job_id: job_id.into(),
            status: status.into(),
            progress_pct: progress_pct.map(|pct| pct.min(100)),
            cancelable,
        };
    }

    /// Requests cancellation of an in-flight cancelable DSAR export job.
    pub fn cancel_dsar_export(&mut self) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        match &self.dsar_export {
            DsarExportViewState::InProgress {
                job_id,
                cancelable: true,
                ..
            } => Ok(PrivacyActionIntent::CancelDsarExport {
                job_id: job_id.clone(),
            }),
            _ => Err(PrivacyWorkflowError::DsarNotCancelable),
        }
    }

    /// Applies a cancelled DSAR export state.
    pub fn apply_dsar_export_cancelled(&mut self, job_id: impl Into<String>) {
        self.dsar_export = DsarExportViewState::Cancelled {
            job_id: job_id.into(),
        };
    }

    /// Applies a successful DSAR export response.
    pub fn apply_dsar_export_ready(
        &mut self,
        job_id: impl Into<String>,
        status: impl Into<String>,
        bundle_sha256: Option<String>,
        download_url: Option<String>,
    ) {
        self.dsar_export = DsarExportViewState::Ready {
            job_id: job_id.into(),
            status: status.into(),
            bundle_sha256,
            download_url,
        };
    }

    /// Requests an authorized DSAR bundle download when the export job is completed and ready.
    pub fn request_dsar_download(&self) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        match &self.dsar_export {
            DsarExportViewState::Ready {
                job_id,
                download_url,
                ..
            } => {
                let resolved_url = download_url
                    .as_deref()
                    .filter(|u| !u.trim().is_empty())
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| format!("/v1/privacy/dsar/{job_id}/download"));
                Ok(PrivacyActionIntent::DownloadDsarExport {
                    job_id: job_id.clone(),
                    download_url: resolved_url,
                })
            }
            _ => Err(PrivacyWorkflowError::DsarNotReadyForDownload),
        }
    }

    /// Applies a failed DSAR export response.
    pub fn apply_dsar_export_failed(&mut self, error: impl Into<String>) {
        self.dsar_export = DsarExportViewState::Failed {
            error: error.into(),
        };
    }

    /// Step 1 of two-step erasure: initiates a non-destructive erasure preview.
    pub fn request_erasure_preview(
        &mut self,
        subject_type: impl Into<String>,
        subject_id: impl Into<String>,
        reason: Option<String>,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        let subject_type = subject_type.into();
        let subject_id = subject_id.into();
        if subject_id.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptySubjectId);
        }
        self.erasure = ErasureWorkflowState::PreviewLoading {
            subject_type: subject_type.clone(),
            subject_id: subject_id.clone(),
        };
        Ok(PrivacyActionIntent::PreviewErasure {
            subject_type,
            subject_id,
            reason,
        })
    }

    /// Applies the server's erasure preview response from a structured [`ErasurePreviewInput`].
    ///
    /// Transitions to [`ErasureWorkflowState::PreviewBlockedByLegalHold`] whenever a legal hold
    /// blocks erasure, or [`ErasureWorkflowState::AwaitingExplicitConfirmation`] with
    /// `acknowledged_irreversible = false` and empty `confirmation_text` when a valid one-time
    /// `confirm_token` is present.
    pub fn apply_erasure_preview(&mut self, input: ErasurePreviewInput) {
        if input.blocked_by_legal_hold || !input.blocking_hold_ids.is_empty() {
            self.erasure = ErasureWorkflowState::PreviewBlockedByLegalHold {
                job_id: input.job_id,
                subject_type: input.subject_type,
                subject_id: input.subject_id,
                blocking_hold_ids: input.blocking_hold_ids,
            };
            return;
        }

        let Some(token) = input.confirm_token.filter(|t| !t.trim().is_empty()) else {
            self.erasure = ErasureWorkflowState::Failed {
                job_id: Some(input.job_id),
                error: "Server preview did not issue a confirmation token".to_owned(),
            };
            return;
        };

        let total_estimated_records = input.estimated_counts.values().copied().sum();
        self.erasure = ErasureWorkflowState::AwaitingExplicitConfirmation {
            job_id: input.job_id,
            subject_type: input.subject_type,
            subject_id: input.subject_id,
            confirm_token: token,
            estimated_counts: input.estimated_counts,
            total_estimated_records,
            acknowledged_irreversible: false,
            confirmation_text: String::new(),
        };
    }

    /// Step 2a of two-step erasure: records explicit user acknowledgment that erasure is irreversible.
    pub fn set_erasure_irreversible_acknowledged(
        &mut self,
        acknowledged: bool,
    ) -> Result<(), PrivacyWorkflowError> {
        match &mut self.erasure {
            ErasureWorkflowState::AwaitingExplicitConfirmation {
                acknowledged_irreversible,
                ..
            } => {
                *acknowledged_irreversible = acknowledged;
                Ok(())
            }
            ErasureWorkflowState::PreviewBlockedByLegalHold {
                blocking_hold_ids, ..
            } => Err(PrivacyWorkflowError::BlockedByActiveLegalHold {
                blocking_hold_ids: blocking_hold_ids.clone(),
            }),
            _ => Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm),
        }
    }

    /// Step 2b of two-step erasure: updates the explicit confirmation text (`ERASE` or preview token).
    pub fn set_erasure_confirmation_text(
        &mut self,
        text: impl Into<String>,
    ) -> Result<(), PrivacyWorkflowError> {
        match &mut self.erasure {
            ErasureWorkflowState::AwaitingExplicitConfirmation {
                confirmation_text, ..
            } => {
                *confirmation_text = text.into();
                Ok(())
            }
            ErasureWorkflowState::PreviewBlockedByLegalHold {
                blocking_hold_ids, ..
            } => Err(PrivacyWorkflowError::BlockedByActiveLegalHold {
                blocking_hold_ids: blocking_hold_ids.clone(),
            }),
            _ => Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm),
        }
    }

    fn confirmation_text_matches(confirmation_text: &str, confirm_token: &str) -> bool {
        let trimmed = confirmation_text.trim();
        trimmed == ERASURE_CONFIRMATION_PHRASE || (!trimmed.is_empty() && trimmed == confirm_token)
    }

    /// Step 2c of two-step erasure: emits [`PrivacyActionIntent::ConfirmErasure`] ONLY if:
    /// 1. A server preview succeeded and issued a one-time `confirm_token`,
    /// 2. The user explicitly acknowledged irreversibility (`acknowledged_irreversible == true`),
    /// 3. The user entered the confirmation phrase (`ERASE`) or preview token, and
    /// 4. No active legal hold in local state blocks the target subject.
    pub fn confirm_erasure(&mut self) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        let (job_id, subject_type, subject_id, confirm_token, acknowledged, confirmation_text) =
            match &self.erasure {
                ErasureWorkflowState::AwaitingExplicitConfirmation {
                    job_id,
                    subject_type,
                    subject_id,
                    confirm_token,
                    acknowledged_irreversible,
                    confirmation_text,
                    ..
                } => (
                    job_id.clone(),
                    subject_type.clone(),
                    subject_id.clone(),
                    confirm_token.clone(),
                    *acknowledged_irreversible,
                    confirmation_text.clone(),
                ),
                ErasureWorkflowState::PreviewBlockedByLegalHold {
                    blocking_hold_ids, ..
                } => {
                    return Err(PrivacyWorkflowError::BlockedByActiveLegalHold {
                        blocking_hold_ids: blocking_hold_ids.clone(),
                    });
                }
                _ => return Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm),
            };

        if !acknowledged {
            return Err(PrivacyWorkflowError::ExplicitAcknowledgmentRequired);
        }

        if !Self::confirmation_text_matches(&confirmation_text, &confirm_token) {
            return Err(PrivacyWorkflowError::ConfirmationTextMismatch {
                expected: ERASURE_CONFIRMATION_PHRASE.to_owned(),
            });
        }

        let matching_active_holds: Vec<String> = self
            .legal_holds
            .iter()
            .filter(|h| {
                h.active
                    && ((h.subject_type == subject_type && h.subject_id == subject_id)
                        || h.subject_type == "tenant")
            })
            .map(|h| h.id.clone())
            .collect();

        if !matching_active_holds.is_empty() {
            self.erasure = ErasureWorkflowState::PreviewBlockedByLegalHold {
                job_id,
                subject_type,
                subject_id,
                blocking_hold_ids: matching_active_holds.clone(),
            };
            return Err(PrivacyWorkflowError::BlockedByActiveLegalHold {
                blocking_hold_ids: matching_active_holds,
            });
        }

        self.erasure = ErasureWorkflowState::Confirming {
            job_id: job_id.clone(),
        };
        Ok(PrivacyActionIntent::ConfirmErasure {
            job_id,
            confirm_token,
        })
    }

    /// Applies a durable partial erasure failure (e.g. DB deleted, blob unlink failed) with
    /// optional retry capability.
    pub fn apply_erasure_partial(
        &mut self,
        job_id: impl Into<String>,
        completed_summary: impl Into<String>,
        failed_stores: Vec<String>,
        retryable: bool,
    ) {
        self.erasure = ErasureWorkflowState::PartialFailure {
            job_id: job_id.into(),
            completed_summary: completed_summary.into(),
            failed_stores,
            retryable,
        };
    }

    /// Retries a durable partial erasure job when `retryable == true`.
    pub fn retry_erasure(&mut self) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        let job_id = match &self.erasure {
            ErasureWorkflowState::PartialFailure {
                job_id,
                retryable: true,
                ..
            } => job_id.clone(),
            _ => return Err(PrivacyWorkflowError::ErasureNotRetryable),
        };
        self.erasure = ErasureWorkflowState::Confirming {
            job_id: job_id.clone(),
        };
        Ok(PrivacyActionIntent::RetryErasure { job_id })
    }

    /// Cancels an in-progress erasure preview/confirmation and discards any pending token.
    pub fn cancel_erasure(&mut self) {
        self.erasure = ErasureWorkflowState::Idle;
    }

    /// Applies a completed erasure confirmation receipt.
    pub fn apply_erasure_confirmed(
        &mut self,
        job_id: impl Into<String>,
        receipt_summary: impl Into<String>,
    ) {
        self.erasure = ErasureWorkflowState::Completed {
            job_id: job_id.into(),
            receipt_summary: receipt_summary.into(),
        };
    }

    /// Applies an erasure workflow failure.
    pub fn apply_erasure_failed(&mut self, job_id: Option<String>, error: impl Into<String>) {
        self.erasure = ErasureWorkflowState::Failed {
            job_id,
            error: error.into(),
        };
    }

    /// Validates and emits an admin-gated intent to update retention days for a governed data category.
    pub fn request_retention_policy_update(
        &self,
        data_category: impl Into<String>,
        retention_days: u32,
        enabled: bool,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        if !self.is_privacy_admin {
            return Err(PrivacyWorkflowError::AdminRoleRequired);
        }
        let data_category = data_category.into();
        if data_category.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptyDataCategory);
        }
        if !(MIN_RETENTION_DAYS..=MAX_RETENTION_DAYS).contains(&retention_days) {
            return Err(PrivacyWorkflowError::InvalidRetentionDays {
                requested: retention_days,
                min: MIN_RETENTION_DAYS,
                max: MAX_RETENTION_DAYS,
            });
        }
        Ok(PrivacyActionIntent::UpdateRetentionPolicy {
            data_category,
            retention_days,
            enabled,
        })
    }

    /// Upserts an updated retention policy row in local ViewModel state.
    pub fn apply_retention_policy_updated(&mut self, updated: RetentionPolicyItemViewModel) {
        if let Some(existing) = self
            .retention_policies
            .iter_mut()
            .find(|p| p.data_category == updated.data_category)
        {
            *existing = updated;
        } else {
            self.retention_policies.push(updated);
        }
    }

    /// Validates and emits an admin-gated intent to place a legal hold.
    pub fn request_place_legal_hold(
        &self,
        subject_type: impl Into<String>,
        subject_id: impl Into<String>,
        reason: impl Into<String>,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        if !self.is_privacy_admin {
            return Err(PrivacyWorkflowError::AdminRoleRequired);
        }
        let subject_type = subject_type.into();
        let subject_id = subject_id.into();
        let reason = reason.into();
        if subject_id.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptySubjectId);
        }
        if reason.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptyReason);
        }
        Ok(PrivacyActionIntent::PlaceLegalHold {
            subject_type,
            subject_id,
            reason,
        })
    }

    /// Validates and emits an admin-gated intent to release an active legal hold.
    pub fn request_release_legal_hold(
        &self,
        hold_id: impl Into<String>,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        if !self.is_privacy_admin {
            return Err(PrivacyWorkflowError::AdminRoleRequired);
        }
        let hold_id = hold_id.into();
        if hold_id.trim().is_empty() {
            return Err(PrivacyWorkflowError::EmptyHoldId);
        }
        Ok(PrivacyActionIntent::ReleaseLegalHold { hold_id })
    }

    /// Validates and emits an admin-gated intent to trigger bounded global retention GC.
    pub fn request_retention_gc(
        &self,
        batch_limit: Option<u32>,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        if !self.is_privacy_admin {
            return Err(PrivacyWorkflowError::AdminRoleRequired);
        }
        Ok(PrivacyActionIntent::TriggerRetentionGc { batch_limit })
    }

    /// Records the latest retention GC run summary for display in Settings.
    pub fn apply_retention_gc_summary(&mut self, summary: impl Into<String>) {
        self.last_retention_gc_summary = Some(summary.into());
    }

    /// Projects the current state into a render-ready [`PrivacyControlViewModel`].
    #[must_use]
    pub fn project(&self) -> PrivacyControlViewModel {
        let active_legal_hold_count = self.legal_holds.iter().filter(|h| h.active).count();
        let pending_job_count = self
            .jobs
            .iter()
            .filter(|j| matches!(j.status.as_str(), "previewed" | "queued" | "running"))
            .count();
        let blocked_job_count = self
            .jobs
            .iter()
            .filter(|j| j.status == "blocked_legal_hold")
            .count();

        let can_cancel_dsar = matches!(
            &self.dsar_export,
            DsarExportViewState::InProgress {
                cancelable: true,
                ..
            }
        );
        let can_download_dsar = matches!(&self.dsar_export, DsarExportViewState::Ready { .. });

        let (
            can_request_erasure_preview,
            can_acknowledge_erasure,
            erasure_confirmation_phrase_matched,
            can_confirm_erasure,
            can_retry_erasure,
            can_cancel_erasure,
        ) = match &self.erasure {
            ErasureWorkflowState::Idle
            | ErasureWorkflowState::Completed { .. }
            | ErasureWorkflowState::Failed { .. } => (true, false, false, false, false, false),
            ErasureWorkflowState::PreviewLoading { .. } => {
                (false, false, false, false, false, true)
            }
            ErasureWorkflowState::PreviewBlockedByLegalHold { .. } => {
                (true, false, false, false, false, true)
            }
            ErasureWorkflowState::AwaitingExplicitConfirmation {
                acknowledged_irreversible,
                confirmation_text,
                confirm_token,
                ..
            } => {
                let phrase_ok = Self::confirmation_text_matches(confirmation_text, confirm_token);
                (
                    false,
                    true,
                    phrase_ok,
                    *acknowledged_irreversible && phrase_ok,
                    false,
                    true,
                )
            }
            ErasureWorkflowState::Confirming { .. } => (false, false, false, false, false, false),
            ErasureWorkflowState::PartialFailure { retryable, .. } => {
                (true, false, false, false, *retryable, true)
            }
        };

        let admin_gate_reason = if self.is_privacy_admin {
            None
        } else {
            Some(PRIVACY_ADMIN_GATE_MESSAGE.to_owned())
        };

        PrivacyControlViewModel {
            loading: self.loading,
            error_banner: self.error_banner.clone(),
            is_privacy_admin: self.is_privacy_admin,
            admin_gate_reason,
            jobs: self.jobs.clone(),
            legal_holds: self.legal_holds.clone(),
            retention_policies: self.retention_policies.clone(),
            active_legal_hold_count,
            has_active_legal_holds: active_legal_hold_count > 0,
            pending_job_count,
            blocked_job_count,
            dsar_export: self.dsar_export.clone(),
            can_cancel_dsar,
            can_download_dsar,
            erasure: self.erasure.clone(),
            can_request_erasure_preview,
            can_acknowledge_erasure,
            erasure_confirmation_phrase_matched,
            can_confirm_erasure,
            can_retry_erasure,
            can_cancel_erasure,
            last_retention_gc_summary: self.last_retention_gc_summary.clone(),
        }
    }
}

/// Complete renderer-agnostic projection for the Privacy Lifecycle Control surface.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyControlViewModel {
    pub loading: bool,
    pub error_banner: Option<String>,
    pub is_privacy_admin: bool,
    pub admin_gate_reason: Option<String>,
    pub jobs: Vec<PrivacyJobItemViewModel>,
    pub legal_holds: Vec<LegalHoldItemViewModel>,
    pub retention_policies: Vec<RetentionPolicyItemViewModel>,
    pub active_legal_hold_count: usize,
    pub has_active_legal_holds: bool,
    pub pending_job_count: usize,
    pub blocked_job_count: usize,
    pub dsar_export: DsarExportViewState,
    pub can_cancel_dsar: bool,
    pub can_download_dsar: bool,
    pub erasure: ErasureWorkflowState,
    pub can_request_erasure_preview: bool,
    pub can_acknowledge_erasure: bool,
    pub erasure_confirmation_phrase_matched: bool,
    pub can_confirm_erasure: bool,
    pub can_retry_erasure: bool,
    pub can_cancel_erasure: bool,
    pub last_retention_gc_summary: Option<String>,
}

/// Renders a strict-CSP, zero-React HTML fragment for the Settings -> Privacy section
/// shared by Rust/WASM Web and Mobile WebView shells.
#[must_use]
pub fn render_privacy_settings_section_html(vm: &PrivacyControlViewModel) -> String {
    let mut out = String::with_capacity(2048);
    out.push_str(
        "<section id=\"v8-settings-privacy\" data-settings-section=\"privacy\" aria-label=\"Privacy and Data Lifecycle\">",
    );
    out.push_str(
        "<div class=\"v8-toolbar\">\
           <h3>Privacy &amp; Data Lifecycle</h3>\
           <button type=\"button\" class=\"v8-btn\" data-privacy-action=\"refresh\">Refresh Privacy Status</button>\
         </div>",
    );

    if let Some(err) = &vm.error_banner {
        let _ = write!(
            out,
            "<p class=\"v8-error\" role=\"alert\">{}</p>",
            HtmlEscaped(err)
        );
    }

    // 1. DSAR Export
    out.push_str("<div class=\"v8-card\" data-privacy-panel=\"dsar\"><h4>DSAR Data Export</h4>");
    out.push_str(
        "<button type=\"button\" class=\"v8-btn\" data-privacy-action=\"dsar-export\">Request Data Export</button>",
    );
    match &vm.dsar_export {
        DsarExportViewState::Idle => {
            out.push_str("<p class=\"v8-muted\">No active export job.</p>");
        }
        DsarExportViewState::Submitting {
            subject_type,
            subject_id,
        } => {
            let _ = write!(
                out,
                "<p>Submitting DSAR export for {}: {}...</p>",
                HtmlEscaped(subject_type),
                HtmlEscaped(subject_id)
            );
        }
        DsarExportViewState::InProgress {
            job_id,
            status,
            progress_pct,
            cancelable,
        } => {
            let _ = write!(
                out,
                "<p data-dsar-status=\"{}\">Job {}: {}",
                HtmlEscaped(status),
                HtmlEscaped(job_id),
                HtmlEscaped(status),
            );
            if let Some(p) = progress_pct {
                let _ = write!(out, " ({p}%)");
            }
            out.push_str("</p>");
            if *cancelable {
                let _ = write!(
                    out,
                    "<button type=\"button\" class=\"v8-btn\" data-privacy-action=\"dsar-cancel\" data-job-id=\"{}\">Cancel Export</button>",
                    HtmlEscaped(job_id)
                );
            }
        }
        DsarExportViewState::Ready {
            job_id,
            status,
            bundle_sha256,
            download_url,
        } => {
            let _ = write!(
                out,
                "<p data-dsar-status=\"{}\">Export {} ready ({})</p>",
                HtmlEscaped(status),
                HtmlEscaped(job_id),
                HtmlEscaped(status),
            );
            if let Some(sha) = bundle_sha256 {
                let _ = write!(
                    out,
                    "<p class=\"v8-muted\">SHA-256: <code>{}</code></p>",
                    HtmlEscaped(sha)
                );
            }
            let _ = write!(
                out,
                "<a class=\"v8-btn\" data-privacy-action=\"dsar-download\" data-job-id=\"{}\" href=\"",
                HtmlEscaped(job_id),
            );
            if let Some(u) = download_url.as_deref().filter(|u| !u.trim().is_empty()) {
                let _ = write!(out, "{}", HtmlEscaped(u));
            } else {
                let _ = write!(out, "/v1/privacy/dsar/{}/download", HtmlEscaped(job_id));
            }
            out.push_str("\">Download Authorized Export</a>");
        }
        DsarExportViewState::Cancelled { job_id } => {
            let _ = write!(
                out,
                "<p data-dsar-status=\"cancelled\">Export {} cancelled.</p>",
                HtmlEscaped(job_id)
            );
        }
        DsarExportViewState::Failed { error } => {
            let _ = write!(
                out,
                "<p class=\"v8-error\">Export failed: {}</p>",
                HtmlEscaped(error)
            );
        }
    }
    out.push_str("</div>");

    // 2. Two-Step Erasure
    out.push_str(
        "<div class=\"v8-card\" data-privacy-panel=\"erasure\"><h4>Two-Step Data Erasure</h4>",
    );
    if vm.can_request_erasure_preview {
        out.push_str(
            "<button type=\"button\" class=\"v8-btn\" data-privacy-action=\"erasure-preview\">Preview Erasure</button>",
        );
    }
    match &vm.erasure {
        ErasureWorkflowState::Idle => {
            out.push_str(
                "<p class=\"v8-muted\">Run a non-destructive preview before erasing data.</p>",
            );
        }
        ErasureWorkflowState::PreviewLoading {
            subject_type,
            subject_id,
        } => {
            let _ = write!(
                out,
                "<p>Loading erasure preview for {}: {}...</p>",
                HtmlEscaped(subject_type),
                HtmlEscaped(subject_id)
            );
        }
        ErasureWorkflowState::PreviewBlockedByLegalHold {
            job_id,
            blocking_hold_ids,
            ..
        } => {
            let _ = write!(
                out,
                "<p class=\"v8-warn\" data-erasure-state=\"blocked_legal_hold\">Erasure preview {} is blocked by active legal holds: ",
                HtmlEscaped(job_id),
            );
            for (i, hold_id) in blocking_hold_ids.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                let _ = write!(out, "{}", HtmlEscaped(hold_id));
            }
            out.push_str("</p>");
        }
        ErasureWorkflowState::AwaitingExplicitConfirmation {
            job_id,
            estimated_counts,
            total_estimated_records,
            acknowledged_irreversible,
            ..
        } => {
            let _ = write!(
                out,
                "<p>Preview {} estimates <strong>{total_estimated_records}</strong> record(s) for permanent erasure:</p><ul>",
                HtmlEscaped(job_id)
            );
            for (cat, count) in estimated_counts {
                let _ = write!(out, "<li>{}: {count}</li>", HtmlEscaped(cat));
            }
            let checked = if *acknowledged_irreversible {
                " checked"
            } else {
                ""
            };
            let disabled = if vm.can_confirm_erasure {
                ""
            } else {
                " disabled"
            };
            let _ = write!(
                out,
                "</ul>\
                 <label><input type=\"checkbox\" data-privacy-action=\"erasure-ack\"{checked}> I understand this erasure is irreversible</label>\
                 <input type=\"text\" data-privacy-input=\"erasure-phrase\" placeholder=\"Type {ERASURE_CONFIRMATION_PHRASE} to confirm\">\
                 <button type=\"button\" class=\"v8-btn v8-danger\" data-privacy-action=\"erasure-confirm\"{disabled}>Confirm Permanent Erasure</button>\
                 <button type=\"button\" class=\"v8-btn\" data-privacy-action=\"erasure-cancel\">Cancel</button>"
            );
        }
        ErasureWorkflowState::Confirming { job_id } => {
            let _ = write!(
                out,
                "<p>Executing erasure job {}...</p>",
                HtmlEscaped(job_id)
            );
        }
        ErasureWorkflowState::PartialFailure {
            job_id,
            completed_summary,
            failed_stores,
            retryable,
        } => {
            let _ = write!(
                out,
                "<p class=\"v8-warn\" data-erasure-state=\"partial\">Erasure {} partially completed ({}). Failed stores: ",
                HtmlEscaped(job_id),
                HtmlEscaped(completed_summary),
            );
            for (i, store) in failed_stores.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                let _ = write!(out, "{}", HtmlEscaped(store));
            }
            out.push_str("</p>");
            if *retryable {
                let _ = write!(
                    out,
                    "<button type=\"button\" class=\"v8-btn\" data-privacy-action=\"erasure-retry\" data-job-id=\"{}\">Retry Failed Stores</button>",
                    HtmlEscaped(job_id)
                );
            }
        }
        ErasureWorkflowState::Completed {
            job_id,
            receipt_summary,
        } => {
            let _ = write!(
                out,
                "<p data-erasure-state=\"completed\">Erasure {} completed: {}</p>",
                HtmlEscaped(job_id),
                HtmlEscaped(receipt_summary)
            );
        }
        ErasureWorkflowState::Failed { error, .. } => {
            let _ = write!(
                out,
                "<p class=\"v8-error\">Erasure failed: {}</p>",
                HtmlEscaped(error)
            );
        }
    }
    out.push_str("</div>");

    // 3. Retention Policies
    out.push_str(
        "<div class=\"v8-card\" data-privacy-panel=\"retention\"><h4>Retention Policies</h4>",
    );
    if let Some(reason) = &vm.admin_gate_reason {
        let _ = write!(
            out,
            "<p class=\"v8-muted\" data-privacy-admin-gate=\"true\">{}</p>",
            HtmlEscaped(reason)
        );
    }
    if vm.retention_policies.is_empty() {
        out.push_str("<p class=\"v8-muted\">No retention policies loaded.</p>");
    } else {
        out.push_str("<ul>");
        let disabled = if vm.is_privacy_admin { "" } else { " disabled" };
        for pol in &vm.retention_policies {
            let state_str = if pol.enabled { "enabled" } else { "disabled" };
            let cat = HtmlEscaped(&pol.data_category);
            let _ = write!(
                out,
                "<li data-retention-category=\"{cat}\"><strong>{cat}</strong>: {} days ({state_str}) \
                 <button type=\"button\" class=\"v8-btn\" data-privacy-action=\"retention-update\" data-category=\"{cat}\"{disabled}>Update</button></li>",
                pol.retention_days,
            );
        }
        out.push_str("</ul>");
    }
    out.push_str("</div>");

    // 4. Role-Aware Admin Controls (Legal Holds + Retention GC)
    if vm.is_privacy_admin {
        out.push_str("<div class=\"v8-card\" data-privacy-panel=\"admin\"><h4>Admin Controls: Legal Holds &amp; Retention GC</h4>");
        out.push_str(
            "<button type=\"button\" class=\"v8-btn\" data-privacy-action=\"legal-hold-place\">Place Legal Hold</button>\
             <button type=\"button\" class=\"v8-btn\" data-privacy-action=\"retention-gc-run\">Run Retention GC</button>",
        );
        if let Some(summary) = &vm.last_retention_gc_summary {
            let _ = write!(out, "<p>{}</p>", HtmlEscaped(summary));
        }
        out.push_str("<ul>");
        for hold in &vm.legal_holds {
            let status = if hold.active { "active" } else { "released" };
            let _ = write!(
                out,
                "<li data-hold-id=\"{}\">{}: {} ({status}) — {}",
                HtmlEscaped(&hold.id),
                HtmlEscaped(&hold.subject_type),
                HtmlEscaped(&hold.subject_id),
                HtmlEscaped(&hold.reason),
            );
            if hold.active {
                let _ = write!(
                    out,
                    " <button type=\"button\" class=\"v8-btn\" data-privacy-action=\"legal-hold-release\" data-hold-id=\"{}\">Release</button>",
                    HtmlEscaped(&hold.id)
                );
            }
            out.push_str("</li>");
        }
        out.push_str("</ul></div>");
    }

    out.push_str("</section>");
    out
}

#[cfg(test)]
mod html_regression_tests {
    use super::*;

    #[test]
    fn privacy_html_covers_all_dsar_erasure_retention_and_legal_hold_states() {
        let mut state = PrivacyViewModelState::new();
        state.error_banner = Some("Err <script>&\"'".to_string());

        // DSAR: Submitting
        let _ = state.trigger_dsar_export("user", "u<1>");
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("Err &lt;script&gt;&amp;&quot;&#39;"));
        assert!(html.contains("Submitting DSAR export for user: u&lt;1&gt;..."));

        // DSAR: InProgress with pct + cancelable
        state.apply_dsar_export_progress("job-1", "running", Some(45), true);
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("Job job-1: running (45%)"));
        assert!(html.contains("data-privacy-action=\"dsar-cancel\""));

        // DSAR: Ready with default download URL + sha256
        state.apply_dsar_export_ready("job-1", "completed", Some("deadbeef".to_string()), None);
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("SHA-256: <code>deadbeef</code>"));
        assert!(html.contains("href=\"/v1/privacy/dsar/job-1/download\""));

        // DSAR: Ready with explicit download URL
        state.apply_dsar_export_ready(
            "job-1",
            "completed",
            None,
            Some("https://dl.example/bundle?a=1&b=2".to_string()),
        );
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("href=\"https://dl.example/bundle?a=1&amp;b=2\""));

        // DSAR: Cancelled & Failed
        state.apply_dsar_export_cancelled("job-1");
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("Export job-1 cancelled.")
        );
        state.apply_dsar_export_failed("boom <1>");
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("Export failed: boom &lt;1&gt;")
        );

        // Erasure: PreviewLoading -> BlockedByLegalHold -> AwaitingExplicitConfirmation -> PartialFailure -> Completed -> Failed
        let _ = state.request_erasure_preview("user", "u-1", None);
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("Loading erasure preview for user: u-1...")
        );

        state.apply_erasure_preview(ErasurePreviewInput {
            job_id: "er-1".to_string(),
            subject_type: "user".to_string(),
            subject_id: "u-1".to_string(),
            blocked_by_legal_hold: true,
            blocking_hold_ids: vec!["lh-1".to_string(), "lh-<2>".to_string()],
            confirm_token: None,
            estimated_counts: BTreeMap::new(),
        });
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("blocked by active legal holds: lh-1, lh-&lt;2&gt;")
        );

        let mut counts = BTreeMap::new();
        counts.insert("messages".to_string(), 12);
        counts.insert("blobs".to_string(), 3);
        state.apply_erasure_preview(ErasurePreviewInput {
            job_id: "er-2".to_string(),
            subject_type: "user".to_string(),
            subject_id: "u-1".to_string(),
            blocked_by_legal_hold: false,
            blocking_hold_ids: Vec::new(),
            confirm_token: Some("tok-123".to_string()),
            estimated_counts: counts,
        });
        let _ = state.set_erasure_irreversible_acknowledged(true);
        let _ = state.set_erasure_confirmation_text("ERASE");
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("<strong>15</strong> record(s)"));
        assert!(html.contains("<li>messages: 12</li>"));
        assert!(html.contains("<li>blobs: 3</li>"));
        assert!(html.contains("checked"));

        state.apply_erasure_partial(
            "er-2",
            "db ok",
            vec!["s3".to_string(), "search".to_string()],
            true,
        );
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("Failed stores: s3, search"));
        assert!(html.contains("data-privacy-action=\"erasure-retry\""));

        state.apply_erasure_confirmed("er-2", "all cleared");
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("Erasure er-2 completed: all cleared")
        );

        state.apply_erasure_failed(Some("er-2".to_string()), "timeout");
        assert!(
            render_privacy_settings_section_html(&state.project())
                .contains("Erasure failed: timeout")
        );

        // Admin controls: Retention policies + Legal holds (active & released) + GC summary
        state.set_privacy_admin(true);
        state.set_retention_policies(vec![RetentionPolicyItemViewModel {
            data_category: "chat_messages".to_string(),
            retention_days: 90,
            enabled: true,
            updated_at: None,
        }]);
        state.set_legal_holds(vec![
            LegalHoldItemViewModel {
                id: "hold-active".to_string(),
                subject_type: "user".to_string(),
                subject_id: "u-1".to_string(),
                reason: "audit & compliance".to_string(),
                placed_at: None,
                released_at: None,
                active: true,
                badge_tone: PrivacyBadgeTone::Warning,
            },
            LegalHoldItemViewModel {
                id: "hold-released".to_string(),
                subject_type: "user".to_string(),
                subject_id: "u-2".to_string(),
                reason: "closed".to_string(),
                placed_at: None,
                released_at: Some("2026-12-01T00:00:00Z".to_string()),
                active: false,
                badge_tone: PrivacyBadgeTone::Neutral,
            },
        ]);
        state.apply_retention_gc_summary("deleted 42 rows");
        let html = render_privacy_settings_section_html(&state.project());
        assert!(html.contains("chat_messages"));
        assert!(html.contains("90 days (enabled)"));
        assert!(html.contains("audit &amp; compliance"));
        assert!(html.contains("data-hold-id=\"hold-active\""));
        assert!(html.contains("data-privacy-action=\"legal-hold-release\""));
        assert!(html.contains("hold-released"));
        assert!(html.contains("deleted 42 rows"));
    }
}
