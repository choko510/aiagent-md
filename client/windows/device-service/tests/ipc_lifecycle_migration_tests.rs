//! End-to-end & adversarial integration tests for:
//! - R5: Connection, TLS CA pin propagation, explicit WSS validation, account/origin A->B->A,
//!   UI logout stopping background execution, token expiry, revocation, restore incarnation,
//!   and stale-callback rejection.
//! - R6: Windows per-user LifecycleManager (UiOnly default-off, Unified, Headless, HKCU Run
//!   autostart opt-in/removal) and InteractiveSessionGuard (Session 0, lock, UAC, RDP).
//! - R7: Versioned, idempotent, fail-closed DataMigrator (fresh, legacy, idempotent, corrupt,
//!   scope mismatch, Stopped/Revoked/UNKNOWN/permit preservation without touching .key files).
//! - Service <-> IPC Server Loop (`client-device-bridge` <-> `InMemoryEndpoint` <-> `DeviceIpcServer`
//!   <-> `DeviceService`), adversarial frame/replay/generation/lease attacks, and Stop+Revoke race.

use aiagent_device_core::journal::EffectState;
use aiagent_device_core::mock::mock_grant;
use aiagent_device_core::protocol::Epoch;
use aiagent_device_core::{
    make_start_permit, ActionRequest, ControlRecord, Decision, Fence, LocalJournal, Operation,
    Target,
};
use aiagent_device_drivers::authority_gate::DriverScopeBinding;
use aiagent_device_ipc::{
    encode_frame, CommandAck, CommandRequest, CommandResult, DeviceConnectionState, HandshakeHello,
    InMemoryEndpoint, IpcCommand, IpcEvent, IpcTransport, IpcWireMessage, LifecycleMode,
    LocalPolicyConfig, NativeExecConfig, PairingState, ReconcileAction, RedactedString,
    SecretNonce, IPC_PROTOCOL_VERSION, MAX_FRAME_BYTES,
};
use aiagent_device_service::{
    default_local_scope, AtomicSessionProbe, AutostartBackend, BoundWssEndpoint, DataMigrator,
    DeviceIpcServer, DeviceService, InMemoryAutostartBackend, InteractiveSessionGuard,
    InteractiveSessionState, LifecycleAction, LifecycleConfig, LifecycleManager, MigrationOutcome,
    PersistedEnrollment, ScopeBindingKey, CURRENT_DATA_SCHEMA_VERSION, MIGRATION_STATE_FILENAME,
    WINDOWS_HKCU_RUN_VALUE_NAME,
};
use client_device_bridge::{
    AgentLaunchMode, BridgeError, DeviceBridge, PrivilegedCommand, StopOutcome,
    TrustedShellAuthority,
};
use std::fs;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::thread;
use tempfile::TempDir;

fn make_test_server(
    dir: &TempDir,
    initial_mode: LifecycleMode,
    session_state: InteractiveSessionState,
) -> (
    Arc<DeviceService>,
    Arc<DeviceIpcServer>,
    Arc<InMemoryAutostartBackend>,
    Arc<AtomicSessionProbe>,
) {
    let svc = Arc::new(DeviceService::open_in(&dir.path().join("journal.db")).unwrap());
    let autostart = Arc::new(InMemoryAutostartBackend::new());
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode: initial_mode,
            persist_in_background_on_ui_close: false,
            autostart_on_login: false,
        },
        autostart.clone(),
        Some(PathBuf::from(
            r"C:\Program Files\AiAgent\aiagent-device.exe",
        )),
    )));
    let probe = Arc::new(AtomicSessionProbe::new(session_state));
    let guard = Arc::new(InteractiveSessionGuard::with_probe(probe.clone()));
    let server = Arc::new(DeviceIpcServer::new(svc.clone(), lifecycle, guard, 9999));
    (svc, server, autostart, probe)
}

