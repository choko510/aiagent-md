use client_core::{
    Action, AppState, AuthMode, Capabilities, Effect, RemoteDeviceActionRequest,
    RemoteDeviceCapabilities, RemoteDeviceConsent, RemoteDeviceControlAction, RemoteDeviceDetail,
    RemoteDeviceDispatch, RemoteDeviceExecutionPath, RemoteDevicePairingSession,
    RemoteDeviceReceiptStatus, RemoteDeviceStatus, RemoteDeviceSummary, logout_and_purge, reduce,
    switch_account_or_workspace,
};

fn authenticated_state() -> AppState {
    let mut state = AppState::default();
    let _ = reduce(
        &mut state,
        Action::LoginSucceeded {
            auth_mode: AuthMode::BearerToken,
            principal_label: Some("alice".to_owned()),
            account_id: "acct-1".to_owned(),
            tenant_id: Some("tenant-1".to_owned()),
            workspace_id: "ws-1".to_owned(),
            revocation_epoch: 1,
            capabilities: Capabilities::default(),
            csrf_token: None,
            expires_at_ms: None,
        },
    );
    state
}

fn sample_device(
    device_id: &str,
    online: bool,
    paused: bool,
    emergency_stopped: bool,
    revoked: bool,
) -> RemoteDeviceSummary {
    RemoteDeviceSummary {
        device_id: device_id.to_owned(),
        identity_id: "01950000-0000-7000-8000-000000000001".to_owned(),
        display_name: "Office Windows PC".to_owned(),
        origin: "https://pc.internal.example".to_owned(),
        device_claim_epoch: 3,
        connection_generation: 2,
        revocation_generation: 0,
        online,
        paused,
        emergency_stopped,
        revoked,
        last_seen_at: Some("2026-12-10T09:00:00+00:00".to_owned()),
        updated_at: Some("2026-12-10T09:01:00+00:00".to_owned()),
    }
}

fn sample_caps(management_available: bool, enabled: bool) -> RemoteDeviceCapabilities {
    RemoteDeviceCapabilities {
        state: if enabled { "READY_DEV" } else { "DISABLED" }.to_owned(),
        enabled,
        reason: if enabled { "ok" } else { "FLAG_OFF" }.to_owned(),
        real_drivers_flag_enabled: enabled,
        management_available,
        profile: "development".to_owned(),
        real_drivers_default_off: true,
        real_drivers_wired: enabled,
        mode: if enabled {
            "live_relay"
        } else {
            "foundation_disabled"
        }
        .to_owned(),
        production_ready: false,
    }
}

#[test]
fn execution_path_is_strictly_server_mediated_with_zero_local_ipc() {
    let state = AppState::default();
    assert_eq!(
        state.remote_devices.execution_path,
        RemoteDeviceExecutionPath::ServerMediatedRestOnly
    );
    assert!(state.remote_devices.execution_path.is_server_mediated());
    assert!(!state.remote_devices.execution_path.uses_local_ipc());
}

#[test]
fn device_status_precedence_is_fail_closed() {
    assert_eq!(
        sample_device("d1", true, false, false, false).status(),
        RemoteDeviceStatus::Online
    );
    assert_eq!(
        sample_device("d1", false, false, false, false).status(),
        RemoteDeviceStatus::Offline
    );
    assert_eq!(
        sample_device("d1", true, true, false, false).status(),
        RemoteDeviceStatus::Paused
    );
    assert_eq!(
        sample_device("d1", true, true, true, false).status(),
        RemoteDeviceStatus::EmergencyStopped
    );
    assert_eq!(
        sample_device("d1", true, true, true, true).status(),
        RemoteDeviceStatus::Revoked
    );

    assert!(sample_device("d1", true, false, false, false).can_accept_remote_task());
    assert!(!sample_device("d1", false, false, false, false).can_accept_remote_task());
    assert!(!sample_device("d1", true, true, false, false).can_accept_remote_task());
    assert!(!sample_device("d1", true, false, true, false).can_accept_remote_task());
    assert!(!sample_device("d1", true, false, false, true).can_accept_remote_task());
}

