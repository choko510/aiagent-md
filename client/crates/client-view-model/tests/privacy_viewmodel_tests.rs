use client_view_model::{
    DsarExportViewState, ERASURE_CONFIRMATION_PHRASE, ErasurePreviewInput, ErasureWorkflowState,
    LegalHoldItemViewModel, MAX_RETENTION_DAYS, MIN_RETENTION_DAYS, PrivacyActionIntent,
    PrivacyBadgeTone, PrivacyJobItemViewModel, PrivacyViewModelState, PrivacyWorkflowError,
    RetentionPolicyItemViewModel, render_privacy_settings_section_html,
};
use std::collections::BTreeMap;

#[test]
fn two_step_erasure_forbids_one_click_confirm_and_requires_explicit_acknowledgment_and_phrase() {
    let mut state = PrivacyViewModelState::new();

    // Cannot confirm from Idle (never one-click destructive delete).
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm)
    );
    let vm_idle = state.project();
    assert!(vm_idle.can_request_erasure_preview);
    assert!(!vm_idle.can_acknowledge_erasure);
    assert!(!vm_idle.can_confirm_erasure);

    // Step 1: request preview.
    let preview_intent = state
        .request_erasure_preview("user", "usr-100", Some("GDPR Article 17".to_owned()))
        .expect("preview intent");
    assert_eq!(
        preview_intent,
        PrivacyActionIntent::PreviewErasure {
            subject_type: "user".to_owned(),
            subject_id: "usr-100".to_owned(),
            reason: Some("GDPR Article 17".to_owned()),
        }
    );
    assert!(matches!(
        state.erasure,
        ErasureWorkflowState::PreviewLoading { .. }
    ));
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm)
    );

    // Server returns preview with one-time confirm token via structured ErasurePreviewInput.
    let mut counts = BTreeMap::new();
    counts.insert("messages".to_owned(), 42);
    counts.insert("memories".to_owned(), 8);
    let preview_input = ErasurePreviewInput {
        job_id: "job-erase-1".to_owned(),
        subject_type: "user".to_owned(),
        subject_id: "usr-100".to_owned(),
        blocked_by_legal_hold: false,
        blocking_hold_ids: vec![],
        confirm_token: Some("tok_secret_confirm_123".to_owned()),
        estimated_counts: counts,
    };
    assert!(!format!("{preview_input:?}").contains("tok_secret_confirm_123"));
    assert!(format!("{preview_input:?}").contains("<REDACTED>"));

    state.apply_erasure_preview(preview_input);

    // Token must be redacted in Debug output.
    let dbg = format!("{:?}", state.erasure);
    assert!(!dbg.contains("tok_secret_confirm_123"));
    assert!(dbg.contains("<REDACTED>"));

    // Step 2a: before acknowledging irreversibility, confirm must fail!
    let vm_unack = state.project();
    assert!(vm_unack.can_acknowledge_erasure);
    assert!(!vm_unack.can_confirm_erasure);
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::ExplicitAcknowledgmentRequired)
    );

    // Acknowledge irreversibility checkbox — still blocked until confirmation phrase entered!
    state
        .set_erasure_irreversible_acknowledged(true)
        .expect("acknowledge");
    assert!(!state.project().can_confirm_erasure);
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::ConfirmationTextMismatch {
            expected: ERASURE_CONFIRMATION_PHRASE.to_owned(),
        })
    );

    // Enter explicit confirmation phrase ("ERASE").
    state
        .set_erasure_confirmation_text(ERASURE_CONFIRMATION_PHRASE)
        .expect("set confirmation phrase");
    let vm_ack = state.project();
    assert!(vm_ack.erasure_confirmation_phrase_matched);
    assert!(vm_ack.can_confirm_erasure);

    // Step 2c: confirm emits ConfirmErasure intent and transitions to Confirming.
    let confirm_intent = state.confirm_erasure().expect("confirm intent");
    assert_eq!(
        confirm_intent,
        PrivacyActionIntent::ConfirmErasure {
            job_id: "job-erase-1".to_owned(),
            confirm_token: "tok_secret_confirm_123".to_owned(),
        }
    );
    assert!(!format!("{confirm_intent:?}").contains("tok_secret_confirm_123"));
    assert!(matches!(
        state.erasure,
        ErasureWorkflowState::Confirming { .. }
    ));

    // Durable partial failure -> retry -> completion.
    state.apply_erasure_partial(
        "job-erase-1",
        "Deleted 50 DB rows; blob unlink pending",
        vec!["blob_storage".to_owned()],
        true,
    );
    let vm_partial = state.project();
    assert!(vm_partial.can_retry_erasure);
    let retry_intent = state.retry_erasure().expect("retry intent");
    assert_eq!(
        retry_intent,
        PrivacyActionIntent::RetryErasure {
            job_id: "job-erase-1".to_owned(),
        }
    );

    state.apply_erasure_confirmed("job-erase-1", "Deleted 50 records across 2 stores");
    assert!(matches!(
        state.erasure,
        ErasureWorkflowState::Completed { .. }
    ));
}

