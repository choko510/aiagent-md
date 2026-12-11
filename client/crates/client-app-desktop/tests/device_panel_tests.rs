use client_app_desktop::cli::CliConfig;
use client_app_desktop::device_panel::{
    AuditLogEntryView, DesktopAgentLaunchMode, DesktopRuntimeLifecycleState, DevicePanelAction,
    DevicePanelState, DeviceSubTab, DeviceUiEvent, DeviceUiSnapshotEvent, InFlightOperationView,
    LEGACY_CONTROL_PARITY_TABLE, LifecycleDraft, LocalConnectionDraft, LocalDeviceStatusBadge,
    LocalPolicySnapshotView, NativeExecSnapshotView, OperationExecutionState,
    RemoteDevicesViewModel, UNREACHABLE_STOP_WARNING_EN, UNREACHABLE_STOP_WARNING_JA, UiLocale,
    render_device_panel_with_platform,
};
use client_app_desktop::fonts::LoadedFontInfo;
use client_app_desktop::shell::{DesktopHostMutation, DesktopHostMutationOp};
use client_app_desktop::state::{CenterView, DesktopAppState, FrameTelemetry};
use client_core::{
    RemoteDeviceCapabilities, RemoteDeviceConsent, RemoteDeviceDetail, RemoteDeviceDispatch,
    RemoteDeviceExecutionPath, RemoteDeviceStatus, RemoteDeviceSummary, RemoteDevicesState,
};
use client_theme::{ProtectedShellInvariants, builtin_dark};
use egui::RawInput;
use std::fs;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

fn temp_state_dir(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "client-app-desktop-devtest-{tag}-{}-{nanos}",
        std::process::id()
    ));
    let _ = fs::create_dir_all(&dir);
    dir
}

fn run_headless_frame(
    ctx: &egui::Context,
    app: &mut DesktopAppState,
) -> (egui::FullOutput, FrameTelemetry) {
    let input = RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(1360.0, 860.0),
        )),
        ..Default::default()
    };
    let mut tel = FrameTelemetry::default();
    let full = ctx.run_ui(input, |ui| {
        tel = app.render_ui(ui);
    });
    (full, tel)
}

fn sample_remote_devices_state() -> RemoteDevicesState {
    let dev = RemoteDeviceSummary {
        device_id: "win-pc-01".to_string(),
        identity_id: "id-win-01".to_string(),
        display_name: "Workstation-WIN11".to_string(),
        origin: "https://spaces.example.com".to_string(),
        device_claim_epoch: 2,
        connection_generation: 5,
        revocation_generation: 0,
        online: true,
        paused: false,
        emergency_stopped: false,
        revoked: false,
        last_seen_at: Some("2026-12-11T00:00:00Z".to_string()),
        updated_at: Some("2026-12-11T00:00:00Z".to_string()),
    };
    RemoteDevicesState {
        execution_path: RemoteDeviceExecutionPath::ServerMediatedRestOnly,
        loading: false,
        error: None,
        capabilities: Some(RemoteDeviceCapabilities {
            state: "active".to_string(),
            enabled: true,
            reason: "ok".to_string(),
            real_drivers_flag_enabled: true,
            management_available: true,
            profile: "production".to_string(),
            real_drivers_default_off: true,
            real_drivers_wired: true,
            mode: "gateway".to_string(),
            production_ready: true,
        }),
        devices: vec![dev.clone()],
        selected_device_id: Some("win-pc-01".to_string()),
        selected_detail: Some(RemoteDeviceDetail {
            device: dev,
            consents: vec![RemoteDeviceConsent {
                capability_kind: "desktop_enumerate".to_string(),
                granted: true,
                target_scope_json: "{}".to_string(),
                consent_version: 1,
                expires_at: None,
                revoked_at: None,
                updated_at: None,
            }],
            dispatches: vec![RemoteDeviceDispatch {
                dispatch_id: "disp-01".to_string(),
                tool_intent_id: "intent-01".to_string(),
                operation: "desktop_enumerate".to_string(),
                status: "COMPLETED".to_string(),
                window_identity: None,
                window_generation: None,
                receipt_ref: None,
                expires_at: None,
                created_at: None,
                updated_at: None,
            }],
            unknown_count: 0,
        }),
        active_pairing: None,
        receipts: Default::default(),
        last_refreshed_at_ms: Some(1234),
    }
}

#[test]
fn default_ui_only_mode_never_starts_agent_or_ipc() {
    let theme_dir = temp_state_dir("ui-only");
    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());

    assert_eq!(app.device_panel.launch_mode, DesktopAgentLaunchMode::UiOnly);
    assert!(app.device_panel.is_ui_only());
    assert!(!app.device_panel.agent_enabled);
    assert!(!app.device_panel.ipc_connected);
    assert!(!app.device_panel.agent_spawn_attempted);
    assert!(!app.device_panel.ipc_connect_attempted);
    assert!(!app.device_panel.keep_in_tray_on_close);
    assert!(!app.device_panel.autostart_on_login);

    // Normal chat/Spaces rendering never spawns or connects IPC
    let (full, _tel) = run_headless_frame(&ctx, &mut app);
    full.drop_without_applying_deltas();
    assert!(!app.device_panel.agent_spawn_attempted);
    assert!(!app.device_panel.ipc_connect_attempted);

    // Attempting local IPC commands in UiOnly mode fails closed
    let err = app
        .device_panel
        .apply_local_action(DevicePanelAction::ConnectGateway)
        .expect_err("ConnectGateway must fail closed in UiOnly mode");
    assert!(err.contains("UiOnly"));
    assert!(!app.device_panel.ipc_connect_attempted);

    let _ = fs::remove_dir_all(&theme_dir);
}