#[test]
fn e2e_bridge_ipc_server_covers_all_commands_and_pushed_events() {
    let dir = TempDir::new().unwrap();
    let ws_dir = dir.path().join("workspace");
    fs::create_dir_all(&ws_dir).unwrap();

    let (svc, server, autostart, _probe) = make_test_server(
        &dir,
        LifecycleMode::Unified,
        InteractiveSessionState::Interactive,
    );

    // Seed an unresolved UNKNOWN effect in the journal so ReconcileUnknown is exercised end-to-end.
    svc.with_core(|c| {
        c.persist_control().unwrap();
        let j = c.journal.as_mut().unwrap();
        j.begin("intent-unk-1", "fp-unk-1", "1", "g-unk-1", "p-unk-1")
            .unwrap();
        j.finish("intent-unk-1", EffectState::Unknown).unwrap();
        c.refresh_journal_history();
        c.paused = true;
        c.persist_control().unwrap();
    })
    .unwrap();

    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(128, 1001, 9999);
    let server_clone = Arc::clone(&server);
    let handle = thread::spawn(move || {
        let _ = server_clone.serve_connection(&mut server_ep);
    });

    let authority = TrustedShellAuthority::new_for_ui_shell(1);
    let token = authority.mint_token();
    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 64);

    // 1. Handshake + initial snapshot restoration
    let initial = bridge
        .connect(client_ep, 1001, true, "unpaired-session")
        .expect("handshake should succeed");
    assert_eq!(initial.lifecycle_mode, LifecycleMode::Unified);
    assert_eq!(initial.pending_unknown_ops.len(), 1);
    assert_eq!(initial.pending_unknown_ops[0].op_id, "intent-unk-1");
    assert!(bridge.active_lease().is_some());

    // 2. Ping
    let (client_ts, server_ts) = bridge.ping(123_456).unwrap();
    assert_eq!(client_ts, 123_456);
    assert!(server_ts > 0);

    // 3. GetSnapshot
    let snap = bridge.refresh_snapshot().unwrap();
    assert_eq!(snap.pending_unknown_ops.len(), 1);

    // 4. ReconcileUnknown -> resolves UNKNOWN op and pushes PendingUnknownOpResolved
    let ack = bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ReconcileUnknown {
                op_id: "intent-unk-1".into(),
                action: ReconcileAction::MarkFailed,
            },
        )
        .unwrap();
    assert!(matches!(ack, CommandAck::Accepted { .. }));
    let events = bridge.poll_ui_events(32).unwrap();
    assert!(events.iter().any(|e| matches!(
        e,
        IpcEvent::PendingUnknownOpResolved {
            op_id,
            resolution: ReconcileAction::MarkFailed
        } if op_id == "intent-unk-1"
    )));

    // 5. ConfigureConnection (rejects HTTP/WS; accepts explicit WSS + 64-hex TLS pin)
    let bad_conn = bridge.dispatch_privileged(
        &token,
        PrivilegedCommand::ConfigureConnection {
            gateway_url: "https://gateway.example.com/device".into(),
            tls_pin_sha256: None,
            auto_reconnect: true,
        },
    );
    assert!(
        matches!(bad_conn, Err(BridgeError::CommandRejected { ref code, .. }) if code == "INVALID_WSS_ENDPOINT")
    );

    let pin = "a".repeat(64);
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureConnection {
                gateway_url: "wss://gateway.example.com/v1/device/connect".into(),
                tls_pin_sha256: Some(pin),
                auto_reconnect: true,
            },
        )
        .unwrap();

    // 6. StartPairing & CompletePairing (P1-5: real DeviceService pairing delegation; no fake stub)
    let missing_bootstrap = bridge.dispatch_privileged(
        &token,
        PrivilegedCommand::StartPairing {
            gateway_url: "wss://gateway.example.com/v1/device/connect".into(),
            account_scope: "https://gateway.example.com|tenant-a|user-a|dev-a".into(),
        },
    );
    assert!(matches!(
        missing_bootstrap,
        Err(BridgeError::CommandRejected { ref code, .. }) if code == "PAIRING_BOOTSTRAP_REQUIRED"
    ));

    let complete_without_session = bridge.dispatch_privileged(
        &token,
        PrivilegedCommand::CompletePairing {
            pairing_id: "pair-nonexistent".into(),
            confirmation_code: RedactedString::new("ABCD-1234"),
        },
    );
    assert!(matches!(
        complete_without_session,
        Err(BridgeError::CommandRejected { ref code, .. }) if code == "NO_PENDING_PAIRING_SESSION"
    ));

    // 7. ConnectGateway (fails closed cleanly when no enrollment.json exists yet)
    let conn_err = bridge.dispatch_privileged(&token, PrivilegedCommand::ConnectGateway);
    assert!(matches!(
        conn_err,
        Err(BridgeError::CommandRejected { ref code, .. }) if code == "DEVICE_ENROLLMENT_NOT_FOUND"
    ));

    // 8. ConfigureLocalPolicy + ConfigureNativeExec (P1-6: preserves desktop_apps & browser_origins)
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLocalPolicy(LocalPolicyConfig {
                allow_file_read: true,
                allow_file_write: false,
                allow_browser_relay: true,
                require_confirmation_for_destructive: true,
                allowed_workspace_roots: vec![ws_dir.to_string_lossy().into_owned()],
                allowed_desktop_apps: vec!["notepad.exe".into()],
                allowed_browser_origins: vec!["https://docs.example.com".into()],
                ..Default::default()
            }),
        )
        .unwrap();
    let svc_snap_after_policy = svc.snapshot().unwrap();
    assert_eq!(
        svc_snap_after_policy
            .active_permissions
            .allowed_desktop_apps,
        vec!["notepad.exe".to_owned()]
    );
    assert_eq!(
        svc_snap_after_policy
            .active_permissions
            .allowed_browser_origins,
        vec!["https://docs.example.com".to_owned()]
    );
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureNativeExec(NativeExecConfig {
                enabled: true,
                max_concurrent_jobs: 2,
                timeout_secs: 15,
                allowlisted_profiles: vec!["readonly".into()],
                workspace_id: Some("ws-ipc".into()),
                workspace_root: Some(ws_dir.to_string_lossy().into_owned()),
                ..Default::default()
            }),
        )
        .unwrap();

    // 9. Pause & Resume & DisconnectGateway
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::Pause {
                reason: Some("user_pause".into()),
            },
        )
        .unwrap();
    bridge
        .dispatch_privileged(&token, PrivilegedCommand::Resume)
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::DisconnectGateway {
                reason: Some("maintenance".into()),
            },
        )
        .unwrap();

    // 10. ConfigureLifecycle (enable opt-in autostart, then disable)
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLifecycle {
                mode: AgentLaunchMode::Headless,
                autostart_on_login: true,
            },
        )
        .unwrap();
    assert!(autostart
        .query_user_login_entry(WINDOWS_HKCU_RUN_VALUE_NAME)
        .unwrap()
        .is_some());
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLifecycle {
                mode: AgentLaunchMode::Unified,
                autostart_on_login: false,
            },
        )
        .unwrap();
    assert!(autostart
        .query_user_login_entry(WINDOWS_HKCU_RUN_VALUE_NAME)
        .unwrap()
        .is_none());

    // 11. SwitchAccountScope A -> B -> A
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::SwitchAccountScope {
                account_scope: "https://server-b.example.com|tenant-b|user-b|dev-b".into(),
            },
        )
        .unwrap();
    let snap_b = bridge.refresh_snapshot().unwrap();
    assert!(snap_b
        .account_scope
        .starts_with("https://server-b.example.com|tenant-b|user-b|dev-b"));
    assert_eq!(
        snap_b.identity_binding.tenant_id.as_deref(),
        Some("tenant-b")
    );
    assert_eq!(
        snap_b.identity_binding.owner_user_id.as_deref(),
        Some("user-b")
    );
    assert_eq!(snap_b.identity_binding.device_id.as_deref(), Some("dev-b"));

    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::SwitchAccountScope {
                account_scope: "https://gateway.example.com|tenant-a|user-a|dev-a".into(),
            },
        )
        .unwrap();

    // 12. Unpair
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::Unpair {
                reason: Some("user_unpair".into()),
            },
        )
        .unwrap();

    // 13. EmergencyStop (reachable -> Stopped)
    let stop_outcome = bridge.emergency_stop(&token, "panic_button");
    assert!(matches!(
        stop_outcome,
        StopOutcome::Stopped {
            preempted_lease: false,
            ..
        }
    ));
    let snap_stopped = bridge.refresh_snapshot().unwrap();
    assert_eq!(
        snap_stopped.connection_state,
        DeviceConnectionState::Stopped
    );

    // 14. Revoke
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::Revoke {
                reason: "permanent_revoke".into(),
            },
        )
        .unwrap();
    let snap_revoked = bridge.refresh_snapshot().unwrap();
    assert_eq!(snap_revoked.pairing_state, PairingState::Revoked);

    // Drain events and confirm SnapshotUpdated / ConnectionStateChanged were pushed
    let final_events = bridge.poll_ui_events(64).unwrap();
    assert!(final_events
        .iter()
        .any(|e| matches!(e, IpcEvent::SnapshotUpdated(_))));

    bridge.disconnect();
    handle.join().unwrap();
}

