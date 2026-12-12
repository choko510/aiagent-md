use client_view_model::{
    DsarExportViewState, ErasureWorkflowState, LegalHoldItemViewModel, MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS, PrivacyActionIntent, PrivacyBadgeTone, PrivacyJobItemViewModel,
    PrivacyViewModelState, PrivacyWorkflowError, RetentionPolicyItemViewModel,
};
use std::collections::BTreeMap;

#[test]
fn two_step_erasure_forbids_one_click_confirm_and_requires_explicit_acknowledgment() {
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
    // Still cannot confirm while preview is loading.
    assert_eq!(
        state.confirm_erasure(),
        Err(PrivacyWorkflowError::PreviewRequiredBeforeConfirm)
    );

    // Server returns preview with one-time confirm token.
    let mut counts = BTreeMap::new();
    counts.insert("messages".to_owned(), 42);
    counts.insert("memories".to_owned(), 8);
    state.apply_erasure_preview(
        "job-erase-1",
        "user",
        "usr-100",
        false,
        vec![],
        Some("tok_secret_confirm_123".to_owned()),
        counts,
    );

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

    // Explicitly acknowledge irreversibility.
    state
        .set_erasure_irreversible_acknowledged(true)
        .expect("acknowledge");
    let vm_ack = state.project();
    assert!(vm_ack.can_confirm_erasure);

    // Step 2b: confirm emits ConfirmErasure intent and transitions to Confirming.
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

    // Completion updates state cleanly.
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
    state.apply_erasure_preview(
        "job-blocked-1",
        "user",
        "usr-held",
        true,
        vec!["hold-99".to_owned()],
        None,
        BTreeMap::new(),
    );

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

    // Cancelling returns to Idle cleanly.
    state.cancel_erasure();
    assert_eq!(state.erasure, ErasureWorkflowState::Idle);
}

#[test]
fn privacy_view_model_projects_jobs_active_holds_dsar_and_retention_updates() {
    let mut state = PrivacyViewModelState::new();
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

    // Trigger DSAR export.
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
    state.apply_dsar_export_ready(
        "dsar-55",
        "completed",
        Some("sha256-abc".to_owned()),
        Some("/v1/privacy/jobs/dsar-55/download".to_owned()),
    );
    assert!(matches!(state.dsar_export, DsarExportViewState::Ready { .. }));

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

    let vm = state.project();
    assert_eq!(vm.active_legal_hold_count, 1);
    assert!(vm.has_active_legal_holds);
    assert_eq!(vm.pending_job_count, 1);
    assert_eq!(vm.blocked_job_count, 1);
    assert_eq!(vm.retention_policies.len(), 1);
    assert_eq!(vm.retention_policies[0].retention_days, 180);
}