#[test]
fn refresh_and_load_remote_devices_enforces_auth_and_session_epoch_fence() {
    let mut unauth = AppState::default();
    let effects = reduce(&mut unauth, Action::RemoteDevicesRefreshRequested);
    assert!(matches!(effects.as_slice(), [Effect::EmitNotice { .. }]));
    assert!(unauth.remote_devices.error.is_some());
    assert!(!unauth.remote_devices.loading);

    let mut state = authenticated_state();
    let epoch = state.session.scope.session_epoch;
    let effects = reduce(&mut state, Action::RemoteDevicesRefreshRequested);
    assert_eq!(
        effects,
        vec![Effect::FetchRemoteDevices {
            session_epoch: epoch
        }]
    );
    assert!(state.remote_devices.loading);

    // Stale epoch response must be discarded.
    let _ = reduce(
        &mut state,
        Action::RemoteDevicesLoaded {
            session_epoch: epoch + 99,
            capabilities: Some(sample_caps(true, true)),
            devices: vec![sample_device("dev-stale", true, false, false, false)],
            now_ms: 1000,
        },
    );
    assert!(state.remote_devices.devices.is_empty());

    // Current epoch response updates devices and capabilities.
    let _ = reduce(
        &mut state,
        Action::RemoteDevicesLoaded {
            session_epoch: epoch,
            capabilities: Some(sample_caps(true, true)),
            devices: vec![sample_device("dev-1", true, false, false, false)],
            now_ms: 2000,
        },
    );
    assert!(!state.remote_devices.loading);
    assert_eq!(state.remote_devices.devices.len(), 1);
    assert_eq!(state.remote_devices.last_refreshed_at_ms, Some(2000));
}

#[test]
fn pairing_start_and_approve_redacts_token_and_tracks_receipts() {
    let mut state = authenticated_state();
    let epoch = state.session.scope.session_epoch;

    let effects = reduce(
        &mut state,
        Action::RemoteDeviceStartPairingRequested {
            display_name: "Lab Windows Workstation".to_owned(),
            origin: "https://lab.example".to_owned(),
            device_id: None,
            logical_op_id: "op-pair-start-1".to_owned(),
            now_ms: 100,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::StartRemoteDevicePairing { .. }]
    ));

    let secret_token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2";
    let pairing = RemoteDevicePairingSession {
        pairing_id: "pair-1".to_owned(),
        identity_id: "id-1".to_owned(),
        device_id: "dev-new".to_owned(),
        display_name: "Lab Windows Workstation".to_owned(),
        origin: "https://lab.example".to_owned(),
        pairing_token_hex: secret_token.to_owned(),
        expires_at: "2026-12-10T09:10:00+00:00".to_owned(),
        state: "WAITING_DEVICE".to_owned(),
    };
    let dbg = format!("{pairing:?}");
    assert!(!dbg.contains(secret_token));
    assert!(dbg.contains("<REDACTED>"));

    let _ = reduce(
        &mut state,
        Action::RemoteDevicePairingStarted {
            session_epoch: epoch,
            logical_op_id: "op-pair-start-1".to_owned(),
            pairing,
            now_ms: 200,
        },
    );
    assert!(state.remote_devices.active_pairing.is_some());
    assert!(matches!(
        state
            .remote_devices
            .receipts
            .get("op-pair-start-1")
            .map(|r| &r.status),
        Some(RemoteDeviceReceiptStatus::Confirmed { .. })
    ));

    // Approve pairing with 6-digit verification code.
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceApprovePairingRequested {
            pairing_id: "pair-1".to_owned(),
            verification_code: "654321".to_owned(),
            logical_op_id: "op-pair-approve-1".to_owned(),
            now_ms: 300,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::ApproveRemoteDevicePairing { .. }]
    ));

    let _ = reduce(
        &mut state,
        Action::RemoteDevicePairingApproved {
            session_epoch: epoch,
            logical_op_id: "op-pair-approve-1".to_owned(),
            pairing_id: "pair-1".to_owned(),
            device: sample_device("dev-new", false, false, false, false),
            now_ms: 400,
        },
    );
    assert!(state.remote_devices.active_pairing.is_none());
    assert!(state.remote_devices.find_device("dev-new").is_some());
}

