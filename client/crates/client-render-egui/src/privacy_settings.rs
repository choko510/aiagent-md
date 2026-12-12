//! Unified Rust Settings -> Privacy & Data Lifecycle egui renderer (`R16-08`).
//!
//! Reuses the existing `egui` + `ProtectedShellInvariants` visual design to surface:
//! - Settings section tab bar (`General & System Status` | `Privacy & Data Lifecycle`)
//! - DSAR Export (trigger, progress/status, cancel, authorized download)
//! - Two-Step Erasure (preview, estimated counts, legal hold block, irreversibility
//!   acknowledgment + `ERASE` confirmation phrase gate, confirm, partial retry, receipt)
//! - Retention Policies (read-only for `member`, editable for `is_privacy_admin`)
//! - Role-Aware Admin Controls (Legal Hold list/place/release + Retention GC trigger,
//!   shown only for `is_privacy_admin`, gated with clear explanation for `member`).

use crate::theme_bridge::to_color32;
use client_theme::ProtectedShellInvariants;
use client_ui_model::SettingsSectionId;
use client_view_model::{
    DsarExportViewState, ERASURE_CONFIRMATION_PHRASE, ErasureWorkflowState, MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS, PRIVACY_ADMIN_GATE_MESSAGE, PrivacyActionIntent, PrivacyBadgeTone,
    PrivacyViewModelState, PrivacyWorkflowError,
};
use egui::{Color32, CornerRadius, Frame, Margin, RichText, Stroke};
use std::collections::BTreeMap;

/// Local UI draft inputs for the Settings -> Privacy panel.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SettingsPrivacyDraft {
    pub subject_type: String,
    pub subject_id: String,
    pub erasure_reason: String,
    pub legal_hold_subject_type: String,
    pub legal_hold_subject_id: String,
    pub legal_hold_reason: String,
    pub retention_days_drafts: BTreeMap<String, String>,
    pub retention_enabled_drafts: BTreeMap<String, bool>,
    pub retention_gc_batch_limit: String,
}

impl Default for SettingsPrivacyDraft {
    fn default() -> Self {
        Self {
            subject_type: "user".to_owned(),
            subject_id: String::new(),
            erasure_reason: String::new(),
            legal_hold_subject_type: "user".to_owned(),
            legal_hold_subject_id: String::new(),
            legal_hold_reason: String::new(),
            retention_days_drafts: BTreeMap::new(),
            retention_enabled_drafts: BTreeMap::new(),
            retention_gc_batch_limit: "500".to_owned(),
        }
    }
}

impl SettingsPrivacyDraft {
    /// Creates a draft pre-bound to the authenticated user's subject identifier.
    #[must_use]
    pub fn for_user(user_id: impl Into<String>) -> Self {
        Self {
            subject_type: "user".to_owned(),
            subject_id: user_id.into(),
            ..Self::default()
        }
    }
}

/// Outbound events & observability telemetry returned by [`SettingsPrivacyPanel::render`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SettingsPrivacyEvents {
    pub emitted_intents: Vec<PrivacyActionIntent>,
    pub validation_error: Option<PrivacyWorkflowError>,
    pub rendered_admin_controls: bool,
    pub confirm_erasure_enabled: bool,
}

/// Renders the Settings section switcher (`General & System Status` | `Privacy & Data Lifecycle`)
/// inside the existing unified Settings header.
pub fn render_settings_section_bar(
    ui: &mut egui::Ui,
    active_section: &mut SettingsSectionId,
) -> bool {
    let mut changed = false;
    ui.horizontal(|ui| {
        for &sec in SettingsSectionId::all() {
            let selected = *active_section == sec;
            if ui.selectable_label(selected, sec.label()).clicked() && !selected {
                *active_section = sec;
                changed = true;
            }
        }
    });
    changed
}

fn tone_color(tone: PrivacyBadgeTone) -> Color32 {
    match tone {
        PrivacyBadgeTone::Success => Color32::from_rgb(34, 197, 94),
        PrivacyBadgeTone::Info => Color32::from_rgb(59, 130, 246),
        PrivacyBadgeTone::Warning => Color32::from_rgb(234, 179, 8),
        PrivacyBadgeTone::Danger => Color32::from_rgb(239, 68, 68),
        PrivacyBadgeTone::Neutral => Color32::from_rgb(148, 163, 184),
    }
}