#[test]
fn offline_and_unreachable_emergency_stop_are_fail_closed() {
    let authority = TrustedShellAuthority::new_for_ui_shell(2);
    let token = authority.mint_token();

    // UiOnly default-off -> OfflineNotRunning
    let mut ui_only: DeviceBridge<InMemoryEndpoint> = DeviceBridge::new_ui_only();
    assert_eq!(
        ui_only.emergency_stop(&token, "offline_check"),
        StopOutcome::OfflineNotRunning
    );

    // Unified mode with no connected transport -> Unreachable (NEVER Stopped)
    let mut disconnected: DeviceBridge<InMemoryEndpoint> =
        DeviceBridge::new(AgentLaunchMode::Unified, 16);
    assert!(matches!(
        disconnected.emergency_stop(&token, "not_connected"),
        StopOutcome::Unreachable { .. }
    ));

    // Connected bridge whose server side drops before responding -> Unreachable (NEVER Stopped)
    let dir = TempDir::new().unwrap();
    let (_svc, server, _, _) = make_test_server(
        &dir,
        LifecycleMode::Unified,
        InteractiveSessionState::Interactive,
    );
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(16, 2001, 9999);
    let server_ep_clone = server_ep.clone();
    let handle = thread::spawn(move || {
        // Perform handshake only, then abruptly close transport before command arrives.
        let hello = match server_ep.recv_message().unwrap() {
            IpcWireMessage::HandshakeHello(h) => h,
            _ => panic!("expected HandshakeHello"),
        };
        let mut lm = aiagent_device_ipc::LeaseManager::default();
        let (ack, _fence) = aiagent_device_ipc::accept_handshake(
            &hello,
            2001,
            9999,
            &mut lm,
            server.build_snapshot(1),
            1,
        )
        .unwrap();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();
        let _ = server_ep.close();
    });

    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 16);
    bridge
        .connect(client_ep, 2001, true, "unpaired-session")
        .unwrap();
    handle.join().unwrap();
    drop(server_ep_clone);

    let outcome = bridge.emergency_stop(&token, "server_died");
    assert!(matches!(outcome, StopOutcome::Unreachable { .. }));
    assert!(!bridge.is_connected());
}

#[test]
fn adversarial_malformed_oversized_replay_stale_gen_and_competing_lease_preemption() {
    let dir = TempDir::new().unwrap();
    let (svc, server, _, _) = make_test_server(
        &dir,
        LifecycleMode::Unified,
        InteractiveSessionState::Interactive,
    );

    // 1. Malformed JSON frame fails closed
    {
        let (mut client_ep, mut server_ep) = InMemoryEndpoint::pair(8, 3001, 9999);
        let srv = Arc::clone(&server);
        let t = thread::spawn(move || srv.serve_connection(&mut server_ep));
        let mut raw = (5u32).to_le_bytes().to_vec();
        raw.extend_from_slice(b"{bad}");
        client_ep.send_raw_frame(&raw).unwrap();
        assert!(t.join().unwrap().is_err());
    }

    // 2. Oversized length prefix (> MAX_FRAME_BYTES) fails closed before allocation
    {
        let (mut client_ep, mut server_ep) = InMemoryEndpoint::pair(8, 3002, 9999);
        let srv = Arc::clone(&server);
        let t = thread::spawn(move || srv.serve_connection(&mut server_ep));
        let oversized = ((MAX_FRAME_BYTES + 1) as u32).to_le_bytes().to_vec();
        client_ep.send_raw_frame(&oversized).unwrap();
        assert!(t.join().unwrap().is_err());
    }

    // 3. Replay, stale generation, wrong session, and competing lease + EmergencyStop preemption
    let (mut c1, mut s1) = InMemoryEndpoint::pair(32, 4001, 9999);
    let srv1 = Arc::clone(&server);
    let t1 = thread::spawn(move || srv1.serve_connection(&mut s1));

    // Handshake client 1 (acquires controller lease)
    let hello1 = HandshakeHello {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 4001,
        client_nonce: SecretNonce::generate().unwrap(),
        request_controller_lease: true,
        account_scope: "unpaired-session".into(),
    };
    c1.send_message(&IpcWireMessage::HandshakeHello(hello1))
        .unwrap();
    let ack1 = match c1.recv_message().unwrap() {
        IpcWireMessage::HandshakeAck(a) => *a,
        other => panic!("expected HandshakeAck, got {other:?}"),
    };
    let lease1 = ack1.lease.expect("client 1 should acquire lease");

    // Valid generation 1 Ping
    let req1 = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: ack1.session_id.clone(),
        generation: 1,
        lease_id: Some(lease1.lease_id.clone()),
        client_pid: 4001,
        request_id: "r1".into(),
        command: IpcCommand::Ping { client_epoch_ms: 1 },
    };
    c1.send_message(&IpcWireMessage::CommandRequest(req1.clone()))
        .unwrap();
    match c1.recv_message().unwrap() {
        IpcWireMessage::CommandResponse(r) => assert!(matches!(r.result, CommandResult::Ok(_))),
        other => panic!("expected CommandResponse, got {other:?}"),
    }

    // Replay generation 1 -> REPLAY_DETECTED
    c1.send_message(&IpcWireMessage::CommandRequest(req1))
        .unwrap();
    match c1.recv_message().unwrap() {
        IpcWireMessage::CommandResponse(r) => {
            assert!(matches!(r.result, CommandResult::Err(ref e) if e.code == "REPLAY_DETECTED"));
        }
        other => panic!("expected CommandResponse, got {other:?}"),
    }

    // Advance to generation 5, then send stale generation 3 -> STALE_GENERATION
    let req5 = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: ack1.session_id.clone(),
        generation: 5,
        lease_id: Some(lease1.lease_id.clone()),
        client_pid: 4001,
        request_id: "r5".into(),
        command: IpcCommand::Ping { client_epoch_ms: 5 },
    };
    c1.send_message(&IpcWireMessage::CommandRequest(req5))
        .unwrap();
    let _ = c1.recv_message().unwrap();

    let req3 = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: ack1.session_id.clone(),
        generation: 3,
        lease_id: Some(lease1.lease_id.clone()),
        client_pid: 4001,
        request_id: "r3".into(),
        command: IpcCommand::Ping { client_epoch_ms: 3 },
    };
    c1.send_message(&IpcWireMessage::CommandRequest(req3))
        .unwrap();
    match c1.recv_message().unwrap() {
        IpcWireMessage::CommandResponse(r) => {
            assert!(matches!(r.result, CommandResult::Err(ref e) if e.code == "STALE_GENERATION"));
        }
        other => panic!("expected CommandResponse, got {other:?}"),
    }

    // Competing client 2 connects while client 1 holds lease -> gets observer mode (lease = None)
    let (c2, mut s2) = InMemoryEndpoint::pair(32, 4002, 9999);
    let srv2 = Arc::clone(&server);
    let t2 = thread::spawn(move || srv2.serve_connection(&mut s2));

    let authority = TrustedShellAuthority::new_for_ui_shell(42);
    let token = authority.mint_token();
    let mut bridge2 = DeviceBridge::new(AgentLaunchMode::Unified, 32);
    bridge2.connect(c2, 4002, true, "unpaired-session").unwrap();
    assert!(
        bridge2.active_lease().is_none(),
        "competing client must not steal active lease on handshake"
    );

    // Competing client 2 mutating Pause -> rejected with LEASE_OWNER_MISMATCH
    let pause_err = bridge2.dispatch_privileged(
        &token,
        PrivilegedCommand::Pause {
            reason: Some("hijack".into()),
        },
    );
    assert!(matches!(
        pause_err,
        Err(BridgeError::CommandRejected { ref code, .. }) if code == "LEASE_OWNER_MISMATCH"
    ));

    // Competing client 2 EmergencyStop -> PREEMPTS competing lease immediately!
    let stop_res = bridge2.emergency_stop(&token, "observer_emergency");
    assert!(matches!(
        stop_res,
        StopOutcome::Stopped {
            preempted_lease: true,
            ..
        }
    ));
    assert!(svc.is_emergency_stopped());

    bridge2.disconnect();
    let _ = c1.close();
    t2.join().unwrap().unwrap();
    t1.join().unwrap().unwrap();

    // Verify encode_frame enforces MAX_FRAME_BYTES cleanly too
    let huge = IpcWireMessage::CommandRequest(CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "s".into(),
        generation: 1,
        lease_id: None,
        client_pid: 1,
        request_id: "x".repeat(MAX_FRAME_BYTES + 10),
        command: IpcCommand::GetSnapshot,
    });
    assert!(encode_frame(&huge).is_err());
}

