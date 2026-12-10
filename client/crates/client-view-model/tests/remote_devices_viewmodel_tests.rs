use client_view_model::{
    RemoteDeviceBadgeTone, RemoteDeviceCapabilitiesInput, RemoteDeviceConsentInput,
    RemoteDeviceDispatchInput, RemoteDevicePairingInput, RemoteDeviceProjectionInput,
    RemoteDeviceStatusView, RemoteDevicesProjectionInput, RemoteManagementMode,
    project_remote_devices,
};

#[test]
fn view_model_distinguishes_server_mediated_remote_management_from_local_ipc() {
    let input = RemoteDevicesProjectionInput {
        loading: false,
        error: None,
        capabilities: Some(RemoteDeviceCapabilitiesInput {
            state: "READY_DEV".to_owned(),
            enabled: true,
            management_available: true,
            mode: "live_relay".to_owned(),
            reason: "ok".to_owned(),
        }),
        devices: vec![
            RemoteDeviceProjectionInput {
                device_id: "dev-online".to_owned(),
                display_name: "Studio Windows PC".to_owned(),
                origin: "https://win-studio.local".to_owned(),
                device_claim_epoch: 2,
                connection_generation: 1,
                revocation_generation: 0,
                online: true,
                paused: false,
                emergency_stopped: false,
                revoked: false,
                last_seen_at: Some("2026-12-10T09:00:00Z".to_owned()),
            },
            RemoteDeviceProjectionInput {
                device_id: "dev-paused".to_owned(),
                display_name: "Build Runner PC".to_owned(),
                origin: "https://win-build.local".to_owned(),
                device_claim_epoch: 3,
                connection_generation: 1,
                revocation_generation: 0,
                online: true,
                paused: true,
                emergency_stopped: false,
                revoked: false,
                last_seen_at: Some("2026-12-10T08:55:00Z".to_owned()),
            },
            RemoteDeviceProjectionInput {
                device_id: "dev-revoked".to_owned(),
                display_name: "Retired Laptop".to_owned(),
                origin: "https://old-laptop.local".to_owned(),
                device_claim_epoch: 9,
                connection_generation: 4,
                revocation_generation: 2,
                online: false,
                paused: true,
                emergency_stopped: true,
                revoked: true,
                last_seen_at: None,
            },
        ],
        selected_device_id: Some("dev-online".to_owned()),
        selected_consents: vec![RemoteDeviceConsentInput {
            capability_kind: "desktop_ocr".to_owned(),
            granted: true,
            consent_version: 2,
            expires_at: Some("2026-12-10T10:00:00Z".to_owned()),
            revoked_at: None,
        }],
        selected_dispatches: vec![RemoteDeviceDispatchInput {
            dispatch_id: "disp-1".to_owned(),
            operation: "desktop_ocr".to_owned(),
            status: "UNKNOWN".to_owned(),
            receipt_ref: None,
            created_at: Some("2026-12-10T09:01:00Z".to_owned()),
        }],
        unknown_dispatch_count: 1,
        active_pairing: Some(RemoteDevicePairingInput {
            pairing_id: "pair-1".to_owned(),
            device_id: "dev-pending".to_owned(),
            display_name: "New Windows PC".to_owned(),
            expires_at: "2026-12-10T09:10:00Z".to_owned(),
            state: "WAITING_DEVICE".to_owned(),
        }),
        pending_receipt_count: 1,
        unknown_receipt_count: 1,
    };

    let vm = project_remote_devices(&input);
    assert_eq!(
        vm.management_mode,
        RemoteManagementMode::ServerMediatedCloudRelay
    );
    assert!(!vm.local_ipc_used);
    assert!(vm.server_approval_required);
    assert!(vm.management_mode_banner.contains("/v1/devices/*"));
    assert!(vm.management_mode_banner.contains("no direct local IPC"));

    assert_eq!(vm.online_count, 1);
    assert_eq!(vm.paused_count, 1);
    assert_eq!(vm.stopped_or_revoked_count, 1);
    assert_eq!(vm.unknown_dispatch_count, 1);
    assert_eq!(vm.pending_receipt_count, 1);
    assert_eq!(vm.unknown_receipt_count, 1);

    let online = &vm.devices[0];
    assert_eq!(online.status, RemoteDeviceStatusView::Online);
    assert_eq!(online.badge_tone, RemoteDeviceBadgeTone::Success);
    assert!(online.can_pause);
    assert!(!online.can_resume);
    assert!(online.can_emergency_stop);
    assert!(online.can_revoke);
    assert!(online.can_submit_server_approved_task);
    assert!(online.selected);

    let paused = &vm.devices[1];
    assert_eq!(paused.status, RemoteDeviceStatusView::Paused);
    assert_eq!(paused.badge_tone, RemoteDeviceBadgeTone::Warning);
    assert!(!paused.can_pause);
    assert!(paused.can_resume);
    assert!(!paused.can_submit_server_approved_task);

    let revoked = &vm.devices[2];
    assert_eq!(revoked.status, RemoteDeviceStatusView::Revoked);
    assert_eq!(revoked.badge_tone, RemoteDeviceBadgeTone::Danger);
    assert!(!revoked.can_pause);
    assert!(!revoked.can_resume);
    assert!(!revoked.can_emergency_stop);
    assert!(!revoked.can_revoke);
    assert!(!revoked.can_submit_server_approved_task);

    assert!(vm.selected_dispatches[0].is_unknown);
    assert_eq!(vm.selected_consents[0].status_label, "Granted");
    assert_eq!(
        vm.active_pairing.as_ref().unwrap().state,
        "WAITING_DEVICE"
    );
}

#[test]
fn view_model_disables_management_actions_when_server_profile_forbids_management() {
    let input = RemoteDevicesProjectionInput {
        capabilities: Some(RemoteDeviceCapabilitiesInput {
            state: "DISABLED".to_owned(),
            enabled: false,
            management_available: false,
            mode: "foundation_disabled".to_owned(),
            reason: "PRODUCTION_DISABLED".to_owned(),
        }),
        devices: vec![RemoteDeviceProjectionInput {
            device_id: "dev-1".to_owned(),
            display_name: "Prod PC".to_owned(),
            origin: "https://prod.local".to_owned(),
            device_claim_epoch: 1,
            connection_generation: 1,
            revocation_generation: 0,
            online: true,
            paused: false,
            emergency_stopped: false,
            revoked: false,
            last_seen_at: None,
        }],
        ..RemoteDevicesProjectionInput::default()
    };

    let vm = project_remote_devices(&input);
    assert!(!vm.management_available);
    assert!(!vm.devices[0].can_pause);
    assert!(!vm.devices[0].can_submit_server_approved_task);
    // Emergency stop & revoke remain available even when general management is disabled.
    assert!(vm.devices[0].can_emergency_stop);
    assert!(vm.devices[0].can_revoke);
}
