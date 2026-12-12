use client_app_desktop::cli::CliConfig;
use client_app_desktop::fonts::LoadedFontInfo;
use client_app_desktop::product_bridge::PrivacyBridgeOutcome;
use client_app_desktop::state::{CenterView, DesktopAppState};
use client_transport::privacy::{
    DsarCancelResponse, DsarDownloadResponse, DsarExportResponse, ErasureConfirmResponse,
    ErasurePreviewResponse, LegalHoldSummary, PrivacyDataCategory, PrivacyJobStatus,
    PrivacySubjectType, ReleaseLegalHoldResponse, RetentionPolicySummary, RunRetentionGcResponse,
};
use client_ui_model::SettingsSectionId;
use client_view_model::{
    DsarExportViewState, ERASURE_CONFIRMATION_PHRASE, ErasureWorkflowState, PrivacyActionIntent,
};
use serde_json::json;
use std::collections::BTreeMap;

#[test]
fn desktop_settings_mounts_and_renders_privacy_panel_with_role_gating() {
    let ctx = egui::Context::default();
    let cli = CliConfig::default();
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());

    // Start in Settings -> General & System Status
    app.center_view = CenterView::Settings;
    assert_eq!(
        app.core.workspace.active_settings_section,
        SettingsSectionId::General
    );
    let mut out = ctx.run_ui(egui::RawInput::default(), |ui| {
        app.render_ui(ui);
    });
    out.textures_delta.clear();

    // Navigate to Settings -> Privacy & Data Lifecycle as non-admin member (fail-closed)
    app.open_privacy_settings();
    assert_eq!(app.center_view, CenterView::Settings);
    assert_eq!(
        app.core.workspace.active_settings_section,
        SettingsSectionId::Privacy
    );
    let mut out_member = ctx.run_ui(egui::RawInput::default(), |ui| {
        app.render_ui(ui);
    });
    out_member.textures_delta.clear();
    assert!(
        !app.last_privacy_events.rendered_admin_controls,
        "non-admin member must not render privacy admin controls"
    );
    assert!(
        !app.last_privacy_events.confirm_erasure_enabled,
        "erasure confirmation must remain disabled before preview + ack + ERASE"
    );

    // Elevate to privacy admin and re-render
    app.core.workspace.set_privacy_admin(true);
    let mut out_admin = ctx.run_ui(egui::RawInput::default(), |ui| {
        app.render_ui(ui);
    });
    out_admin.textures_delta.clear();
    assert!(
        app.last_privacy_events.rendered_admin_controls,
        "privacy admin must render legal hold and retention GC controls"
    );
}