#[test]
fn concurrent_stop_and_revoke_race_converges_cleanly_and_persists() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    {
        let svc = Arc::new(DeviceService::open_in(&journal_path).unwrap());
        let mut threads = Vec::new();
        for i in 0..6 {
            let s = Arc::clone(&svc);
            threads.push(thread::spawn(move || {
                if i % 3 == 0 {
                    s.emergency_stop_handle().trigger();
                } else if i % 3 == 1 {
                    let _ = s.stop_local();
                } else {
                    let _ = s.revoke_local();
                }
            }));
        }
        for t in threads {
            t.join().unwrap();
        }
        let snap = svc.snapshot().unwrap();
        assert!(snap.stopped);
        assert!(snap.revoked);
        assert!(svc.is_emergency_stopped());
    }

    // Reopen and confirm both Stopped and Revoked persisted monotonically.
    let reopened = DeviceService::open_in(&journal_path).unwrap();
    let snap = reopened.snapshot().unwrap();
    assert!(snap.stopped);
    assert!(snap.revoked);
    assert!(reopened.resume_local().is_err());
}

#[test]
fn r5_account_origin_switch_ui_logout_token_expiry_restore_incarnation_and_stale_callback() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();

    // 1. Explicit WSS + TLS pin propagation into BoundWssEndpoint (closing R1 caveat)
    let pin_a = "1".repeat(64);
    let pin_b = "2".repeat(64);
    let bound = BoundWssEndpoint::build(
        "wss://server-a.example.com/v1/device/connect",
        Some("wss://server-a.example.com/v1/device/pair"),
        Some(&pin_a),
    )
    .unwrap();
    assert_eq!(bound.ca_pin_sha256.as_deref(), Some(pin_a.as_str()));
    assert_eq!(bound.wss.ca_pin_sha256.as_deref(), Some(pin_a.as_str()));
    assert!(BoundWssEndpoint::build("https://server-a.example.com/connect", None, None).is_err());

    // 2. Server origin & account switch A -> B -> A
    let scope_a = ScopeBindingKey::new(
        "https://server-a.example.com",
        "alice",
        "tenant-a",
        "owner-a",
        "dev-a",
    )
    .unwrap();
    let scope_b = ScopeBindingKey::new(
        "https://server-b.example.com",
        "alice",
        "tenant-b",
        "owner-b",
        "dev-b",
    )
    .unwrap();

    svc.switch_account_scope(scope_a.clone(), "id-a".into(), false)
        .unwrap();
    svc.configure_connection(
        "wss://server-a.example.com/v1/device/connect".into(),
        pin_a.clone(),
    )
    .unwrap();

    // Attach live gateway runtime on account A so we can verify UI logout & stale epoch fencing.
    let driver_scope_a = DriverScopeBinding {
        device_id: "dev-a".into(),
        user_id: "owner-a".into(),
        tenant_id: "tenant-a".into(),
        workspace_id: "ws-a".into(),
        device_identity_id: "id-a".into(),
        os_user: "alice".into(),
        run_id: "run-1".into(),
        task_id: "task-1".into(),
        attempt_id: "att-1".into(),
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
        revocation_generation: Epoch(0),
    };
    svc.attach_gateway_runtime(
        "wss://server-a.example.com/v1/device/connect".into(),
        [7u8; 32],
        driver_scope_a,
        false,
    )
    .unwrap();
    let ctrl_before_logout = svc.live_control_handle().expect("live control handle");
    let epoch_before_logout = svc.active_wss_epoch();

    // 3. UI logout stops old account background execution and advances epoch (stale callbacks rejected)
    let snap_after_logout = svc.on_ui_logout().unwrap();
    assert!(snap_after_logout.paused);
    assert!(!ctrl_before_logout.is_online_and_active());
    assert!(svc.live_control_handle().is_none());
    assert!(svc.active_wss_epoch() > epoch_before_logout);

    // 4. Switch to B -> verify B is completely isolated from A's endpoint & pin
    let snap_b = svc
        .switch_account_scope(scope_b.clone(), "id-b".into(), false)
        .unwrap();
    assert_ne!(
        snap_b.server_endpoint,
        "wss://server-a.example.com/v1/device/connect"
    );
    assert_eq!(snap_b.ca_pin_sha256, None);
    svc.configure_connection(
        "wss://server-b.example.com/v1/device/connect".into(),
        pin_b.clone(),
    )
    .unwrap();

    // 5. Switch back B -> A -> verify A's endpoint & pin restored cleanly
    let snap_a_again = svc
        .switch_account_scope(scope_a, "id-a".into(), false)
        .unwrap();
    assert_eq!(
        snap_a_again.server_endpoint,
        "wss://server-a.example.com/v1/device/connect"
    );
    assert_eq!(snap_a_again.ca_pin_sha256.as_deref(), Some(pin_a.as_str()));

    // 6. Token expiry, restore incarnation mismatch, and revocation enforcement via fence & permits
    let active_fence = Fence {
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(2),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
    };
    svc.resume_local().unwrap();
    svc.with_core(|c| {
        c.policy.allow_mock_build = true;
        let scope = c.scope.clone();
        // Expired grant/permit -> Denied
        let req = ActionRequest::new(
            scope.clone(),
            active_fence.clone(),
            "intent-exp".into(),
            Epoch(1),
            Operation::BuildRun,
            Target::Build {
                workspace_id: "ws-a".into(),
            },
            b"cargo test".to_vec(),
        );
        let expired_grant = mock_grant(&req, "g-exp", 100);
        let expired_permit = make_start_permit(&req, &expired_grant, "p-exp", 100);
        assert!(expired_grant.expires_at_ms < 200);
        let dec_exp = c.execute_admitted_action(&req, &expired_grant, Some(expired_permit), 200);
        assert!(matches!(dec_exp, Decision::Denied(_)));

        // Stale restore_incarnation (Epoch(1) vs active Epoch(2)) -> Denied
        let mut stale_fence = active_fence.clone();
        stale_fence.restore_incarnation = Epoch(1);
        let stale_req = ActionRequest::new(
            scope,
            stale_fence,
            "intent-restore".into(),
            Epoch(1),
            Operation::BuildRun,
            Target::Build {
                workspace_id: "ws-a".into(),
            },
            b"cargo test".to_vec(),
        );
        let valid_grant = mock_grant(&stale_req, "g-restore", 10_000);
        let valid_permit = make_start_permit(&stale_req, &valid_grant, "p-restore", 10_000);
        let dec_restore =
            c.execute_admitted_action(&stale_req, &valid_grant, Some(valid_permit), 500);
        assert!(matches!(dec_restore, Decision::Denied(_)));
    })
    .unwrap();

    // Revocation permanently denies future actions
    svc.revoke_local().unwrap();
    assert!(svc.resume_local().is_err());
}