#[test]
fn trusted_shell_local_stop_cannot_be_hidden_and_fails_closed_when_unreachable() {
    let theme_dir = temp_state_dir("trusted-stop");
    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());

    // 1. Customization V2 MUST reject any attempt to hide/replace Trusted Shell Local Stop
    for protected_anchor in [
        "trusted_shell.emergency_stop",
        "protected.local_stop",
        "device_stop_bar",
        "emergency_stop_button",
    ] {
        let res = app
            .platform_v2_shell
            .apply_host_mutation(DesktopHostMutation {
                extension_id: "untrusted.ext".to_string(),
                target_anchor: protected_anchor.to_string(),
                op: DesktopHostMutationOp::Hide,
                label: None,
            });
        assert!(
            res.is_err(),
            "Customization V2 must reject hiding '{protected_anchor}'"
        );
    }

    // 2. Enable Unified mode with unreachable (disconnected) IPC
    app.device_panel
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();
    assert!(!app.device_panel.ipc_connected);

    // Trigger Trusted Shell Emergency Stop while IPC is unreachable
    let outcome = app.trigger_trusted_shell_emergency_stop("user_clicked_stop");
    assert!(
        outcome.is_unreachable(),
        "Unreachable IPC must return LocalStopStatus::Unreachable, got {outcome:?}"
    );
    assert!(!outcome.is_confirmed_stopped());
    assert!(
        !app.shell_state.emergency_stop_active,
        "Must NEVER display confirmed Stopped when IPC is unreachable"
    );
    assert!(app.status_notice.contains(UNREACHABLE_STOP_WARNING_EN));
    assert!(!app.status_notice.contains("Local Device Stopped"));

    // Verify JA warning string as well
    app.device_panel.locale = UiLocale::Ja;
    let ja_banner = app
        .device_panel
        .local_stop_status
        .banner_text(UiLocale::Ja)
        .unwrap();
    assert!(ja_banner.contains(UNREACHABLE_STOP_WARNING_JA));

    // Verify Trusted Shell Bar still renders the Emergency Stop button and unreachable warning
    let (full, tel) = run_headless_frame(&ctx, &mut app);
    full.drop_without_applying_deltas();
    assert!(tel.shell.shell_events.rendered_stop_rect.is_some());
    assert!(tel.shell.local_stop_banner_rect.is_some());
    assert!(tel.shell.local_stop_unreachable_shown);

    let _ = fs::remove_dir_all(&theme_dir);
}

#[test]
fn account_and_origin_mismatch_blocks_local_device_operations() {
    let mut state = DevicePanelState::default();
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();

    // Case A: Account mismatch
    state.sync_ui_identity(
        Some("alice@example.com".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    state.account_binding.agent_registered_owner = Some("bob@example.com".to_string());
    state.account_binding.agent_registered_origin = Some("https://spaces.example.com".to_string());

    let mismatch = state
        .account_origin_mismatch()
        .expect("account mismatch must be detected");
    assert!(mismatch.account_mismatch.is_some());
    assert!(mismatch.origin_mismatch.is_none());

    for blocked_act in [
        DevicePanelAction::PauseLocal,
        DevicePanelAction::ResumeLocal,
        DevicePanelAction::ConnectGateway,
        DevicePanelAction::StartPairing {
            gateway_url: "wss://spaces.example.com/ws".to_string(),
            account_scope: "alice@example.com".to_string(),
        },
        DevicePanelAction::ConfigureLocalPolicy {
            workspaces: vec!["C:\\work".to_string()],
            desktop_apps: vec!["notepad.exe".to_string()],
            browser_origins: vec!["https://spaces.example.com".to_string()],
            allow_screen_capture_opt_in: false,
            allow_desktop_input_opt_in: false,
        },
    ] {
        let err = state
            .apply_local_action(blocked_act)
            .expect_err("local device action must be blocked on account mismatch");
        assert!(err.contains("Account mismatch"));
    }

    // Case B: Origin mismatch
    state.account_binding.agent_registered_owner = Some("alice@example.com".to_string());
    state.account_binding.agent_registered_origin = Some("https://other.example.com".to_string());
    let origin_err = state
        .apply_local_action(DevicePanelAction::PauseLocal)
        .expect_err("local device action must be blocked on origin mismatch");
    assert!(origin_err.contains("Origin mismatch"));

    // Verify mismatch banner renders in Windows local UI
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let remote = RemoteDevicesState::default();
    let mut mismatch_banner_rendered = false;
    let full = ctx.run_ui(
        RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(1200.0, 800.0),
            )),
            ..Default::default()
        },
        |ui| {
            let tel = render_device_panel_with_platform(
                ui,
                &mut state,
                &remote,
                &theme,
                &invariants,
                true,
            );
            mismatch_banner_rendered = tel.mismatch_banner_rendered;
        },
    );
    full.drop_without_applying_deltas();
    assert!(mismatch_banner_rendered);
}