/// Renders the Privacy & Data Lifecycle Settings panel using `egui` and `ProtectedShellInvariants`.
pub struct SettingsPrivacyPanel;

impl SettingsPrivacyPanel {
    pub fn render(
        ui: &mut egui::Ui,
        state: &mut PrivacyViewModelState,
        draft: &mut SettingsPrivacyDraft,
        invariants: &ProtectedShellInvariants,
    ) -> SettingsPrivacyEvents {
        let mut events = SettingsPrivacyEvents::default();
        let vm = state.project();
        events.confirm_erasure_enabled = vm.can_confirm_erasure;

        let pal = invariants.palette;
        let card_frame = Frame::new()
            .fill(to_color32(pal.shell_bg))
            .stroke(Stroke::new(1.0, to_color32(pal.shell_border)))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::symmetric(12, 10));

        // Header bar
        ui.horizontal(|ui| {
            ui.heading("Privacy & Data Lifecycle");
            ui.add_space(8.0);
            let (role_label, role_color) = if vm.is_privacy_admin {
                ("Role: Privacy Admin", tone_color(PrivacyBadgeTone::Info))
            } else {
                (
                    "Role: Member (Self-Service)",
                    tone_color(PrivacyBadgeTone::Neutral),
                )
            };
            ui.label(RichText::new(role_label).strong().color(role_color));
            ui.add_space(8.0);
            if ui.button("Refresh").clicked() {
                events.emitted_intents.push(PrivacyActionIntent::RefreshAll);
            }
        });

        if vm.loading {
            ui.label("Loading privacy status...");
        }
        if let Some(err) = &vm.error_banner {
            ui.colored_label(tone_color(PrivacyBadgeTone::Danger), err);
        }

        ui.add_space(6.0);