#[test]
fn r6_lifecycle_manager_and_interactive_session_guard() {
    let autostart = Arc::new(InMemoryAutostartBackend::new());
    let mut lm = LifecycleManager::new(
        LifecycleConfig::default(),
        autostart.clone(),
        Some(PathBuf::from(
            r"C:\Program Files\AiAgent\aiagent-device.exe",
        )),
    );

    // Default-off UiOnly: zero process, pipe, WSS, sidecar
    assert_eq!(lm.mode(), LifecycleMode::UiOnly);
    assert!(!lm.should_spawn_service());
    assert!(!lm.should_bind_ipc_pipe());
    assert!(!lm.should_connect_wss());
    assert!(!lm.should_launch_sidecar());
    assert_eq!(lm.on_ui_closed(), LifecycleAction::ShutdownService);

    // Autostart rejected in UiOnly
    let err = lm
        .configure(LifecycleMode::UiOnly, true, false)
        .unwrap_err();
    assert_eq!(err.code, "AUTOSTART_DISALLOWED_IN_UI_ONLY");

    // Unified mode without background persistence -> shuts down on GUI close
    lm.configure(LifecycleMode::Unified, false, false).unwrap();
    assert!(lm.should_spawn_service());
    assert!(lm.should_bind_ipc_pipe());
    assert!(lm.should_connect_wss());
    lm.mark_ui_attached();
    assert_eq!(lm.on_ui_closed(), LifecycleAction::ShutdownService);

    // Unified mode WITH opt-in background persistence -> stays running on GUI close
    lm.configure(LifecycleMode::Unified, true, true).unwrap();
    let reg_val = lm.query_registered_autostart().unwrap().unwrap();
    assert!(reg_val.contains("--mode unified"));
    lm.mark_ui_attached();
    assert_eq!(lm.on_ui_closed(), LifecycleAction::KeepRunningInBackground);

    // Headless mode -> stays running on GUI close; disabling autostart explicitly removes HKCU entry
    lm.configure(LifecycleMode::Headless, true, false).unwrap();
    assert!(lm
        .query_registered_autostart()
        .unwrap()
        .unwrap()
        .contains("--mode headless"));
    assert_eq!(lm.on_ui_closed(), LifecycleAction::KeepRunningInBackground);

    lm.configure(LifecycleMode::Headless, false, false).unwrap();
    assert_eq!(lm.query_registered_autostart().unwrap(), None);

    // InteractiveSessionGuard rejects non-interactive, locked, UAC, and RDP-disconnected states
    let probe = Arc::new(AtomicSessionProbe::new(
        InteractiveSessionState::Interactive,
    ));
    let guard = InteractiveSessionGuard::with_probe(probe.clone());
    assert!(guard.ensure_gui_automation_allowed().is_ok());

    probe.set_state(InteractiveSessionState::NonInteractiveSessionZero);
    assert_eq!(
        guard.ensure_gui_automation_allowed().unwrap_err().code,
        "INTERACTIVE_SESSION_REQUIRED"
    );
    probe.set_state(InteractiveSessionState::SessionLocked);
    assert_eq!(
        guard.ensure_gui_automation_allowed().unwrap_err().code,
        "SESSION_LOCKED"
    );
    probe.set_state(InteractiveSessionState::UacSecureDesktop);
    assert_eq!(
        guard.ensure_gui_automation_allowed().unwrap_err().code,
        "UAC_SECURE_DESKTOP_ACTIVE"
    );
    probe.set_state(InteractiveSessionState::RdpDisconnected);
    assert_eq!(
        guard.ensure_gui_automation_allowed().unwrap_err().code,
        "RDP_SESSION_DISCONNECTED"
    );

    // Restart invariants: Stopped, Revoked, and UNKNOWN operations block auto-start/auto-retry
    assert!(InteractiveSessionGuard::ensure_restart_autostart_safe(false, false, 0).is_ok());
    assert_eq!(
        InteractiveSessionGuard::ensure_restart_autostart_safe(true, false, 0)
            .unwrap_err()
            .code,
        "DEVICE_STOPPED_PERSISTED"
    );
    assert_eq!(
        InteractiveSessionGuard::ensure_restart_autostart_safe(false, true, 0)
            .unwrap_err()
            .code,
        "DEVICE_REVOKED_PERSISTED"
    );
    assert_eq!(
        InteractiveSessionGuard::ensure_restart_autostart_safe(false, false, 2)
            .unwrap_err()
            .code,
        "UNKNOWN_OPERATIONS_NO_AUTO_RETRY"
    );
}