#[test]
fn non_windows_desktop_exposes_only_server_mediated_remote_management() {
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let mut state = DevicePanelState::default();
    let remote = sample_remote_devices_state();

    // ViewModel projection verifies server-mediated REST-only execution path
    let vm = RemoteDevicesViewModel::from_core(&remote);
    assert!(vm.execution_path.is_server_mediated());
    assert!(!vm.execution_path.uses_local_ipc());
    assert_eq!(vm.online_count, 1);
    assert_eq!(vm.devices[0].status(), RemoteDeviceStatus::Online);
    assert_eq!(vm.selected_consents.len(), 1);
    assert_eq!(vm.selected_dispatches.len(), 1);

    // Render with local_agent_supported = false (non-Windows Linux/macOS surface)
    let mut local_rendered = true;
    let mut remote_rendered = false;
    let full = ctx.run_ui(
        RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(1200.0, 800.0),
            )),
            ..Default::default()
        },
        |ui| {
            let tel = render_device_panel_with_platform(
                ui,
                &mut state,
                &remote,
                &theme,
                &invariants,
                false,
            );
            local_rendered = tel.local_controls_rendered;
            remote_rendered = tel.remote_panel_rendered;
        },
    );
    full.drop_without_applying_deltas();
    assert!(
        !local_rendered,
        "Non-Windows desktop must render ZERO local IPC/Agent controls"
    );
    assert!(
        remote_rendered,
        "Non-Windows desktop must render server-mediated Remote Windows PC management"
    );
}

