use client_core::{Action, Effect, RemoteDeviceActionRequest, RemoteDeviceControlAction};
use client_runtime::{
    EffectExecutionReport, RuntimeCommand, RuntimeEvent, RuntimeExecutor, RuntimeScopeEnvelope,
};

#[test]
fn stale_session_epoch_discards_all_remote_device_effects() {
    let mut exec = RuntimeExecutor::new();
    exec.execute_command(
        RuntimeCommand::UpdateActiveEnvelope {
            envelope: RuntimeScopeEnvelope::new(5, 0),
        },
        &mut |_| {},
    );

    let effects = vec![
        Effect::FetchRemoteDevices { session_epoch: 4 },
        Effect::FetchRemoteDeviceDetail {
            session_epoch: 4,
            device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
        },
        Effect::StartRemoteDevicePairing {
            session_epoch: 4,
            display_name: "WinPC".to_owned(),
            origin: "https://win.local".to_owned(),
            device_id: None,
            idempotency_key: "idem-1".to_owned(),
            logical_op_id: "op-1".to_owned(),
        },
        Effect::ApproveRemoteDevicePairing {
            session_epoch: 4,
            pairing_id: "pair-1".to_owned(),
            verification_code: "123456".to_owned(),
            idempotency_key: "idem-2".to_owned(),
            logical_op_id: "op-2".to_owned(),
        },
        Effect::ControlRemoteDevice {
            session_epoch: 4,
            device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
            control: RemoteDeviceControlAction::Pause,
            idempotency_key: "idem-3".to_owned(),
            logical_op_id: "op-3".to_owned(),
        },
        Effect::UpdateRemoteDeviceConsent {
            session_epoch: 4,
            device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
            capability_kind: "desktop_ocr".to_owned(),
            granted: true,
            target_scope_json: "{}".to_owned(),
            ttl_seconds: Some(3600),
            idempotency_key: "idem-4".to_owned(),
            logical_op_id: "op-4".to_owned(),
        },
        Effect::SubmitRemoteDeviceTask {
            session_epoch: 4,
            request: RemoteDeviceActionRequest {
                device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
                capability_kind: "desktop_ocr".to_owned(),
                goal: "Read build window".to_owned(),
                profile: None,
                model: None,
                require_server_approval: true,
                logical_op_id: "op-5".to_owned(),
            },
            idempotency_key: "idem-5".to_owned(),
        },
    ];

    for eff in effects {
        let report = exec.execute_effect(eff);
        assert!(
            matches!(report, EffectExecutionReport::StaleDiscarded { .. }),
            "expected StaleDiscarded, got {report:?}"
        );
    }
}

#[test]
fn submit_remote_device_task_fails_closed_when_server_approval_disabled() {
    let mut exec = RuntimeExecutor::new();
    exec.execute_command(
        RuntimeCommand::UpdateActiveEnvelope {
            envelope: RuntimeScopeEnvelope::new(1, 0),
        },
        &mut |_| {},
    );

    let report = exec.execute_effect(Effect::SubmitRemoteDeviceTask {
        session_epoch: 1,
        request: RemoteDeviceActionRequest {
            device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
            capability_kind: "desktop_ocr".to_owned(),
            goal: "Attempt direct execution".to_owned(),
            profile: None,
            model: None,
            require_server_approval: false,
            logical_op_id: "op-bypass".to_owned(),
        },
        idempotency_key: "idem-bypass".to_owned(),
    });

    match report {
        EffectExecutionReport::Failed {
            context,
            message,
            actions,
            ..
        } => {
            assert_eq!(context, "submit_remote_device_task");
            assert!(message.contains("Sentinel/Approval"));
            assert!(matches!(
                actions.as_slice(),
                [Action::RemoteDeviceRequestFailed {
                    logical_op_id: Some(op),
                    ..
                }] if op == "op-bypass"
            ));
        }
        other => panic!("expected fail-closed Failed report, got {other:?}"),
    }
}

#[test]
fn unauthenticated_executor_propagates_fail_closed_error_action() {
    let mut exec = RuntimeExecutor::new();
    let env = RuntimeScopeEnvelope::new(2, 0);
    exec.execute_command(
        RuntimeCommand::UpdateActiveEnvelope {
            envelope: env.clone(),
        },
        &mut |_| {},
    );

    let mut events = Vec::new();
    exec.execute_command(
        RuntimeCommand::ControlRemoteDevice {
            envelope: env,
            device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
            control: RemoteDeviceControlAction::EmergencyStop,
            idempotency_key: "idem-stop-unauth".to_owned(),
            logical_op_id: "op-stop-unauth".to_owned(),
        },
        &mut |ev| events.push(ev),
    );

    assert!(events.iter().any(|ev| matches!(
        ev,
        RuntimeEvent::CoreAction { action, .. }
            if matches!(
                action.as_ref(),
                Action::RemoteDeviceRequestFailed {
                    logical_op_id: Some(op),
                    ..
                } if op == "op-stop-unauth"
            )
    )));
}

#[test]
fn invalid_consent_target_scope_json_fails_closed_before_network() {
    let mut exec = RuntimeExecutor::new();
    exec.execute_command(
        RuntimeCommand::UpdateActiveEnvelope {
            envelope: RuntimeScopeEnvelope::new(3, 0),
        },
        &mut |_| {},
    );

    let report = exec.execute_effect(Effect::UpdateRemoteDeviceConsent {
        session_epoch: 3,
        device_id: "01950000-0000-7000-8000-000000000001".to_owned(),
        capability_kind: "desktop_ocr".to_owned(),
        granted: true,
        target_scope_json: "not-a-json-object".to_owned(),
        ttl_seconds: Some(600),
        idempotency_key: "idem-bad-json".to_owned(),
        logical_op_id: "op-bad-json".to_owned(),
    });

    assert!(matches!(
        report,
        EffectExecutionReport::Failed { context, .. } if context == "update_remote_device_consent"
    ));
}
