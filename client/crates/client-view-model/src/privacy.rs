//! Renderer-agnostic ViewModel state & action machine for CAMP-K Phase K2
//! Privacy Lifecycle Controls (`/v1/privacy/*`).
//!
//! Enforces a strict two-step erasure workflow (preview -> explicit irreversibility
//! acknowledgment -> confirm with server-issued one-time token) so no UI target
//! (`egui`, Web WASM, Android, iOS) can ever trigger a one-click destructive delete.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;

/// Minimum allowed retention period in days (matches backend `privacy_retention_policies`).
pub const MIN_RETENTION_DAYS: u32 = 1;
/// Maximum allowed retention period in days (matches backend `privacy_retention_policies`).
pub const MAX_RETENTION_DAYS: u32 = 3650;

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
            "blocked_legal_hold" => PrivacyBadgeTone::Warning,
            "failed" => PrivacyBadgeTone::Danger,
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

/// DSAR export workflow state.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "state")]
pub enum DsarExportViewState {
    #[default]
    Idle,
    Submitting {
        subject_type: String,
        subject_id: String,
    },
    Ready {
        job_id: String,
        status: String,
        bundle_sha256: Option<String>,
        download_url: Option<String>,
    },
    Failed {
        error: String,
    },
}

/// Two-step erasure preview + explicit confirmation state machine.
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
    },
    Confirming {
        job_id: String,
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
            } => f
                .debug_struct("AwaitingExplicitConfirmation")
                .field("job_id", job_id)
                .field("subject_type", subject_type)
                .field("subject_id", subject_id)
                .field("confirm_token", &"<REDACTED>")
                .field("estimated_counts", estimated_counts)
                .field("total_estimated_records", total_estimated_records)
                .field("acknowledged_irreversible", acknowledged_irreversible)
                .finish(),
            Self::Confirming { job_id } => {
                f.debug_struct("Confirming").field("job_id", job_id).finish()
            }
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
    PreviewErasure {
        subject_type: String,
        subject_id: String,
        reason: Option<String>,
    },
    ConfirmErasure {
        job_id: String,
        confirm_token: String,
    },
    UpdateRetentionPolicy {
        data_category: String,
        retention_days: u32,
        enabled: bool,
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
        }
    }
}

/// Domain validation errors returned when a UI action violates privacy lifecycle invariants.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrivacyWorkflowError {
    EmptySubjectId,
    EmptyDataCategory,
    PreviewRequiredBeforeConfirm,
    ExplicitAcknowledgmentRequired,
    BlockedByActiveLegalHold { blocking_hold_ids: Vec<String> },
    InvalidRetentionDays { requested: u32, min: u32, max: u32 },
}

/// Mutable Privacy Control state owned by the client shell/runtime.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyViewModelState {
    pub loading: bool,
    pub error_banner: Option<String>,
    pub jobs: Vec<PrivacyJobItemViewModel>,
    pub legal_holds: Vec<LegalHoldItemViewModel>,
    pub retention_policies: Vec<RetentionPolicyItemViewModel>,
    pub dsar_export: DsarExportViewState,
    pub erasure: ErasureWorkflowState,
}

impl PrivacyViewModelState {
    /// Creates an empty, idle privacy view model state.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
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