#[test]
fn full_18_legacy_control_parity_and_non_blocking_event_queue_coalescing() {
    // 1. Verify all 18 legacy UI controls (ui_01..ui_18) are explicitly mapped
    assert_eq!(LEGACY_CONTROL_PARITY_TABLE.len(), 18);
    for idx in 1..=18 {
        let expected_id = format!("ui_{idx:02}");
        assert!(
            LEGACY_CONTROL_PARITY_TABLE
                .iter()
                .any(|e| e.legacy_id == expected_id),
            "Missing legacy control parity entry {expected_id}"
        );
    }
    let retired_count = LEGACY_CONTROL_PARITY_TABLE
        .iter()
        .filter(|e| e.retired_mock)
        .count();
    assert_eq!(retired_count, 1, "Only ui_05 (button#perform) is retired");

    // 2. Verify WSS endpoint & ca_pin_sha256 validation (never guesses wss:// from https://)
    let bad_https = LocalConnectionDraft {
        server_wss_endpoint: "https://spaces.example.com".to_string(),
        ca_pin_sha256: String::new(),
        auto_reconnect: true,
        validation_error: None,
    };
    assert!(bad_https.validate().is_err());

    let bad_pin = LocalConnectionDraft {
        server_wss_endpoint: "wss://spaces.example.com/v1/device-gateway/ws".to_string(),
        ca_pin_sha256: "not-64-hex".to_string(),
        auto_reconnect: true,
        validation_error: None,
    };
    assert!(bad_pin.validate().is_err());

    let valid_pin = "a".repeat(64);
    let good_conn = LocalConnectionDraft {
        server_wss_endpoint: "wss://spaces.example.com/v1/device-gateway/ws".to_string(),
        ca_pin_sha256: valid_pin.clone(),
        auto_reconnect: true,
        validation_error: None,
    };
    let (ep, pin) = good_conn.validate().unwrap();
    assert_eq!(ep, "wss://spaces.example.com/v1/device-gateway/ws");
    assert_eq!(pin, Some(valid_pin));

    // 3. Exercise full local DevicePanelState action parity + UNKNOWN reconciliation
    let mut state = DevicePanelState::default();
    state.sync_ui_identity(
        Some("user@example.com".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: true,
            autostart_on_login: false,
        })
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::OpenSession)
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::RefreshSnapshot)
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::ConfigureConnection {
            server_wss_endpoint: ep,
            ca_pin_sha256: pin,
            auto_reconnect: true,
        })
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::StartPairing {
            gateway_url: "wss://spaces.example.com/v1/device-gateway/ws".to_string(),
            account_scope: "user@example.com".to_string(),
        })
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::CompletePairing {
            pairing_id: "pair-1".to_string(),
            confirmation_code: "123456".to_string(),
        })
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::ConnectGateway)
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::ConfigureLocalPolicy {
            workspaces: vec!["C:\\Users\\dev\\repo".to_string()],
            desktop_apps: vec!["code.exe".to_string()],
            browser_origins: vec!["https://spaces.example.com".to_string()],
            allow_screen_capture_opt_in: false,
            allow_desktop_input_opt_in: false,
        })
        .unwrap();
    state
        .apply_local_action(DevicePanelAction::ConfigureNativeExec {
            enabled: true,
            workspace_root: "C:\\Users\\dev\\repo".to_string(),
            cache_enabled: true,
            cache_max_entries: 2048,
            cache_max_bytes_mb: 64,
            watch_filesystem: true,
        })
        .unwrap();
    // Non-optimistic invariant: PauseLocal queues pending action without flipping local_status
    // until IPC snapshot confirmation arrives.
    state
        .apply_local_action(DevicePanelAction::PauseLocal)
        .unwrap();
    assert_eq!(state.pending_local_action.as_deref(), Some("PauseLocal"));
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Offline);

    // Push rapid snapshot updates + UNKNOWN operation through non-blocking queue
    let ctx = egui::Context::default();
    // Stop any background Windows IPC worker spawned by the preceding apply_local_action()
    // calls and drain all already-queued events so asynchronous worker IPC error events
    // cannot race with the deterministic 3-event coalescing/drain assertion on Windows CI.
    state.shutdown_on_exit();
    while state.drain_ui_events(&ctx, 64) > 0 {}
    for seq in 1..=5u64 {
        state.push_ui_event(DeviceUiEvent::SnapshotUpdated(DeviceUiSnapshotEvent {
            status: LocalDeviceStatusBadge::Paused,
            device_id: Some("win-local-01".to_string()),
            owner_account: Some("user@example.com".to_string()),
            registered_origin: Some("https://spaces.example.com".to_string()),
            advertised_capabilities: vec!["desktop_enumerate".to_string()],
            control_persisted: true,
            updated_at_ms: seq * 100,
            ..Default::default()
        }));
    }
    assert_eq!(state.event_queue.coalesced_snapshots(), 4);
    state.push_ui_event(DeviceUiEvent::OperationUpdated(InFlightOperationView {
        op_id: "op-unknown-1".to_string(),
        operation: "desktop_save".to_string(),
        target: "notes.txt".to_string(),
        started_at_ms: 500,
        state: OperationExecutionState::Unknown,
    }));
    state.push_ui_event(DeviceUiEvent::AuditLogAppended(AuditLogEntryView {
        entry_id: "aud-1".to_string(),
        timestamp_epoch_ms: 501,
        operation: "desktop_save".to_string(),
        actor: "gateway".to_string(),
        outcome: "UNKNOWN".to_string(),
        detail: "disconnect during write".to_string(),
    }));
    let drained = state.drain_ui_events(&ctx, 16);
    assert_eq!(drained, 3);
    assert_eq!(state.unresolved_unknown_count(), 1);

    // Resume MUST be blocked while UNKNOWN op exists
    let resume_err = state
        .apply_local_action(DevicePanelAction::ResumeLocal)
        .expect_err("Resume must be blocked while UNKNOWN operation is unresolved");
    assert!(resume_err.contains("UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION"));

    // Reconcile UNKNOWN op -> must NOT optimistically clear UNKNOWN before IPC confirmation (R11-06)
    state
        .apply_local_action(DevicePanelAction::ReconcileUnknown {
            op_id: "op-unknown-1".to_string(),
            confirmed_applied: false,
        })
        .unwrap();
    assert_eq!(state.unresolved_unknown_count(), 1);
    assert_eq!(
        state.pending_local_action.as_deref(),
        Some("ReconcileUnknown")
    );
    // Once IPC confirms resolution, UNKNOWN count drops to 0 and Resume succeeds
    state.shutdown_on_exit();
    while state.drain_ui_events(&ctx, 64) > 0 {}
    state.push_ui_event(DeviceUiEvent::OperationUpdated(InFlightOperationView {
        op_id: "op-unknown-1".to_string(),
        operation: "reconciled".to_string(),
        target: "notes.txt".to_string(),
        started_at_ms: 500,
        state: OperationExecutionState::Failed,
    }));
    assert!(state.drain_ui_events(&ctx, 8) >= 1);
    assert_eq!(state.unresolved_unknown_count(), 0);
    // ResumeLocal queues pending action; status remains Paused until IPC SnapshotUpdated confirms Online
    state
        .apply_local_action(DevicePanelAction::ResumeLocal)
        .unwrap();
    assert_eq!(state.pending_local_action.as_deref(), Some("ResumeLocal"));
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Paused);

    state.shutdown_on_exit();
    while state.drain_ui_events(&ctx, 64) > 0 {}
    state.push_ui_event(DeviceUiEvent::SnapshotUpdated(DeviceUiSnapshotEvent {
        status: LocalDeviceStatusBadge::Online,
        device_id: Some("win-local-01".to_string()),
        owner_account: Some("user@example.com".to_string()),
        registered_origin: Some("https://spaces.example.com".to_string()),
        advertised_capabilities: vec!["desktop_enumerate".to_string()],
        control_persisted: true,
        updated_at_ms: 600,
        ..Default::default()
    }));
    assert!(state.drain_ui_events(&ctx, 8) >= 1);
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Online);
    assert!(state.pending_local_action.is_none());

    state
        .apply_local_action(DevicePanelAction::DisconnectGateway)
        .unwrap();
    assert_eq!(
        state.pending_local_action.as_deref(),
        Some("DisconnectGateway")
    );
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Online);

    state
        .apply_local_action(DevicePanelAction::UnpairDevice)
        .unwrap();
    assert_eq!(state.pending_local_action.as_deref(), Some("UnpairDevice"));
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Online);

    state
        .apply_local_action(DevicePanelAction::RevokeDevice {
            reason: "test_revoke".to_string(),
        })
        .unwrap();
    assert_eq!(state.pending_local_action.as_deref(), Some("RevokeDevice"));
    assert_eq!(state.local_status, LocalDeviceStatusBadge::Online);

    state
        .apply_local_action(DevicePanelAction::SwitchAccountScope {
            account_scope: "user@example.com".to_string(),
        })
        .unwrap();
    assert_eq!(
        state.pending_local_action.as_deref(),
        Some("SwitchAccountScope")
    );
    state.shutdown_on_exit();
}

