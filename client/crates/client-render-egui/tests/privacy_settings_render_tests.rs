use client_render_egui::{
    SettingsPrivacyDraft, SettingsPrivacyEvents, SettingsPrivacyPanel, render_settings_section_bar,
};
use client_theme::ProtectedShellInvariants;
use client_ui_model::SettingsSectionId;
use client_view_model::{
    ERASURE_CONFIRMATION_PHRASE, ErasurePreviewInput, LegalHoldItemViewModel, PrivacyBadgeTone,
    PrivacyJobItemViewModel, PrivacyViewModelState, RetentionPolicyItemViewModel,
};
use std::collections::BTreeMap;

fn run_privacy_frame(
    state: &mut PrivacyViewModelState,
    draft: &mut SettingsPrivacyDraft,
    active_section: &mut SettingsSectionId,
) -> SettingsPrivacyEvents {
    let ctx = egui::Context::default();
    let invariants = ProtectedShellInvariants::default();
    let mut events = SettingsPrivacyEvents::default();
    let mut out = ctx.run_ui(egui::RawInput::default(), |ui| {
        egui::CentralPanel::default().show(ui, |ui| {
            let _ = render_settings_section_bar(ui, active_section);
            if *active_section == SettingsSectionId::Privacy {
                events = SettingsPrivacyPanel::render(ui, state, draft, &invariants);
            }
        });
    });
    out.textures_delta.clear();
    events
}

#[test]
fn settings_privacy_panel_gates_admin_controls_for_member_and_shows_for_admin() {
    let mut state = PrivacyViewModelState::new();
    state.set_retention_policies(vec![RetentionPolicyItemViewModel {
        data_category: "messages".to_owned(),
        retention_days: 90,
        enabled: true,
        updated_at: Some("2026-12-12T00:00:00Z".to_owned()),
    }]);
    state.set_legal_holds(vec![LegalHoldItemViewModel {
        id: "hold-1".to_owned(),
        subject_type: "user".to_owned(),
        subject_id: "usr-1".to_owned(),
        reason: "Preservation".to_owned(),
        placed_at: Some("2026-12-11T00:00:00Z".to_owned()),
        released_at: None,
        active: true,
        badge_tone: PrivacyBadgeTone::Warning,
    }]);
    state.set_jobs(vec![PrivacyJobItemViewModel {
        id: "job-1".to_owned(),
        kind: "dsar_export".to_owned(),
        subject_type: "user".to_owned(),
        subject_id: "usr-1".to_owned(),
        status: "running".to_owned(),
        badge_tone: PrivacyBadgeTone::Info,
        error_code: None,
        created_at: None,
        completed_at: None,
    }]);
    state.apply_dsar_export_progress("dsar-1", "running", Some(60), true);

    let mut draft = SettingsPrivacyDraft::for_user("usr-1");
    let mut section = SettingsSectionId::Privacy;

    // Non-admin member: admin controls MUST NOT render.
    let member_events = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(!member_events.rendered_admin_controls);
    assert!(!member_events.confirm_erasure_enabled);

    // Elevate to privacy admin: admin controls MUST render.
    state.set_privacy_admin(true);
    state.apply_retention_gc_summary("Deleted 12 expired rows");
    let admin_events = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(admin_events.rendered_admin_controls);
}

#[test]
fn settings_privacy_panel_enforces_two_step_erasure_gate_and_renders_partial_retry() {
    let mut state = PrivacyViewModelState::new();
    let mut draft = SettingsPrivacyDraft::for_user("usr-42");
    let mut section = SettingsSectionId::Privacy;

    let mut counts = BTreeMap::new();
    counts.insert("messages".to_owned(), 10);
    state.apply_erasure_preview(ErasurePreviewInput {
        job_id: "erase-42".to_owned(),
        subject_type: "user".to_owned(),
        subject_id: "usr-42".to_owned(),
        blocked_by_legal_hold: false,
        blocking_hold_ids: vec![],
        confirm_token: Some("tok_confirm_42".to_owned()),
        estimated_counts: counts,
    });

    // Before ack + phrase: Confirm button is disabled.
    let ev1 = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(!ev1.confirm_erasure_enabled);

    // After ack only (no phrase): Confirm button still disabled.
    state
        .set_erasure_irreversible_acknowledged(true)
        .expect("ack");
    let ev2 = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(!ev2.confirm_erasure_enabled);

    // After ack + explicit ERASE phrase: Confirm button enabled.
    state
        .set_erasure_confirmation_text(ERASURE_CONFIRMATION_PHRASE)
        .expect("phrase");
    let ev3 = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(ev3.confirm_erasure_enabled);

    // Partial failure + retryable renders cleanly.
    state.apply_erasure_partial(
        "erase-42",
        "DB rows erased; blob store failed",
        vec!["blob_storage".to_owned()],
        true,
    );
    let ev4 = run_privacy_frame(&mut state, &mut draft, &mut section);
    assert!(!ev4.confirm_erasure_enabled);
}