#[test]
fn pause_resume_stop_revoke_and_fail_closed_resume_after_stop() {
    let mut state = authenticated_state();
    let epoch = state.session.scope.session_epoch;
    let _ = reduce(
        &mut state,
        Action::RemoteDevicesLoaded {
            session_epoch: epoch,
            capabilities: Some(sample_caps(true, true)),
            devices: vec![sample_device("dev-1", true, false, false, false)],
            now_ms: 100,
        },
    );

    // Pause -> settles paused
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceControlRequested {
            device_id: "dev-1".to_owned(),
            control: RemoteDeviceControlAction::Pause,
            logical_op_id: "op-pause-1".to_owned(),
            now_ms: 110,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::ControlRemoteDevice {
            control: RemoteDeviceControlAction::Pause,
            ..
        }]
    ));
    let _ = reduce(
        &mut state,
        Action::RemoteDeviceControlSettled {
            session_epoch: epoch,
            logical_op_id: "op-pause-1".to_owned(),
            device: sample_device("dev-1", true, true, false, false),
            now_ms: 120,
        },
    );
    assert_eq!(
        state.remote_devices.find_device("dev-1").unwrap().status(),
        RemoteDeviceStatus::Paused
    );

    // Emergency Stop -> settles emergency_stopped
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceControlRequested {
            device_id: "dev-1".to_owned(),
            control: RemoteDeviceControlAction::EmergencyStop,
            logical_op_id: "op-stop-1".to_owned(),
            now_ms: 130,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::ControlRemoteDevice {
            control: RemoteDeviceControlAction::EmergencyStop,
            ..
        }]
    ));
    let _ = reduce(
        &mut state,
        Action::RemoteDeviceControlSettled {
            session_epoch: epoch,
            logical_op_id: "op-stop-1".to_owned(),
            device: sample_device("dev-1", false, true, true, false),
            now_ms: 140,
        },
    );
    assert_eq!(
        state.remote_devices.find_device("dev-1").unwrap().status(),
        RemoteDeviceStatus::EmergencyStopped
    );

    // Attempting to resume an emergency-stopped device MUST fail closed without emitting network effect.
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceControlRequested {
            device_id: "dev-1".to_owned(),
            control: RemoteDeviceControlAction::Resume,
            logical_op_id: "op-resume-blocked".to_owned(),
            now_ms: 150,
        },
    );
    assert!(matches!(effects.as_slice(), [Effect::EmitNotice { .. }]));
    assert!(state.remote_devices.error.is_some());

    // Revoke is always allowed.
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceControlRequested {
            device_id: "dev-1".to_owned(),
            control: RemoteDeviceControlAction::Revoke,
            logical_op_id: "op-revoke-1".to_owned(),
            now_ms: 160,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::ControlRemoteDevice {
            control: RemoteDeviceControlAction::Revoke,
            ..
        }]
    ));
}