#[test]
fn egui_headless_frame_render_smoke_test_center_view_device_ja_and_en() {
    let theme_dir = temp_state_dir("device-smoke");
    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());
    app.center_view = CenterView::Device;
    app.core.remote_devices = sample_remote_devices_state();

    // Render CenterView::Device in EN and JA
    for locale in [UiLocale::En, UiLocale::Ja] {
        app.device_panel.locale = locale;
        let (full, tel) = run_headless_frame(&ctx, &mut app);
        full.drop_without_applying_deltas();
        assert!(tel.shell.experimental_badge_rect.is_some());
        assert!(tel.shell.shell_events.rendered_stop_rect.is_some());
    }

    // Also smoke-render all 6 Windows local sub-tabs in both EN and JA
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let remote = sample_remote_devices_state();
    let mut dev_state = DevicePanelState::default();
    dev_state.in_flight_ops.push(InFlightOperationView {
        op_id: "op-unk-smoke".to_string(),
        operation: "desktop_enumerate".to_string(),
        target: "explorer".to_string(),
        started_at_ms: 100,
        state: OperationExecutionState::Unknown,
    });
    for locale in [UiLocale::En, UiLocale::Ja] {
        dev_state.locale = locale;
        for tab in [
            DeviceSubTab::Status,
            DeviceSubTab::Permissions,
            DeviceSubTab::NativeExec,
            DeviceSubTab::Journal,
            DeviceSubTab::Lifecycle,
            DeviceSubTab::RemotePcs,
        ] {
            dev_state.active_tab = tab;
            let full = ctx.run_ui(
                RawInput {
                    screen_rect: Some(egui::Rect::from_min_size(
                        egui::Pos2::ZERO,
                        egui::vec2(1280.0, 820.0),
                    )),
                    ..Default::default()
                },
                |ui| {
                    let tel = render_device_panel_with_platform(
                        ui,
                        &mut dev_state,
                        &remote,
                        &theme,
                        &invariants,
                        true,
                    );
                    assert!(tel.local_controls_rendered);
                },
            );
            full.drop_without_applying_deltas();
        }
    }

    let _ = fs::remove_dir_all(&theme_dir);
}

#[test]
fn lifecycle_draft_persists_across_frames_and_transitions_out_of_ui_only() {
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let remote = RemoteDevicesState::default();
    let mut state = DevicePanelState::default();
    state
        .apply_local_action(DevicePanelAction::SelectSubTab(DeviceSubTab::Lifecycle))
        .unwrap();

    assert_eq!(state.launch_mode, DesktopAgentLaunchMode::UiOnly);
    assert_eq!(state.lifecycle_draft, LifecycleDraft::default());

    // Edit draft values (simulating user toggling radio + checkboxes in egui)
    state.lifecycle_draft.mode = DesktopAgentLaunchMode::Unified;
    state.lifecycle_draft.keep_in_tray_on_close = true;
    state.lifecycle_draft.autostart_on_login = true;

    // Render multiple frames — draft MUST persist across frames without resetting to launch_mode
    for _ in 0..3 {
        let full = ctx.run_ui(
            RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(1200.0, 800.0),
                )),
                ..Default::default()
            },
            |ui| {
                let _ = render_device_panel_with_platform(
                    ui,
                    &mut state,
                    &remote,
                    &theme,
                    &invariants,
                    true,
                );
            },
        );
        full.drop_without_applying_deltas();
        assert_eq!(state.lifecycle_draft.mode, DesktopAgentLaunchMode::Unified);
        assert!(state.lifecycle_draft.keep_in_tray_on_close);
        assert!(state.lifecycle_draft.autostart_on_login);
        assert_eq!(state.launch_mode, DesktopAgentLaunchMode::UiOnly);
    }

    // Submitting ConfigureLifecycle from lifecycle_draft transitions out of UiOnly
    let draft = state.lifecycle_draft;
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: draft.mode,
            keep_in_tray_on_close: draft.keep_in_tray_on_close,
            autostart_on_login: draft.autostart_on_login,
        })
        .unwrap();
    assert_eq!(state.launch_mode, DesktopAgentLaunchMode::Unified);
    assert!(state.agent_enabled);
    assert!(state.keep_in_tray_on_close);
    assert!(state.autostart_on_login);
}

#[test]
fn start_pairing_rejects_non_wss_endpoint_and_resume_blocked_when_stopped_or_revoked() {
    let mut state = DevicePanelState::default();
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();

    // StartPairing with https:// or empty URL must fail closed
    for bad_url in [
        "",
        "https://spaces.example.com/ws",
        "ws://localhost:8080/ws",
        "wss://",
    ] {
        let err = state
            .apply_local_action(DevicePanelAction::StartPairing {
                gateway_url: bad_url.to_string(),
                account_scope: "user@example.com".to_string(),
            })
            .expect_err("StartPairing must reject invalid/non-wss URLs");
        assert!(err.contains("wss://"));
        assert!(state.connection_draft.validation_error.is_some());
    }

    // Resume must be blocked when Stopped or Revoked
    for terminal_status in [
        LocalDeviceStatusBadge::Stopped,
        LocalDeviceStatusBadge::Revoked,
    ] {
        state.local_status = terminal_status;
        let err = state
            .apply_local_action(DevicePanelAction::ResumeLocal)
            .expect_err("Resume must be rejected when Stopped or Revoked");
        assert!(err.contains("LOCAL_STOP_OR_REVOKED"));
    }
}