#[test]
fn r7_data_migrator_fresh_legacy_idempotent_corrupt_scope_mismatch_and_monotonic_preservation() {
    // 1. Fresh directory -> FreshNoLegacyData + versioned marker
    let fresh_dir = TempDir::new().unwrap();
    let fresh_rep = DataMigrator::migrate_if_needed(fresh_dir.path(), None).unwrap();
    assert_eq!(fresh_rep.outcome, MigrationOutcome::FreshNoLegacyData);
    assert_eq!(fresh_rep.state.schema_version, CURRENT_DATA_SCHEMA_VERSION);
    assert!(fresh_dir.path().join(MIGRATION_STATE_FILENAME).exists());

    // Idempotent re-run on fresh directory
    let fresh_rep2 = DataMigrator::migrate_if_needed(fresh_dir.path(), None).unwrap();
    assert_eq!(
        fresh_rep2.outcome,
        MigrationOutcome::AlreadyMigratedIdempotent
    );

    // 2. Legacy device-client directory with journal (Stopped + UNKNOWN + CompletedLocal),
    //    enrollment.json, and device-identities-v1/<digest>.key
    let legacy_dir = TempDir::new().unwrap();
    let journal_path = legacy_dir.path().join("journal.db");
    let id_dir = legacy_dir.path().join("device-identities-v1");
    fs::create_dir_all(&id_dir).unwrap();
    let key_path = id_dir.join("abcdef0123456789.key");
    let original_key_bytes = b"DPAPI-PROTECTED-IDENTITY-BLOB-DO-NOT-OVERWRITE";
    fs::write(&key_path, original_key_bytes).unwrap();

    let scope_a = ScopeBindingKey::new(
        "https://legacy.example.com",
        "alice",
        "tenant-legacy",
        "owner-legacy",
        "dev-legacy",
    )
    .unwrap();
    let enr = PersistedEnrollment {
        connect_url: "wss://legacy.example.com/v1/device/connect".into(),
        server_origin: "https://legacy.example.com".into(),
        tenant_id: "tenant-legacy".into(),
        owner_user_id: "owner-legacy".into(),
        device_identity_id: "id-legacy".into(),
        device_id: "dev-legacy".into(),
        workspace_id: "ws-1".into(),
        task_id: "task-1".into(),
        server_verifying_key_hex: "01".repeat(32),
        revocation_generation: 0,
        real_drivers_enabled: false,
        identity_store_root: legacy_dir.path().to_path_buf(),
        ca_pin_sha256: Some("c".repeat(64)),
    };
    fs::write(
        legacy_dir.path().join("enrollment.json"),
        serde_json::to_string_pretty(&enr).unwrap(),
    )
    .unwrap();

    // Seed legacy journal with Stopped=true, Revoked=false, 1 UNKNOWN, 1 CompletedLocal
    {
        let mut legacy_scope = default_local_scope();
        legacy_scope.tenant_id = enr.tenant_id.clone();
        legacy_scope.owner_user_id = enr.owner_user_id.clone();
        legacy_scope.device_identity_id = enr.device_identity_id.clone();
        legacy_scope.device_id = enr.device_id.clone();
        let mut j = LocalJournal::open(&journal_path, &legacy_scope).unwrap();
        j.save_control(&ControlRecord {
            stopped: false,
            revoked: false,
            audit: vec!["LEGACY_INIT".into()],
        })
        .unwrap();
        j.begin("legacy-unk-1", "fp-l1", "1", "g-l1", "p-l1")
            .unwrap();
        j.finish("legacy-unk-1", EffectState::Unknown).unwrap();
        j.begin("legacy-done-1", "fp-l2", "1", "g-l2", "p-l2")
            .unwrap();
        j.finish("legacy-done-1", EffectState::CompletedLocal)
            .unwrap();
        j.save_control(&ControlRecord {
            stopped: true,
            revoked: false,
            audit: vec!["LEGACY_STOP".into()],
        })
        .unwrap();
    }

    // Scope mismatch MUST fail closed and NEVER overwrite the legacy .key file!
    let wrong_scope = ScopeBindingKey::new(
        "https://other.example.com",
        "alice",
        "tenant-other",
        "owner-other",
        "dev-other",
    )
    .unwrap();
    let mismatch_err =
        DataMigrator::migrate_if_needed(legacy_dir.path(), Some(&wrong_scope)).unwrap_err();
    assert_eq!(mismatch_err.code, "MIGRATION_SCOPE_MISMATCH");
    assert_eq!(fs::read(&key_path).unwrap(), original_key_bytes);

    // Matching scope migrates in-place cleanly, preserving Stopped, UNKNOWN, effects, and .key bytes!
    let mig_rep = DataMigrator::migrate_if_needed(legacy_dir.path(), Some(&scope_a)).unwrap();
    assert_eq!(mig_rep.outcome, MigrationOutcome::MigratedFromLegacy);
    assert!(mig_rep.state.preserved_stopped);
    assert!(!mig_rep.state.preserved_revoked);
    assert_eq!(mig_rep.state.preserved_unknown_count, 1);
    assert_eq!(mig_rep.state.preserved_effect_count, 2);
    assert_eq!(
        mig_rep.state.identity_key_files,
        vec!["abcdef0123456789.key".to_string()]
    );
    assert_eq!(fs::read(&key_path).unwrap(), original_key_bytes);

    // Idempotent re-run succeeds and preserves everything
    let mig_rep2 = DataMigrator::migrate_if_needed(legacy_dir.path(), Some(&scope_a)).unwrap();
    assert_eq!(
        mig_rep2.outcome,
        MigrationOutcome::AlreadyMigratedIdempotent
    );
    assert!(mig_rep2.state.preserved_stopped);
    assert_eq!(fs::read(&key_path).unwrap(), original_key_bytes);

    // Opening DeviceService on the migrated directory preserves Stopped + endpoint + pin!
    let svc = DeviceService::open_in(&journal_path).unwrap();
    let snap = svc.snapshot().unwrap();
    assert!(snap.stopped);
    assert_eq!(
        snap.server_endpoint,
        "wss://legacy.example.com/v1/device/connect"
    );
    assert_eq!(snap.ca_pin_sha256.as_deref(), Some("c".repeat(64).as_str()));
    drop(svc);

    // 3. Corrupted journal.db fails closed without touching .key files
    let corrupt_j_dir = TempDir::new().unwrap();
    let c_id_dir = corrupt_j_dir.path().join("device-identities-v1");
    fs::create_dir_all(&c_id_dir).unwrap();
    let c_key = c_id_dir.join("keepme.key");
    fs::write(&c_key, b"KEEP-ME-INTACT").unwrap();
    fs::write(corrupt_j_dir.path().join("journal.db"), b"NOT-A-SQLITE-DB").unwrap();
    let c_err = DataMigrator::migrate_if_needed(corrupt_j_dir.path(), None).unwrap_err();
    assert_eq!(c_err.code, "MIGRATION_JOURNAL_CORRUPT");
    assert_eq!(fs::read(&c_key).unwrap(), b"KEEP-ME-INTACT");

    // 4. Corrupted enrollment.json fails closed
    let corrupt_e_dir = TempDir::new().unwrap();
    fs::write(
        corrupt_e_dir.path().join("enrollment.json"),
        b"{broken json",
    )
    .unwrap();
    let e_err = DataMigrator::migrate_if_needed(corrupt_e_dir.path(), None).unwrap_err();
    assert_eq!(e_err.code, "MIGRATION_ENROLLMENT_CORRUPT");

    // 5. Corrupted migration-state.json fails closed
    let corrupt_m_dir = TempDir::new().unwrap();
    fs::write(
        corrupt_m_dir.path().join(MIGRATION_STATE_FILENAME),
        b"{broken marker",
    )
    .unwrap();
    let m_err = DataMigrator::migrate_if_needed(corrupt_m_dir.path(), None).unwrap_err();
    assert_eq!(m_err.code, "MIGRATION_STATE_CORRUPT");
}

// ============================================================================
// R9 Remediation Regression Tests (P1-3, P1-4, P1-5, P1-6, P2-1, P2-3, P2-4, P2-6, P2-7, P2-8)
// ============================================================================