#[test]
fn remote_task_requires_server_approval_and_online_device() {
    let mut state = authenticated_state();
    let epoch = state.session.scope.session_epoch;
    let _ = reduce(
        &mut state,
        Action::RemoteDevicesLoaded {
            session_epoch: epoch,
            capabilities: Some(sample_caps(true, true)),
            devices: vec![
                sample_device("dev-online", true, false, false, false),
                sample_device("dev-paused", true, true, false, false),
            ],
            now_ms: 100,
        },
    );

    // 1. Attempting to bypass server-side approval MUST fail closed.
    let bypass_req = RemoteDeviceActionRequest {
        device_id: "dev-online".to_owned(),
        capability_kind: "desktop_ocr".to_owned(),
        goal: "Capture screen text".to_owned(),
        profile: None,
        model: None,
        require_server_approval: false,
        logical_op_id: "op-task-bypass".to_owned(),
    };
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceTaskSubmitted {
            request: bypass_req,
            now_ms: 110,
        },
    );
    assert!(matches!(effects.as_slice(), [Effect::EmitNotice { .. }]));
    assert!(
        state
            .remote_devices
            .error
            .as_deref()
            .unwrap()
            .contains("Sentinel/Approval")
    );

    // 2. Unsupported capability kind MUST fail closed.
    let bad_cap_req = RemoteDeviceActionRequest {
        device_id: "dev-online".to_owned(),
        capability_kind: "raw_kernel_driver".to_owned(),
        goal: "Unsafe op".to_owned(),
        profile: None,
        model: None,
        require_server_approval: true,
        logical_op_id: "op-task-bad-cap".to_owned(),
    };
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceTaskSubmitted {
            request: bad_cap_req,
            now_ms: 120,
        },
    );
    assert!(matches!(effects.as_slice(), [Effect::EmitNotice { .. }]));

    // 3. Paused device MUST fail closed.
    let paused_req = RemoteDeviceActionRequest {
        device_id: "dev-paused".to_owned(),
        capability_kind: "desktop_ocr".to_owned(),
        goal: "Read dialog".to_owned(),
        profile: None,
        model: None,
        require_server_approval: true,
        logical_op_id: "op-task-paused".to_owned(),
    };
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceTaskSubmitted {
            request: paused_req,
            now_ms: 130,
        },
    );
    assert!(matches!(effects.as_slice(), [Effect::EmitNotice { .. }]));

    // 4. Valid server-approved task on online device emits SubmitRemoteDeviceTask & tracks OutcomeUnknown.
    let valid_req = RemoteDeviceActionRequest {
        device_id: "dev-online".to_owned(),
        capability_kind: "desktop_ocr".to_owned(),
        goal: "Read active build status window".to_owned(),
        profile: Some("default".to_owned()),
        model: None,
        require_server_approval: true,
        logical_op_id: "op-task-ok".to_owned(),
    };
    let effects = reduce(
        &mut state,
        Action::RemoteDeviceTaskSubmitted {
            request: valid_req,
            now_ms: 140,
        },
    );
    assert!(matches!(
        effects.as_slice(),
        [Effect::SubmitRemoteDeviceTask { .. }]
    ));

    let _ = reduce(
        &mut state,
        Action::RemoteDeviceOperationOutcomeUnknown {
            session_epoch: epoch,
            logical_op_id: "op-task-ok".to_owned(),
            reason: "connection reset after POST".to_owned(),
            now_ms: 150,
        },
    );
    assert!(matches!(
        state
            .remote_devices
            .receipts
            .get("op-task-ok")
            .map(|r| &r.status),
        Some(RemoteDeviceReceiptStatus::OutcomeUnknown { .. })
    ));
}

#[test]
fn logout_and_workspace_switch_purge_all_remote_device_state() {
    let mut state = authenticated_state();
    let epoch = state.session.scope.session_epoch;
    let _ = reduce(
        &mut state,
        Action::RemoteDeviceDetailLoaded {
            session_epoch: epoch,
            detail: RemoteDeviceDetail {
                device: sample_device("dev-1", true, false, false, false),
                consents: vec![RemoteDeviceConsent {
                    capability_kind: "desktop_ocr".to_owned(),
                    granted: true,
                    target_scope_json: "{}".to_owned(),
                    consent_version: 1,
                    expires_at: None,
                    revoked_at: None,
                    updated_at: None,
                }],
                dispatches: vec![RemoteDeviceDispatch {
                    dispatch_id: "disp-1".to_owned(),
                    tool_intent_id: "ti-1".to_owned(),
                    operation: "desktop_ocr".to_owned(),
                    status: "UNKNOWN".to_owned(),
                    window_identity: None,
                    window_generation: None,
                    receipt_ref: None,
                    expires_at: None,
                    created_at: None,
                    updated_at: None,
                }],
                unknown_count: 1,
            },
            now_ms: 500,
        },
    );
    assert!(state.remote_devices.has_unknown_dispatches());

    let _ = switch_account_or_workspace(&mut state, "acct-2".to_owned(), None, "ws-2".to_owned());
    assert!(state.remote_devices.devices.is_empty());
    assert!(state.remote_devices.selected_detail.is_none());
    assert!(state.remote_devices.receipts.is_empty());

    let _ = logout_and_purge(&mut state, Some("manual logout".to_owned()));
    assert!(state.remote_devices.devices.is_empty());
    assert!(state.remote_devices.active_pairing.is_none());
}