#[test]
fn desktop_privacy_bridge_outcomes_drive_dsar_erasure_retention_and_admin_state() {
    let ctx = egui::Context::default();
    let cli = CliConfig::default();
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());
    app.core.workspace.set_privacy_admin(true);
    app.open_privacy_settings();

    // 1. DSAR export in-progress -> cancelled
    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::DsarExportRequested(
        DsarExportResponse {
            job_id: "dsar-1".to_string(),
            status: PrivacyJobStatus::Running,
            subject_type: PrivacySubjectType::User,
            subject_id: "u-1".to_string(),
            progress_pct: Some(45),
            cancelable: true,
            bundle_sha256: None,
            download_url: None,
            record_counts: BTreeMap::new(),
            created_at: None,
        },
    ));
    assert!(matches!(
        app.privacy_state.dsar_export,
        DsarExportViewState::InProgress {
            ref job_id,
            progress_pct: Some(45),
            cancelable: true,
            ..
        } if job_id == "dsar-1"
    ));

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::DsarExportCancelled(
        DsarCancelResponse {
            job_id: "dsar-1".to_string(),
            status: PrivacyJobStatus::Cancelled,
            cancelled_at: Some("2026-12-12T05:00:00Z".to_string()),
            message: None,
        },
    ));
    assert!(matches!(
        app.privacy_state.dsar_export,
        DsarExportViewState::Cancelled { ref job_id } if job_id == "dsar-1"
    ));

    // 2. DSAR export ready -> download
    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::DsarExportRequested(
        DsarExportResponse {
            job_id: "dsar-2".to_string(),
            status: PrivacyJobStatus::Completed,
            subject_type: PrivacySubjectType::User,
            subject_id: "u-1".to_string(),
            progress_pct: Some(100),
            cancelable: false,
            bundle_sha256: Some("abc123".to_string()),
            download_url: Some("/v1/privacy/dsar/dsar-2/download".to_string()),
            record_counts: BTreeMap::new(),
            created_at: None,
        },
    ));
    assert!(matches!(
        app.privacy_state.dsar_export,
        DsarExportViewState::Ready { ref job_id, .. } if job_id == "dsar-2"
    ));
    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::DsarExportDownloaded(
        DsarDownloadResponse {
            job_id: "dsar-2".to_string(),
            bundle_sha256: Some("abc123".to_string()),
            download_url: None,
            content_type: Some("application/gzip".to_string()),
            bytes_size: Some(2048),
            bundle: None,
        },
    ));
    assert!(app.status_notice.contains("2048 bytes"));

    // 3. Two-step Erasure preview -> ack + ERASE phrase -> partial -> retry -> completed
    let mut counts = BTreeMap::new();
    counts.insert("messages".to_string(), 12);
    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::ErasurePreviewed(
        ErasurePreviewResponse {
            job_id: "erase-1".to_string(),
            status: PrivacyJobStatus::Previewed,
            subject_type: PrivacySubjectType::User,
            subject_id: "u-1".to_string(),
            confirm_token: Some("tok-one-time".to_string()),
            blocked_by_legal_hold: false,
            blocking_hold_ids: Vec::new(),
            active_legal_holds: Vec::new(),
            estimated_counts: counts,
            expires_at: None,
        },
    ));
    app.privacy_state
        .set_erasure_irreversible_acknowledged(true)
        .unwrap();
    app.privacy_state
        .set_erasure_confirmation_text(ERASURE_CONFIRMATION_PHRASE)
        .unwrap();
    let mut out_ready = ctx.run_ui(egui::RawInput::default(), |ui| {
        app.render_ui(ui);
    });
    out_ready.textures_delta.clear();
    assert!(
        app.last_privacy_events.confirm_erasure_enabled,
        "confirm erasure must enable once preview + ack + ERASE are satisfied"
    );

    let confirm_intent = app.privacy_state.confirm_erasure().unwrap();
    assert!(matches!(
        confirm_intent,
        PrivacyActionIntent::ConfirmErasure { ref job_id, .. } if job_id == "erase-1"
    ));
    app.handle_privacy_intent(confirm_intent);
    assert!(app.status_notice.contains("--server"));

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::ErasureConfirmed(
        ErasureConfirmResponse {
            job_id: "erase-1".to_string(),
            status: PrivacyJobStatus::Partial,
            receipt: json!({"deleted": 10}),
            retryable: true,
            failed_stores: vec!["blob_store".to_string()],
            blocked_by_legal_hold: false,
            error_code: None,
            completed_at: None,
        },
    ));
    assert!(matches!(
        app.privacy_state.erasure,
        ErasureWorkflowState::PartialFailure {
            ref job_id,
            retryable: true,
            ..
        } if job_id == "erase-1"
    ));

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::ErasureRetried(
        ErasureConfirmResponse {
            job_id: "erase-1".to_string(),
            status: PrivacyJobStatus::Completed,
            receipt: json!({"deleted": 12}),
            retryable: false,
            failed_stores: Vec::new(),
            blocked_by_legal_hold: false,
            error_code: None,
            completed_at: Some("2026-12-12T05:05:00Z".to_string()),
        },
    ));
    assert!(matches!(
        app.privacy_state.erasure,
        ErasureWorkflowState::Completed { ref job_id, .. } if job_id == "erase-1"
    ));

    // 4. Retention policy update + Legal Hold place/release + Retention GC
    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::RetentionPolicyUpdated(
        RetentionPolicySummary {
            id: Some("rp-1".to_string()),
            data_category: PrivacyDataCategory::Messages,
            retention_days: 90,
            enabled: true,
            updated_by: None,
            updated_at: None,
        },
    ));
    assert_eq!(app.privacy_state.retention_policies.len(), 1);
    assert_eq!(app.privacy_state.retention_policies[0].retention_days, 90);

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::LegalHoldPlaced(LegalHoldSummary {
        id: "lh-1".to_string(),
        subject_type: PrivacySubjectType::User,
        subject_id: "u-2".to_string(),
        reason: "litigation".to_string(),
        placed_by: None,
        placed_at: Some("2026-12-12T05:00:00Z".to_string()),
        released_at: None,
        released_by: None,
    }));
    assert_eq!(app.privacy_state.legal_holds.len(), 1);
    assert!(app.privacy_state.legal_holds[0].active);

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::LegalHoldReleased(
        ReleaseLegalHoldResponse {
            legal_hold: LegalHoldSummary {
                id: "lh-1".to_string(),
                subject_type: PrivacySubjectType::User,
                subject_id: "u-2".to_string(),
                reason: "litigation".to_string(),
                placed_by: None,
                placed_at: Some("2026-12-12T05:00:00Z".to_string()),
                released_at: Some("2026-12-12T05:10:00Z".to_string()),
                released_by: None,
            },
        },
    ));
    assert!(!app.privacy_state.legal_holds[0].active);

    app.apply_privacy_bridge_outcome(PrivacyBridgeOutcome::RetentionGcTriggered(
        RunRetentionGcResponse {
            job_id: Some("gc-1".to_string()),
            status: Some(PrivacyJobStatus::Completed),
            deleted_counts: BTreeMap::new(),
            total_deleted_rows: 42,
            deferred: false,
            retry_after_s: None,
            skipped_legal_hold: false,
        },
    ));
    assert!(
        app.privacy_state
            .last_retention_gc_summary
            .as_deref()
            .unwrap_or_default()
            .contains("42 rows")
    );
}