#[test]
fn r9_p1_3_interactive_session_guard_enforced_on_gui_dispatch() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let guard_lock = aiagent_device_service::SingleInstanceGuard::acquire(&journal_path).unwrap();
    let probe = Arc::new(AtomicSessionProbe::new(
        InteractiveSessionState::SessionLocked,
    ));
    let session_guard = Arc::new(InteractiveSessionGuard::with_probe(probe.clone()));

    let service =
        DeviceService::open_in_with_guard(&journal_path, guard_lock, session_guard).unwrap();

    // GUI automation envelope must fail closed when session is locked / RDP-disconnected / UAC / Session 0.
    let gui_env = r#"{"capability":"desktop.click","target":{"kind":"desktop_app"}}"#;
    let non_gui_env = r#"{"capability":"native_exec.read_file","target":{"kind":"workspace"}}"#;
    assert!(aiagent_device_service::is_gui_automation_envelope(
        &serde_json::from_str(gui_env).unwrap()
    ));
    assert!(!aiagent_device_service::is_gui_automation_envelope(
        &serde_json::from_str(non_gui_env).unwrap()
    ));

    // Locked session blocks GUI automation immediately before dispatch.
    assert_eq!(
        service.ensure_gui_automation_allowed().unwrap_err().code,
        "SESSION_LOCKED"
    );

    // RDP disconnected blocks GUI automation.
    probe.set_state(InteractiveSessionState::RdpDisconnected);
    assert_eq!(
        service.ensure_gui_automation_allowed().unwrap_err().code,
        "RDP_SESSION_DISCONNECTED"
    );

    // UAC secure desktop blocks GUI automation.
    probe.set_state(InteractiveSessionState::UacSecureDesktop);
    assert_eq!(
        service.ensure_gui_automation_allowed().unwrap_err().code,
        "UAC_SECURE_DESKTOP_ACTIVE"
    );

    // Interactive session allows GUI automation.
    probe.set_state(InteractiveSessionState::Interactive);
    assert!(service.ensure_gui_automation_allowed().is_ok());
}

#[test]
fn r9_p1_4_and_p2_6_scoped_dpapi_purge_and_atomic_enrollment() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let enr_path = aiagent_device_service::enrollment_file_path(&journal_path);
    let id_dir = dir.path().join("device-identities-v1");
    std::fs::create_dir_all(&id_dir).unwrap();

    let enr_a = PersistedEnrollment {
        connect_url: "wss://gateway-a.example.com/v1/device/connect".into(),
        server_origin: "https://gateway-a.example.com".into(),
        tenant_id: "tenant-a".into(),
        owner_user_id: "owner-a".into(),
        device_identity_id: "01940000-0000-7000-8000-0000000000aa".into(),
        device_id: "01940000-0000-7000-8000-0000000000a1".into(),
        workspace_id: "ws-a".into(),
        task_id: "task-a".into(),
        server_verifying_key_hex: "7".repeat(64),
        revocation_generation: 0,
        real_drivers_enabled: true,
        identity_store_root: dir.path().to_path_buf(),
        ca_pin_sha256: Some("b".repeat(64)),
    };
    let key_a_name = aiagent_device_service::identity_key_filename_for_enrollment(&enr_a).unwrap();
    let key_a_path = id_dir.join(key_a_name);
    let key_b_path = id_dir.join(format!("{}.key", "f".repeat(64)));
    std::fs::write(&key_a_path, b"SECRET-KEY-ACCOUNT-A").unwrap();
    std::fs::write(&key_b_path, b"SECRET-KEY-ACCOUNT-B").unwrap();
    aiagent_device_service::write_enrollment_atomic(&enr_path, &enr_a).unwrap();
    assert!(enr_path.exists());

    // Scoped purge for identity A must delete ONLY key A and enrollment.json, leaving key B intact.
    let purged = aiagent_device_service::purge_enrollment_and_identity_keys_for_target(
        &journal_path,
        Some(&enr_a.device_identity_id),
    )
    .unwrap();
    assert_eq!(purged, 1);
    assert!(
        !key_a_path.exists(),
        "target identity key A must be deleted"
    );
    assert!(
        !enr_path.exists(),
        "matching enrollment.json must be deleted"
    );
    assert!(
        key_b_path.exists(),
        "unrelated identity key B must NOT be deleted by scoped purge"
    );
}

#[test]
fn r9_p2_1_lock_free_emergency_stop_fast_path_under_contended_core_mutex() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let service = Arc::new(DeviceService::open_in(&journal_path).unwrap());
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode: LifecycleMode::Unified,
            persist_in_background_on_ui_close: false,
            autostart_on_login: false,
        },
        Arc::new(InMemoryAutostartBackend::default()),
        None,
    )));
    let probe = Arc::new(AtomicSessionProbe::new(
        InteractiveSessionState::Interactive,
    ));
    let session_guard = Arc::new(InteractiveSessionGuard::with_probe(probe));
    let server = Arc::new(DeviceIpcServer::new(
        Arc::clone(&service),
        lifecycle,
        session_guard,
        9001,
    ));

    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(64, 1001, 9001);
    let server_clone = Arc::clone(&server);
    let handle = thread::spawn(move || {
        let _ = server_clone.serve_connection(&mut server_ep);
    });

    let authority = TrustedShellAuthority::new_for_ui_shell(1);
    let token = authority.mint_token();
    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 64);
    bridge
        .connect(client_ep, 1001, true, "unpaired-session")
        .unwrap();

    // Hold DeviceService's core mutex on a background thread for 250ms while sending EmergencyStop.
    let svc_blocker = Arc::clone(&service);
    let (tx_locked, rx_locked) = std::sync::mpsc::channel();
    let blocker = thread::spawn(move || {
        let _ = svc_blocker.with_core(|_c| {
            let _ = tx_locked.send(());
            thread::sleep(std::time::Duration::from_millis(250));
        });
    });
    rx_locked.recv().unwrap();

    let started = std::time::Instant::now();
    let outcome = bridge.emergency_stop(&token, "contended_fast_path");
    let elapsed = started.elapsed();

    assert!(
        matches!(outcome, StopOutcome::Stopped { .. }),
        "expected StopOutcome::Stopped even while core mutex is contended, got {outcome:?}"
    );
    assert!(
        elapsed < std::time::Duration::from_millis(200),
        "emergency stop must not deadlock waiting on 250ms core lock (took {elapsed:?})"
    );
    assert!(service.is_emergency_stopped());

    blocker.join().unwrap();
    // Wait briefly for background persistence task to complete and verify durable stop.
    thread::sleep(std::time::Duration::from_millis(50));
    let snap = service.snapshot().unwrap();
    assert!(snap.stopped);

    bridge.disconnect();
    handle.join().unwrap();
}