        // 1. DSAR Export Card
        card_frame.show(ui, |ui| {
            ui.label(RichText::new("DSAR Data Export").strong());
            ui.horizontal(|ui| {
                ui.label("Subject:");
                if vm.is_privacy_admin {
                    egui::ComboBox::from_id_salt("privacy_dsar_subject_type")
                        .selected_text(&draft.subject_type)
                        .show_ui(ui, |ui| {
                            for scope in ["user", "workspace", "tenant"] {
                                ui.selectable_value(
                                    &mut draft.subject_type,
                                    scope.to_owned(),
                                    scope,
                                );
                            }
                        });
                } else {
                    draft.subject_type = "user".to_owned();
                    ui.label("user (self)");
                }
                ui.text_edit_singleline(&mut draft.subject_id);
                if ui.button("Request DSAR Export").clicked() {
                    match state.trigger_dsar_export(
                        draft.subject_type.clone(),
                        draft.subject_id.clone(),
                    ) {
                        Ok(intent) => events.emitted_intents.push(intent),
                        Err(err) => events.validation_error = Some(err),
                    }
                }
            });

            match &vm.dsar_export {
                DsarExportViewState::Idle => {
                    ui.label("No active export job.");
                }
                DsarExportViewState::Submitting {
                    subject_type,
                    subject_id,
                } => {
                    ui.label(format!(
                        "Submitting DSAR export for {subject_type}:{subject_id}..."
                    ));
                }
                DsarExportViewState::InProgress {
                    job_id,
                    status,
                    progress_pct,
                    cancelable,
                } => {
                    let pct = progress_pct
                        .map(|p| format!(" ({p}%)"))
                        .unwrap_or_default();
                    ui.horizontal(|ui| {
                        ui.colored_label(
                            tone_color(PrivacyBadgeTone::Info),
                            format!("Job {job_id}: {status}{pct}"),
                        );
                        if *cancelable && ui.button("Cancel Export").clicked() {
                            match state.cancel_dsar_export() {
                                Ok(intent) => events.emitted_intents.push(intent),
                                Err(err) => events.validation_error = Some(err),
                            }
                        }
                    });
                }
                DsarExportViewState::Ready {
                    job_id,
                    status,
                    bundle_sha256,
                    download_url,
                } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Success),
                        format!("Export {job_id} ({status}) ready for authorized download."),
                    );
                    if let Some(sha) = bundle_sha256 {
                        ui.label(format!("SHA-256: {sha}"));
                    }
                    if let Some(url) = download_url {
                        ui.label(format!("Endpoint: {url}"));
                    }
                    if ui.button("Download Export Bundle").clicked() {
                        match state.request_dsar_download() {
                            Ok(intent) => events.emitted_intents.push(intent),
                            Err(err) => events.validation_error = Some(err),
                        }
                    }
                }
                DsarExportViewState::Cancelled { job_id } => {
                    ui.label(format!("Export {job_id} cancelled."));
                }
                DsarExportViewState::Failed { error } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Danger),
                        format!("Export failed: {error}"),
                    );
                }
            }
        });

        ui.add_space(6.0);

        // 2. Two-Step Erasure Card
        card_frame.show(ui, |ui| {
            ui.label(RichText::new("Two-Step Data Erasure").strong());
            ui.horizontal(|ui| {
                ui.label("Reason (optional):");
                ui.text_edit_singleline(&mut draft.erasure_reason);
                let preview_btn = egui::Button::new("Preview Erasure");
                if ui
                    .add_enabled(vm.can_request_erasure_preview, preview_btn)
                    .clicked()
                {
                    let reason = if draft.erasure_reason.trim().is_empty() {
                        None
                    } else {
                        Some(draft.erasure_reason.trim().to_owned())
                    };
                    match state.request_erasure_preview(
                        draft.subject_type.clone(),
                        draft.subject_id.clone(),
                        reason,
                    ) {
                        Ok(intent) => events.emitted_intents.push(intent),
                        Err(err) => events.validation_error = Some(err),
                    }
                }
            });

            match &vm.erasure {
                ErasureWorkflowState::Idle => {
                    ui.label("Step 1: Run Preview Erasure to inspect affected record counts.");
                }
                ErasureWorkflowState::PreviewLoading {
                    subject_type,
                    subject_id,
                } => {
                    ui.label(format!(
                        "Loading erasure preview for {subject_type}:{subject_id}..."
                    ));
                }
                ErasureWorkflowState::PreviewBlockedByLegalHold {
                    job_id,
                    blocking_hold_ids,
                    ..
                } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Warning),
                        format!(
                            "Erasure preview {job_id} is blocked by active legal holds: {}",
                            blocking_hold_ids.join(", ")
                        ),
                    );
                    if ui.button("Dismiss").clicked() {
                        state.cancel_erasure();
                    }
                }
                ErasureWorkflowState::AwaitingExplicitConfirmation {
                    job_id,
                    estimated_counts,
                    total_estimated_records,
                    acknowledged_irreversible,
                    confirmation_text,
                    ..
                } => {
                    ui.label(format!(
                        "Preview {job_id}: {total_estimated_records} estimated record(s) will be permanently erased:"
                    ));
                    for (cat, count) in estimated_counts {
                        ui.label(format!("  - {cat}: {count}"));
                    }

                    let mut ack = *acknowledged_irreversible;
                    if ui
                        .checkbox(
                            &mut ack,
                            "I understand this erasure is permanent and irreversible",
                        )
                        .changed()
                    {
                        let _ = state.set_erasure_irreversible_acknowledged(ack);
                    }

                    let mut phrase = confirmation_text.clone();
                    ui.horizontal(|ui| {
                        ui.label(format!(
                            "Type {ERASURE_CONFIRMATION_PHRASE} to enable confirmation:"
                        ));
                        if ui.text_edit_singleline(&mut phrase).changed() {
                            let _ = state.set_erasure_confirmation_text(phrase);
                        }
                    });

                    let updated_vm = state.project();
                    events.confirm_erasure_enabled = updated_vm.can_confirm_erasure;
                    ui.horizontal(|ui| {
                        let confirm_btn = egui::Button::new(
                            RichText::new("Confirm Permanent Erasure")
                                .strong()
                                .color(to_color32(pal.stop_fg)),
                        )
                        .fill(to_color32(pal.stop_bg));
                        if ui
                            .add_enabled(updated_vm.can_confirm_erasure, confirm_btn)
                            .clicked()
                        {
                            match state.confirm_erasure() {
                                Ok(intent) => events.emitted_intents.push(intent),
                                Err(err) => events.validation_error = Some(err),
                            }
                        }
                        if ui.button("Cancel Erasure").clicked() {
                            state.cancel_erasure();
                        }
                    });
                }
                ErasureWorkflowState::Confirming { job_id } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Info),
                        format!("Executing permanent erasure job {job_id}..."),
                    );
                }
                ErasureWorkflowState::PartialFailure {
                    job_id,
                    completed_summary,
                    failed_stores,
                    retryable,
                } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Warning),
                        format!(
                            "Partial erasure ({job_id}): {completed_summary}. Failed stores: {}",
                            failed_stores.join(", ")
                        ),
                    );
                    ui.horizontal(|ui| {
                        if *retryable && ui.button("Retry Failed Stores").clicked() {
                            match state.retry_erasure() {
                                Ok(intent) => events.emitted_intents.push(intent),
                                Err(err) => events.validation_error = Some(err),
                            }
                        }
                        if ui.button("Reset").clicked() {
                            state.cancel_erasure();
                        }
                    });
                }
                ErasureWorkflowState::Completed {
                    job_id,
                    receipt_summary,
                } => {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Success),
                        format!("Erasure {job_id} completed: {receipt_summary}"),
                    );
                }
                ErasureWorkflowState::Failed { job_id, error } => {
                    let prefix = job_id
                        .as_deref()
                        .map(|id| format!("Erasure {id} failed: "))
                        .unwrap_or_else(|| "Erasure failed: ".to_owned());
                    ui.colored_label(tone_color(PrivacyBadgeTone::Danger), format!("{prefix}{error}"));
                }
            }
        });

        ui.add_space(6.0);

        // 3. Retention Policies Card
        card_frame.show(ui, |ui| {
            ui.label(RichText::new("Retention Policies").strong());
            if let Some(reason) = &vm.admin_gate_reason {
                ui.colored_label(tone_color(PrivacyBadgeTone::Neutral), reason);
            }
            if vm.retention_policies.is_empty() {
                ui.label("No retention policies loaded.");
            } else {
                for pol in &vm.retention_policies {
                    let days_entry = draft
                        .retention_days_drafts
                        .entry(pol.data_category.clone())
                        .or_insert_with(|| pol.retention_days.to_string());
                    let enabled_entry = draft
                        .retention_enabled_drafts
                        .entry(pol.data_category.clone())
                        .or_insert(pol.enabled);

                    ui.horizontal(|ui| {
                        ui.label(RichText::new(&pol.data_category).strong());
                        if vm.is_privacy_admin {
                            ui.label("Days:");
                            ui.text_edit_singleline(days_entry);
                            ui.checkbox(enabled_entry, "Enabled");
                            if ui.button("Save").clicked() {
                                match days_entry.trim().parse::<u32>() {
                                    Ok(days) => {
                                        match state.request_retention_policy_update(
                                            pol.data_category.clone(),
                                            days,
                                            *enabled_entry,
                                        ) {
                                            Ok(intent) => events.emitted_intents.push(intent),
                                            Err(err) => events.validation_error = Some(err),
                                        }
                                    }
                                    Err(_) => {
                                        events.validation_error =
                                            Some(PrivacyWorkflowError::InvalidRetentionDays {
                                                requested: 0,
                                                min: MIN_RETENTION_DAYS,
                                                max: MAX_RETENTION_DAYS,
                                            });
                                    }
                                }
                            }
                        } else {
                            let status = if pol.enabled { "enabled" } else { "disabled" };
                            ui.label(format!("{} days ({status})", pol.retention_days));
                        }
                    });
                }
            }
        });

        ui.add_space(6.0);

        // 4. Role-Aware Admin Controls (Legal Holds & Retention GC)
        if vm.is_privacy_admin {
            events.rendered_admin_controls = true;
            card_frame.show(ui, |ui| {
                ui.label(RichText::new("Admin Controls: Legal Holds & Retention GC").strong());

                // Place legal hold form
                ui.horizontal(|ui| {
                    ui.label("Place Hold:");
                    egui::ComboBox::from_id_salt("privacy_hold_subject_type")
                        .selected_text(&draft.legal_hold_subject_type)
                        .show_ui(ui, |ui| {
                            for scope in ["user", "workspace", "tenant"] {
                                ui.selectable_value(
                                    &mut draft.legal_hold_subject_type,
                                    scope.to_owned(),
                                    scope,
                                );
                            }
                        });
                    ui.text_edit_singleline(&mut draft.legal_hold_subject_id);
                    ui.text_edit_singleline(&mut draft.legal_hold_reason);
                    if ui.button("Place Legal Hold").clicked() {
                        match state.request_place_legal_hold(
                            draft.legal_hold_subject_type.clone(),
                            draft.legal_hold_subject_id.clone(),
                            draft.legal_hold_reason.clone(),
                        ) {
                            Ok(intent) => events.emitted_intents.push(intent),
                            Err(err) => events.validation_error = Some(err),
                        }
                    }
                });

                // Existing legal holds list
                if vm.legal_holds.is_empty() {
                    ui.label("No legal holds recorded.");
                } else {
                    for hold in &vm.legal_holds {
                        ui.horizontal(|ui| {
                            let badge = if hold.active { "ACTIVE" } else { "RELEASED" };
                            ui.colored_label(
                                tone_color(hold.badge_tone),
                                format!(
                                    "[{badge}] {} ({}:{}) — {}",
                                    hold.id, hold.subject_type, hold.subject_id, hold.reason
                                ),
                            );
                            if hold.active && ui.button("Release Hold").clicked() {
                                match state.request_release_legal_hold(hold.id.clone()) {
                                    Ok(intent) => events.emitted_intents.push(intent),
                                    Err(err) => events.validation_error = Some(err),
                                }
                            }
                        });
                    }
                }

                ui.separator();

                // Retention GC trigger
                ui.horizontal(|ui| {
                    ui.label("Retention GC Batch Limit:");
                    ui.text_edit_singleline(&mut draft.retention_gc_batch_limit);
                    if ui.button("Run Retention GC").clicked() {
                        let batch_limit = draft.retention_gc_batch_limit.trim().parse::<u32>().ok();
                        match state.request_retention_gc(batch_limit) {
                            Ok(intent) => events.emitted_intents.push(intent),
                            Err(err) => events.validation_error = Some(err),
                        }
                    }
                });
                if let Some(summary) = &vm.last_retention_gc_summary {
                    ui.label(format!("Last GC Run: {summary}"));
                }
            });
        } else {
            card_frame.show(ui, |ui| {
                ui.label(RichText::new("Admin Controls (Restricted)").strong());
                ui.colored_label(
                    tone_color(PrivacyBadgeTone::Neutral),
                    PRIVACY_ADMIN_GATE_MESSAGE,
                );
                if vm.has_active_legal_holds {
                    ui.colored_label(
                        tone_color(PrivacyBadgeTone::Warning),
                        format!(
                            "{} active legal hold(s) currently apply to this workspace/tenant.",
                            vm.active_legal_hold_count
                        ),
                    );
                }
            });
        }

        // 5. Recent Privacy Jobs
        if !vm.jobs.is_empty() {
            ui.add_space(6.0);
            card_frame.show(ui, |ui| {
                ui.label(RichText::new("Recent Privacy Jobs").strong());
                for job in &vm.jobs {
                    ui.colored_label(
                        tone_color(job.badge_tone),
                        format!(
                            "[{}] {} ({}) — {}:{}",
                            job.status, job.kind, job.id, job.subject_type, job.subject_id
                        ),
                    );
                }
            });
        }

        events
    }
}