#[test]
fn erasure_preview_blocked_by_legal_hold_cannot_be_confirmed() {
    let mut state = PrivacyViewModelState::new();
    state
        .request_erasure_preview("user", "usr-held", None)
        .expect("preview");
    state.apply_erasure_preview(ErasurePreviewInput {
        job_id: "job-blocked-1".to_owned(),
        subject_type: "user".to_owned(),
        subject_id: "usr-held".to_owned(),
        blocked_by_legal_hold: true,
        blocking_hold_ids: vec!["hold-99".to_owned()],
        confirm_token: None,
        estimated_counts: BTreeMap::new(),
    });

    assert!(matches!(
        state.erasure,
        ErasureWorkflowState::PreviewBlockedByLegalHold { .. }
    ));
    let vm = state.project();
    assert!(!vm.can_confirm_erasure);
    assert!(!vm.can_acknowledge_erasure);
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::BlockedByActiveLegalHold {
            blocking_hold_ids: vec!["hold-99".to_owned()],
        })
    );

    state.cancel_erasure();
    assert_eq!(state.erasure, ErasureWorkflowState::Idle);
}

#[test]
fn privacy_view_model_projects_async_dsar_role_gated_admin_controls_and_html() {
    let mut state = PrivacyViewModelState::new();
    // Non-admin member cannot mutate retention, legal holds, or retention GC (fail-closed).
    assert!(!state.is_privacy_admin);
    assert_eq!(
        state.request_retention_policy_update("messages", 180, true),
        Err(PrivacyWorkflowError::AdminRoleRequired)
    );
    assert_eq!(
        state.request_place_legal_hold("user", "u-1", "Audit"),
        Err(PrivacyWorkflowError::AdminRoleRequired)
    );
    assert_eq!(
        state.request_release_legal_hold("hold-1"),
        Err(PrivacyWorkflowError::AdminRoleRequired)
    );
    assert_eq!(
        state.request_retention_gc(Some(500)),
        Err(PrivacyWorkflowError::AdminRoleRequired)
    );
    let member_html = render_privacy_settings_section_html(&state.project());
    assert!(member_html.contains("data-privacy-admin-gate=\"true\""));
    assert!(!member_html.contains("data-privacy-panel=\"admin\""));
    assert!(!member_html.contains("<script"));
    assert!(!member_html.contains("style="));

    // Async DSAR workflow: submit -> queued/running -> cancel -> re-run -> completed -> download.
    let dsar_intent = state
        .trigger_dsar_export("user", "u-1")
        .expect("dsar intent");
    assert_eq!(
        dsar_intent,
        PrivacyActionIntent::TriggerDsarExport {
            subject_type: "user".to_owned(),
            subject_id: "u-1".to_owned(),
        }
    );
    state.apply_dsar_export_progress("dsar-55", "running", Some(45), true);
    let vm_running = state.project();
    assert!(vm_running.can_cancel_dsar);
    assert!(!vm_running.can_download_dsar);
    let cancel_intent = state.cancel_dsar_export().expect("cancel dsar");
    assert_eq!(
        cancel_intent,
        PrivacyActionIntent::CancelDsarExport {
            job_id: "dsar-55".to_owned(),
        }
    );
    state.apply_dsar_export_cancelled("dsar-55");
    assert!(matches!(
        state.dsar_export,
        DsarExportViewState::Cancelled { .. }
    ));

    state.apply_dsar_export_ready(
        "dsar-56",
        "completed",
        Some("sha256-abc".to_owned()),
        Some("/v1/privacy/dsar/dsar-56/download".to_owned()),
    );
    assert!(state.project().can_download_dsar);
    let dl_intent = state.request_dsar_download().expect("download intent");
    assert_eq!(
        dl_intent,
        PrivacyActionIntent::DownloadDsarExport {
            job_id: "dsar-56".to_owned(),
            download_url: "/v1/privacy/dsar/dsar-56/download".to_owned(),
        }
    );

    // Elevate to admin and verify retention, legal holds, and retention GC intents.
    state.set_privacy_admin(true);
    state.set_jobs(vec![
        PrivacyJobItemViewModel {
            id: "j-1".to_owned(),
            kind: "dsar_export".to_owned(),
            subject_type: "user".to_owned(),
            subject_id: "u-1".to_owned(),
            status: "running".to_owned(),
            badge_tone: PrivacyJobItemViewModel::tone_for_status("running"),
            error_code: None,
            created_at: Some("2026-12-12T01:00:00Z".to_owned()),
            completed_at: None,
        },
        PrivacyJobItemViewModel {
            id: "j-2".to_owned(),
            kind: "erasure".to_owned(),
            subject_type: "user".to_owned(),
            subject_id: "u-2".to_owned(),
            status: "blocked_legal_hold".to_owned(),
            badge_tone: PrivacyJobItemViewModel::tone_for_status("blocked_legal_hold"),
            error_code: Some("LEGAL_HOLD_ACTIVE".to_owned()),
            created_at: Some("2026-12-12T00:30:00Z".to_owned()),
            completed_at: None,
        },
    ]);
    state.set_legal_holds(vec![
        LegalHoldItemViewModel {
            id: "hold-active".to_owned(),
            subject_type: "user".to_owned(),
            subject_id: "u-2".to_owned(),
            reason: "Preservation".to_owned(),
            placed_at: Some("2026-12-10T00:00:00Z".to_owned()),
            released_at: None,
            active: true,
            badge_tone: PrivacyBadgeTone::Warning,
        },
        LegalHoldItemViewModel {
            id: "hold-released".to_owned(),
            subject_type: "user".to_owned(),
            subject_id: "u-3".to_owned(),
            reason: "Closed matter".to_owned(),
            placed_at: Some("2026-12-01T00:00:00Z".to_owned()),
            released_at: Some("2026-12-05T00:00:00Z".to_owned()),
            active: false,
            badge_tone: PrivacyBadgeTone::Neutral,
        },
    ]);

    // Retention policy bounds check.
    assert_eq!(
        state.request_retention_policy_update("messages", 0, true),
        Err(PrivacyWorkflowError::InvalidRetentionDays {
            requested: 0,
            min: MIN_RETENTION_DAYS,
            max: MAX_RETENTION_DAYS,
        })
    );
    assert_eq!(
        state.request_retention_policy_update("messages", 3651, true),
        Err(PrivacyWorkflowError::InvalidRetentionDays {
            requested: 3651,
            min: MIN_RETENTION_DAYS,
            max: MAX_RETENTION_DAYS,
        })
    );
    let ret_intent = state
        .request_retention_policy_update("messages", 180, true)
        .expect("valid retention update");
    assert_eq!(
        ret_intent,
        PrivacyActionIntent::UpdateRetentionPolicy {
            data_category: "messages".to_owned(),
            retention_days: 180,
            enabled: true,
        }
    );
    state.apply_retention_policy_updated(RetentionPolicyItemViewModel {
        data_category: "messages".to_owned(),
        retention_days: 180,
        enabled: true,
        updated_at: Some("2026-12-12T02:00:00Z".to_owned()),
    });

    assert_eq!(
        state
            .request_place_legal_hold("user", "u-9", "Regulatory audit")
            .expect("place hold"),
        PrivacyActionIntent::PlaceLegalHold {
            subject_type: "user".to_owned(),
            subject_id: "u-9".to_owned(),
            reason: "Regulatory audit".to_owned(),
        }
    );
    assert_eq!(
        state
            .request_release_legal_hold("hold-active")
            .expect("release hold"),
        PrivacyActionIntent::ReleaseLegalHold {
            hold_id: "hold-active".to_owned(),
        }
    );
    assert_eq!(
        state.request_retention_gc(Some(250)).expect("retention gc"),
        PrivacyActionIntent::TriggerRetentionGc {
            batch_limit: Some(250),
        }
    );
    state.apply_retention_gc_summary("Deleted 10 expired rows");

    let vm = state.project();
    assert!(vm.is_privacy_admin);
    assert!(vm.admin_gate_reason.is_none());
    assert_eq!(vm.active_legal_hold_count, 1);
    assert!(vm.has_active_legal_holds);
    assert_eq!(vm.pending_job_count, 1);
    assert_eq!(vm.blocked_job_count, 1);
    assert_eq!(vm.retention_policies.len(), 1);
    assert_eq!(vm.retention_policies[0].retention_days, 180);

    let admin_html = render_privacy_settings_section_html(&vm);
    assert!(admin_html.contains("data-privacy-panel=\"admin\""));
    assert!(admin_html.contains("data-privacy-action=\"legal-hold-release\""));
    assert!(admin_html.contains("data-privacy-action=\"retention-gc-run\""));
    assert!(admin_html.contains("data-privacy-action=\"dsar-download\""));
    assert!(!admin_html.contains("<script"));
    assert!(!admin_html.contains("style="));
}