#[test]
fn remote_pc_revoke_confirmation_and_auth_failure_purge() {
    let mut state = DevicePanelState::default();
    state.sync_ui_identity(
        Some("alice@example.com".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    state.pairing_draft.confirmation_code = "999888".to_string();
    state.pairing_draft.active_challenge_code = Some("CHALLENGE-1".to_string());
    state.remote_drafts.approve_verification_code = "VERIFY-99".to_string();
    state.pending_remote_revoke_device_id = Some("win-pc-01".to_string());
    state.pending_local_action = Some("PauseLocal".to_string());

    // Render Remote PCs tab with pending_remote_revoke_device_id set (inline Confirm Revoke + Cancel)
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let remote = sample_remote_devices_state();
    let full = ctx.run_ui(
        RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(1200.0, 800.0),
            )),
            ..Default::default()
        },
        |ui| {
            let tel = render_device_panel_with_platform(
                ui,
                &mut state,
                &remote,
                &theme,
                &invariants,
                false,
            );
            assert!(tel.remote_panel_rendered);
            assert!(tel.actions.is_empty());
        },
    );
    full.drop_without_applying_deltas();

    // purge_on_logout clears identity, secrets, pending confirmations, and pending_local_action
    state.purge_on_logout();
    assert!(state.account_binding.ui_account_id.is_none());
    assert!(state.account_binding.ui_server_origin.is_none());
    assert!(state.pairing_draft.confirmation_code.is_empty());
    assert!(state.pairing_draft.active_challenge_code.is_none());
    assert!(state.remote_drafts.approve_verification_code.is_empty());
    assert!(state.pending_remote_revoke_device_id.is_none());
    assert!(state.pending_local_action.is_none());
}

#[test]
fn r11_verified_origin_matching_handles_https_wss_and_rejects_downgrades() {
    use client_app_desktop::origins_match_server_and_gateway;

    // Matching https <-> wss (default 443 and explicit ports)
    assert!(origins_match_server_and_gateway(
        "https://spaces.example.com",
        "wss://spaces.example.com/v1/device-gateway/ws"
    ));
    assert!(origins_match_server_and_gateway(
        "https://spaces.example.com:443",
        "wss://SPACES.EXAMPLE.COM/ws"
    ));
    assert!(origins_match_server_and_gateway(
        "https://spaces.example.com:8443",
        "wss://spaces.example.com:8443/v1/ws"
    ));
    assert!(origins_match_server_and_gateway(
        "https://spaces.example.com",
        "https://spaces.example.com"
    ));

    // Loopback http <-> ws allowed ONLY on loopback hosts
    assert!(origins_match_server_and_gateway(
        "http://127.0.0.1:8080",
        "ws://127.0.0.1:8080/v1/ws"
    ));
    assert!(origins_match_server_and_gateway(
        "http://localhost:3000",
        "ws://localhost:3000/ws"
    ));

    // Reject scheme downgrades, non-loopback http/ws, host/port/userinfo mismatches, invalid URLs
    assert!(!origins_match_server_and_gateway(
        "https://spaces.example.com",
        "ws://spaces.example.com/ws"
    ));
    assert!(!origins_match_server_and_gateway(
        "http://127.0.0.1:8080",
        "wss://127.0.0.1:8080/ws"
    ));
    assert!(!origins_match_server_and_gateway(
        "http://spaces.example.com",
        "ws://spaces.example.com/ws"
    ));
    assert!(!origins_match_server_and_gateway(
        "https://spaces.example.com:8443",
        "wss://spaces.example.com:9443/ws"
    ));
    assert!(!origins_match_server_and_gateway(
        "https://user@spaces.example.com",
        "wss://spaces.example.com/ws"
    ));
    assert!(!origins_match_server_and_gateway(
        "not-a-url",
        "wss://spaces.example.com/ws"
    ));
}