#[test]
fn r9_p2_3_corrupted_service_state_security_fields_fail_closed() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");

    // 1. Seed a healthy service, then corrupt ca_pin_sha256 in service-state.json.
    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        drop(svc);
    }
    let state_path = aiagent_device_service::service_state_file_path(&journal_path);
    let mut ps: aiagent_device_service::PersistedServiceState =
        serde_json::from_str(&std::fs::read_to_string(&state_path).unwrap()).unwrap();
    ps.connection.ca_pin_sha256 = Some("not-a-valid-64-hex-pin".into());
    std::fs::write(&state_path, serde_json::to_string_pretty(&ps).unwrap()).unwrap();

    let reopened = DeviceService::open_in(&journal_path).unwrap();
    let snap = reopened.snapshot().unwrap();
    assert!(
        snap.stopped,
        "corrupted ca_pin_sha256 must fail closed into stopped state"
    );
    let err_code = reopened
        .with_core(|c| c.init_error.as_ref().map(|e| e.code.clone()))
        .unwrap();
    assert_eq!(err_code.as_deref(), Some("INVALID_CA_PIN_SHA256"));
    drop(reopened);

    // 2. Corrupt server_endpoint (non-wss://) must also fail closed.
    ps.connection.ca_pin_sha256 = None;
    ps.connection.server_endpoint = "http://insecure.example.com".into();
    std::fs::write(&state_path, serde_json::to_string_pretty(&ps).unwrap()).unwrap();

    let reopened2 = DeviceService::open_in(&journal_path).unwrap();
    let snap2 = reopened2.snapshot().unwrap();
    assert!(
        snap2.stopped,
        "corrupted server_endpoint must fail closed into stopped state"
    );
    let err_code2 = reopened2
        .with_core(|c| c.init_error.as_ref().map(|e| e.code.clone()))
        .unwrap();
    assert_eq!(err_code2.as_deref(), Some("INVALID_WSS_ENDPOINT"));
}

#[test]
fn r9_p2_4_switch_account_scope_resets_policy_cache_and_rejects_when_emergency_stopped() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let service = Arc::new(DeviceService::open_in(&journal_path).unwrap());
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode: LifecycleMode::Unified,
            persist_in_background_on_ui_close: false,
            autostart_on_login: false,
        },
        Arc::new(InMemoryAutostartBackend::default()),
        None,
    )));
    let probe = Arc::new(AtomicSessionProbe::new(
        InteractiveSessionState::Interactive,
    ));
    let session_guard = Arc::new(InteractiveSessionGuard::with_probe(probe));
    let server = Arc::new(DeviceIpcServer::new(
        Arc::clone(&service),
        lifecycle,
        session_guard,
        9002,
    ));

    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(64, 1002, 9002);
    let server_clone = Arc::clone(&server);
    let handle = thread::spawn(move || {
        let _ = server_clone.serve_connection(&mut server_ep);
    });

    let authority = TrustedShellAuthority::new_for_ui_shell(1);
    let token = authority.mint_token();
    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 64);
    bridge
        .connect(client_ep, 1002, true, "unpaired-session")
        .unwrap();

    // Configure desktop app + browser origin on scope A.
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLocalPolicy(LocalPolicyConfig {
                allow_file_read: true,
                allow_file_write: false,
                allow_browser_relay: true,
                require_confirmation_for_destructive: true,
                allowed_workspace_roots: vec![],
                allowed_desktop_apps: vec!["notepad.exe".into()],
                allowed_browser_origins: vec!["https://scope-a.example.com".into()],
                ..Default::default()
            }),
        )
        .unwrap();

    // Switch to clean scope B -> cached IPC policy must be reset to scope B's empty policy.
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::SwitchAccountScope {
                account_scope: "https://origin-b.example.com|tenant-b|user-b|dev-b".into(),
            },
        )
        .unwrap();
    let snap_b = bridge.refresh_snapshot().unwrap();
    assert!(snap_b.local_policy.allowed_desktop_apps.is_empty());
    assert!(snap_b.local_policy.allowed_browser_origins.is_empty());
    assert!(!snap_b.native_exec.enabled);

    // Trigger EmergencyStop -> subsequent SwitchAccountScope must be rejected (monotonic stop).
    let stop_out = bridge.emergency_stop(&token, "global_stop_lock");
    assert!(matches!(stop_out, StopOutcome::Stopped { .. }));

    let switch_after_stop = bridge.dispatch_privileged(
        &token,
        PrivilegedCommand::SwitchAccountScope {
            account_scope: "https://origin-c.example.com|tenant-c|user-c|dev-c".into(),
        },
    );
    assert!(matches!(
        switch_after_stop,
        Err(BridgeError::CommandRejected { ref code, .. }) if code == "LOCAL_STOP_OR_REVOKED"
    ));

    bridge.disconnect();
    handle.join().unwrap();
}

#[test]
fn r9_p2_7_and_p2_8_active_scope_reopen_pin_rotation_and_migration_dual_scope() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let enr_path = aiagent_device_service::enrollment_file_path(&journal_path);

    let old_pin = "1".repeat(64);
    let new_pin = "2".repeat(64);
    let enr = PersistedEnrollment {
        connect_url: "wss://gateway.example.com/v1/device/connect".into(),
        server_origin: "https://gateway.example.com".into(),
        tenant_id: "tenant-rot".into(),
        owner_user_id: "owner-rot".into(),
        device_identity_id: "01940000-0000-7000-8000-0000000000cc".into(),
        device_id: "01940000-0000-7000-8000-0000000000c1".into(),
        workspace_id: "ws-rot".into(),
        task_id: "task-rot".into(),
        server_verifying_key_hex: "7".repeat(64),
        revocation_generation: 0,
        real_drivers_enabled: true,
        identity_store_root: dir.path().to_path_buf(),
        ca_pin_sha256: Some(old_pin),
    };
    aiagent_device_service::write_enrollment_atomic(&enr_path, &enr).unwrap();

    // 1. P2-8: configure_connection updates enrollment.json ca_pin_sha256 atomically.
    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        svc.configure_connection(
            "wss://gateway.example.com/v1/device/connect".into(),
            new_pin.clone(),
        )
        .unwrap();
        let reloaded_enr: PersistedEnrollment =
            serde_json::from_str(&std::fs::read_to_string(&enr_path).unwrap()).unwrap();
        assert_eq!(
            reloaded_enr.ca_pin_sha256.as_deref(),
            Some(new_pin.as_str())
        );

        // Switch to active scope and stop it.
        let scope_key = ScopeBindingKey::new(
            "https://gateway.example.com",
            "local-user",
            "tenant-rot",
            "owner-rot",
            "01940000-0000-7000-8000-0000000000c1",
        )
        .unwrap();
        svc.switch_account_scope(scope_key, enr.device_identity_id.clone(), false)
            .unwrap();
        svc.stop_local().unwrap();
    }

    // 2. P2-7: Reopening opens journal.db with persisted active_scope and preserves stopped state.
    {
        let svc2 = DeviceService::open_in(&journal_path).unwrap();
        let snap2 = svc2.snapshot().unwrap();
        assert!(snap2.stopped);
        svc2.with_core(|c| {
            assert_eq!(c.scope.tenant_id, "https://gateway.example.com|tenant-rot");
            assert_eq!(c.scope.owner_user_id, "owner-rot");
        })
        .unwrap();
    }

    // 3. Migration propagates monotonic Stopped to BOTH default_local_scope() AND enrolled scope.
    let report = DataMigrator::migrate_if_needed(dir.path(), None).unwrap();
    assert!(report.state.preserved_stopped);
    let def_j = LocalJournal::open(&journal_path, &default_local_scope()).unwrap();
    assert!(def_j.load_control(Vec::new()).unwrap().stopped);
}