    /// Applies the server's erasure preview response.
    ///
    /// Transitions to [`ErasureWorkflowState::PreviewBlockedByLegalHold`] whenever a legal hold
    /// blocks erasure, or [`ErasureWorkflowState::AwaitingExplicitConfirmation`] with
    /// `acknowledged_irreversible = false` when a valid one-time `confirm_token` is present.
    pub fn apply_erasure_preview(
        &mut self,
        job_id: impl Into<String>,
        subject_type: impl Into<String>,
        subject_id: impl Into<String>,
        blocked_by_legal_hold: bool,
        blocking_hold_ids: Vec<String>,
        confirm_token: Option<String>,
        estimated_counts: BTreeMap<String, u64>,
    ) {
        let job_id = job_id.into();
        let subject_type = subject_type.into();
        let subject_id = subject_id.into();

        if blocked_by_legal_hold || !blocking_hold_ids.is_empty() {
            self.erasure = ErasureWorkflowState::PreviewBlockedByLegalHold {
                job_id,
                subject_type,
                subject_id,
                blocking_hold_ids,
            };
            return;
        }

        let Some(token) = confirm_token.filter(|t| !t.trim().is_empty()) else {
            self.erasure = ErasureWorkflowState::Failed {
                job_id: Some(job_id),
                error: "Server preview did not issue a confirmation token".to_owned(),
            };
            return;
        };

        let total_estimated_records = estimated_counts.values().copied().sum();
        self.erasure = ErasureWorkflowState::AwaitingExplicitConfirmation {
            job_id,
            subject_type,
            subject_id,
            confirm_token: token,
            estimated_counts,
            total_estimated_records,
            acknowledged_irreversible: false,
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

    /// Step 2b of two-step erasure: emits [`PrivacyActionIntent::ConfirmErasure`] ONLY if:
    /// 1. A server preview succeeded and issued a one-time `confirm_token`,
    /// 2. The user explicitly acknowledged irreversibility (`acknowledged_irreversible == true`), and
    /// 3. No active legal hold in local state blocks the target subject.
    pub fn confirm_erasure(&mut self) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
        let (job_id, subject_type, subject_id, confirm_token, acknowledged) = match &self.erasure {
            ErasureWorkflowState::AwaitingExplicitConfirmation {
                job_id,
                subject_type,
                subject_id,
                confirm_token,
                acknowledged_irreversible,
                ..
            } => (
                job_id.clone(),
                subject_type.clone(),
                subject_id.clone(),
                confirm_token.clone(),
                *acknowledged_irreversible,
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

    /// Validates and emits an intent to update retention days for a governed data category.
    pub fn request_retention_policy_update(
        &self,
        data_category: impl Into<String>,
        retention_days: u32,
        enabled: bool,
    ) -> Result<PrivacyActionIntent, PrivacyWorkflowError> {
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

        let (can_request_erasure_preview, can_acknowledge_erasure, can_confirm_erasure, can_cancel_erasure) =
            match &self.erasure {
                ErasureWorkflowState::Idle
                | ErasureWorkflowState::Completed { .. }
                | ErasureWorkflowState::Failed { .. } => (true, false, false, false),
                ErasureWorkflowState::PreviewLoading { .. } => (false, false, false, true),
                ErasureWorkflowState::PreviewBlockedByLegalHold { .. } => (true, false, false, true),
                ErasureWorkflowState::AwaitingExplicitConfirmation {
                    acknowledged_irreversible,
                    ..
                } => (false, true, *acknowledged_irreversible, true),
                ErasureWorkflowState::Confirming { .. } => (false, false, false, false),
            };

        PrivacyControlViewModel {
            loading: self.loading,
            error_banner: self.error_banner.clone(),
            jobs: self.jobs.clone(),
            legal_holds: self.legal_holds.clone(),
            retention_policies: self.retention_policies.clone(),
            active_legal_hold_count,
            has_active_legal_holds: active_legal_hold_count > 0,
            pending_job_count,
            blocked_job_count,
            dsar_export: self.dsar_export.clone(),
            erasure: self.erasure.clone(),
            can_request_erasure_preview,
            can_acknowledge_erasure,
            can_confirm_erasure,
            can_cancel_erasure,
        }
    }
}

/// Complete renderer-agnostic projection for the Privacy Lifecycle Control surface.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PrivacyControlViewModel {
    pub loading: bool,
    pub error_banner: Option<String>,
    pub jobs: Vec<PrivacyJobItemViewModel>,
    pub legal_holds: Vec<LegalHoldItemViewModel>,
    pub retention_policies: Vec<RetentionPolicyItemViewModel>,
    pub active_legal_hold_count: usize,
    pub has_active_legal_holds: bool,
    pub pending_job_count: usize,
    pub blocked_job_count: usize,
    pub dsar_export: DsarExportViewState,
    pub erasure: ErasureWorkflowState,
    pub can_request_erasure_preview: bool,
    pub can_acknowledge_erasure: bool,
    pub can_confirm_erasure: bool,
    pub can_cancel_erasure: bool,
}