#[test]
fn r11_unauthenticated_ui_fails_closed_when_agent_has_registered_identity() {
    let mut state = DevicePanelState::default();
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();

    // Agent reports a registered owner + wss gateway origin while UI is signed out (None)
    state.account_binding.agent_registered_owner = Some("user-123".to_string());
    state.account_binding.agent_registered_origin =
        Some("wss://spaces.example.com/v1/device-gateway/ws".to_string());
    state.account_binding.ui_account_id = None;
    state.account_binding.ui_server_origin = None;

    let mismatch = state
        .account_origin_mismatch()
        .expect("unauthenticated UI must fail closed when agent has identity");
    assert!(mismatch.unauthenticated_ui);
    assert!(
        state
            .apply_local_action(DevicePanelAction::PauseLocal)
            .is_err()
    );

    // Passing display auth_label instead of authoritative user_id mismatches
    state.sync_ui_identity(
        Some("user-123 (bearer)".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    let label_mismatch = state
        .account_origin_mismatch()
        .expect("auth_label must not match authoritative user_id");
    assert!(label_mismatch.account_mismatch.is_some());

    // Passing authoritative user_id + matching https origin clears mismatch against wss gateway
    state.sync_ui_identity(
        Some("user-123".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    state.account_binding.agent_registered_owner = Some("user-123".to_string());
    state.account_binding.agent_registered_origin =
        Some("wss://spaces.example.com/v1/device-gateway/ws".to_string());
    assert!(
        state.account_origin_mismatch().is_none(),
        "matching user_id and https<->wss origin must pass"
    );
}

#[test]
fn r11_purge_on_logout_and_account_switch_clear_cached_agent_state() {
    let mut state = DevicePanelState::default();
    let ctx = egui::Context::default();
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();
    state.sync_ui_identity(
        Some("user-alice".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    state.push_ui_event(DeviceUiEvent::SnapshotUpdated(DeviceUiSnapshotEvent {
        status: LocalDeviceStatusBadge::Online,
        runtime_lifecycle_state: DesktopRuntimeLifecycleState::Unified,
        device_id: Some("dev-alice-1".to_string()),
        owner_account: Some("user-alice".to_string()),
        registered_origin: Some("wss://spaces.example.com/v1/device-gateway/ws".to_string()),
        advertised_capabilities: vec!["native_exec".to_string()],
        control_persisted: true,
        cloud_authorized: true,
        target_windows: vec!["Code.exe".to_string()],
        ..Default::default()
    }));
    state.push_ui_event(DeviceUiEvent::AuditLogAppended(AuditLogEntryView {
        entry_id: "a1".to_string(),
        timestamp_epoch_ms: 1000,
        operation: "pause".to_string(),
        actor: "ui".to_string(),
        outcome: "ok".to_string(),
        detail: String::new(),
    }));
    let _ = state.drain_ui_events(&ctx, 16);
    assert_eq!(state.local_device_id.as_deref(), Some("dev-alice-1"));
    assert_eq!(state.audit_log.len(), 1);

    // Account switch clears cached projection and dispatches SwitchAccountScope
    state.sync_ui_identity(
        Some("user-bob".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    assert!(state.local_device_id.is_none());
    assert!(state.audit_log.is_empty());
    assert!(state.account_binding.agent_registered_owner.is_none());
    assert!(state.dispatched_local_actions.iter().any(|a| matches!(
        a,
        DevicePanelAction::SwitchAccountScope { account_scope } if account_scope == "user-bob"
    )));

    // Repopulate and verify purge_on_logout clears everything
    state.local_device_id = Some("dev-bob-1".to_string());
    state.account_binding.agent_registered_owner = Some("user-bob".to_string());
    state.pairing_draft.active_challenge_code = Some("123-456".to_string());
    state.purge_on_logout();
    assert!(state.account_binding.ui_account_id.is_none());
    assert!(state.account_binding.ui_server_origin.is_none());
    assert!(state.account_binding.agent_registered_owner.is_none());
    assert!(state.account_binding.agent_registered_origin.is_none());
    assert!(state.local_device_id.is_none());
    assert!(state.advertised_capabilities.is_empty());
    assert!(state.audit_log.is_empty());
    assert!(state.in_flight_ops.is_empty());
    assert!(state.pairing_draft.active_challenge_code.is_none());
}

#[test]
fn r11_ui_only_disallows_autostart_and_tracks_disable_requested_when_connected() {
    let mut state = DevicePanelState::default();
    let err = state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::UiOnly,
            keep_in_tray_on_close: false,
            autostart_on_login: true,
        })
        .expect_err("autostart must be rejected in UiOnly");
    assert!(err.contains("AUTOSTART_DISALLOWED_IN_UI_ONLY"));

    // Transition to Unified and simulate connected IPC
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: true,
            autostart_on_login: false,
        })
        .unwrap();
    state.ipc_connected = true;

    // Switching back to UiOnly while connected transitions to DisableRequested, NOT UiOnlyConfirmed
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::UiOnly,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();
    assert_eq!(
        state.runtime_lifecycle_state,
        DesktopRuntimeLifecycleState::DisableRequested
    );
    // P3-1 Rev-B: DisableRequested must display pending status, never premature "Lifecycle updated".
    let notice = state.inline_status_message.as_deref().unwrap_or("");
    assert!(
        !notice.contains("Lifecycle updated"),
        "DisableRequested must not prematurely display Lifecycle updated: {notice}"
    );
    assert!(
        notice.to_ascii_lowercase().contains("disable requested")
            || notice.to_ascii_lowercase().contains("awaiting"),
        "expected pending status message, got: {notice}"
    );
}

#[test]
fn r11_pairing_started_verification_code_and_snapshot_hydration_round_trip() {
    let mut state = DevicePanelState::default();
    let ctx = egui::Context::default();

    // PairingStarted populates verification_code into pairing_draft.active_challenge_code
    state.push_ui_event(DeviceUiEvent::PairingStarted {
        pairing_id: "pair-99".to_string(),
        expires_at_epoch_ms: 999_000,
        verification_code: Some("482-719".to_string()),
    });
    assert_eq!(state.drain_ui_events(&ctx, 8), 1);
    assert_eq!(state.pairing_draft.pairing_id, "pair-99");
    assert_eq!(
        state.pairing_draft.active_challenge_code.as_deref(),
        Some("482-719")
    );

    // Full LocalPolicy + NativeExec + legacy telemetry hydration
    state.push_ui_event(DeviceUiEvent::SnapshotUpdated(DeviceUiSnapshotEvent {
        status: LocalDeviceStatusBadge::Paused,
        runtime_lifecycle_state: DesktopRuntimeLifecycleState::Unified,
        device_id: Some("dev-win-99".to_string()),
        owner_account: Some("alice".to_string()),
        registered_origin: Some("wss://spaces.example.com/ws".to_string()),
        control_persisted: false,
        cloud_authorized: true,
        real_device_io_enabled: true,
        capability_revision: 7,
        grant_expires_at_ms: Some("1800000000000".to_string()),
        target_windows: vec!["Notepad.exe".to_string()],
        ca_pin_sha256: Some("a".repeat(64)),
        auto_reconnect: true,
        keep_in_tray_on_close: true,
        autostart_on_login: false,
        tray_enabled: true,
        local_policy: Some(LocalPolicySnapshotView {
            allow_file_read: true,
            allow_file_write: false,
            allow_browser_relay: true,
            require_confirmation_for_destructive: true,
            allowed_workspace_roots: vec!["D:\repo".to_string()],
            allowed_desktop_apps: vec!["code.exe".to_string()],
            allowed_browser_origins: vec!["https://spaces.example.com".to_string()],
            allow_screen_capture_opt_in: true,
            allow_desktop_input_opt_in: true,
        }),
        native_exec: Some(NativeExecSnapshotView {
            enabled: true,
            workspace_id: Some("ws-prod".to_string()),
            workspace_root: Some("D:\repo".to_string()),
            allowed_operations: vec!["read_file".to_string(), "search".to_string()],
            allowlisted_profiles: vec!["safe".to_string()],
            cache_enabled: false,
            cache_max_entries: 512,
            cache_max_bytes: 32 * 1024 * 1024,
            watch_filesystem: false,
            max_concurrent_jobs: 2,
            timeout_secs: 45,
            max_output_bytes: 131_072,
            encoding_mode: "utf8".to_string(),
        }),
        ..Default::default()
    }));
    assert_eq!(state.drain_ui_events(&ctx, 8), 1);

    assert!(!state.control_persisted);
    assert!(state.cloud_authorized);
    assert!(state.real_device_io_enabled);
    assert_eq!(state.capability_revision, 7);
    assert_eq!(state.target_windows, vec!["Notepad.exe".to_string()]);
    assert!(state.policy_draft.allow_screen_capture_opt_in);
    assert!(state.policy_draft.allow_desktop_input_opt_in);
    assert!(state.policy_draft.allow_browser_relay);
    assert!(!state.policy_draft.allow_file_write);
    assert_eq!(state.native_exec_draft.allowlisted_profiles_csv, "safe");
    assert_eq!(state.native_exec_draft.workspace_id, "ws-prod");
    assert_eq!(state.native_exec_draft.workspace_root, "D:\repo");
    assert!(!state.native_exec_draft.cache_enabled);
    assert_eq!(state.native_exec_draft.cache_max_entries, 512);
    assert_eq!(state.native_exec_draft.cache_max_bytes_mb, 32);
    assert!(!state.native_exec_draft.watch_filesystem);
    assert_eq!(state.native_exec_draft.max_concurrent_jobs, 2);
    assert_eq!(state.native_exec_draft.timeout_secs, 45);
    assert_eq!(state.native_exec_draft.max_output_bytes, 131_072);
    assert_eq!(state.native_exec_draft.encoding_mode, "utf8");
}

#[test]
fn r11_legacy_button_enablement_guards() {
    let mut state = DevicePanelState::default();
    state
        .apply_local_action(DevicePanelAction::ConfigureLifecycle {
            mode: DesktopAgentLaunchMode::Unified,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
        })
        .unwrap();

    // Online: Pause enabled, Resume disabled, Save Policy enabled
    state.local_status = LocalDeviceStatusBadge::Online;
    state.control_persisted = true;
    assert!(state.is_pause_button_enabled());
    assert!(!state.is_resume_button_enabled());
    assert!(state.is_save_policy_button_enabled());

    // Paused with control_persisted=false: Pause disabled, Resume disabled
    state.local_status = LocalDeviceStatusBadge::Paused;
    state.control_persisted = false;
    assert!(!state.is_pause_button_enabled());
    assert!(!state.is_resume_button_enabled());

    // Paused with control_persisted=true and 0 UNKNOWN: Resume enabled
    state.control_persisted = true;
    assert!(state.is_resume_button_enabled());

    // Stopped / Revoked: Pause, Resume, Save Policy all disabled
    for terminal in [
        LocalDeviceStatusBadge::Stopped,
        LocalDeviceStatusBadge::Revoked,
    ] {
        state.local_status = terminal;
        assert!(!state.is_pause_button_enabled());
        assert!(!state.is_resume_button_enabled());
        assert!(!state.is_save_policy_button_enabled());
    }
}

#[test]
fn r11_resolved_ipc_account_scope_never_falls_back_to_default_sentinel() {
    let mut state = DevicePanelState::default();
    assert_eq!(state.resolved_ipc_account_scope(), "");

    state.sync_ui_identity(
        Some("default".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    assert_eq!(
        state.resolved_ipc_account_scope(),
        "",
        "forbidden 'default' sentinel must never be emitted for IPC account_scope"
    );

    state.sync_ui_identity(
        Some("usr_real_42".to_string()),
        Some("https://spaces.example.com".to_string()),
    );
    assert_eq!(state.resolved_ipc_account_scope(), "usr_real_42");
}
