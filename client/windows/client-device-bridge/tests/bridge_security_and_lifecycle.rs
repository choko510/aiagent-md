use std::thread;
use std::time::Duration;

use aiagent_device_ipc::{
    accept_handshake, AuditLogEntry, CommandAck, CommandResponse, CommandResult,
    DeviceConnectionState, DeviceStatusSnapshot, InMemoryEndpoint, IpcCommand, IpcEvent,
    IpcEventEnvelope, IpcTransport, IpcWireMessage, LeaseManager, LifecycleMode, LocalPolicyConfig,
    NativeExecConfig, PairingState, ReconcileAction, RedactedString, IPC_PROTOCOL_VERSION,
};
use client_device_bridge::{
    parse_untrusted_query, AgentLaunchMode, BridgeError, DeviceBridge, PrivilegedCommand,
    StopOutcome, TrustedShellAuthority, UntrustedReadOnlyQuery,
};

fn spawn_test_server(
    mut server_ep: InMemoryEndpoint,
    max_commands: usize,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut leases = LeaseManager::default();
        let mut snapshot = DeviceStatusSnapshot {
            device_id: Some("dev-win-01".to_string()),
            account_scope: "acct-1".to_string(),
            connection_state: DeviceConnectionState::Connected,
            pairing_state: PairingState::Paired,
            lifecycle_mode: LifecycleMode::Unified,
            snapshot_seq: 1,
            updated_at_epoch_ms: 1_000,
            ..DeviceStatusSnapshot::default()
        };

        let hello = match server_ep.recv_message().unwrap() {
            IpcWireMessage::HandshakeHello(h) => h,
            other => panic!("expected HandshakeHello, got {other:?}"),
        };
        let peer_pid = server_ep.peer_pid().unwrap();
        let (ack, mut fence) =
            accept_handshake(&hello, peer_pid, 8000, &mut leases, snapshot.clone(), 1_000).unwrap();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();

        for i in 0..max_commands {
            let msg = match server_ep.recv_message() {
                Ok(m) => m,
                Err(_) => break,
            };
            let req = match msg {
                IpcWireMessage::CommandRequest(r) => r,
                other => panic!("expected CommandRequest, got {other:?}"),
            };
            let now = 2_000 + (i as u64) * 100;
            fence.validate_and_advance(&req, peer_pid).unwrap();
            let preempted = leases.authorize_command(&req, now).unwrap();

            let ack = match req.command {
                IpcCommand::GetSnapshot => {
                    snapshot.snapshot_seq += 1;
                    CommandAck::Snapshot(Box::new(snapshot.clone()))
                }
                IpcCommand::Ping { client_epoch_ms } => CommandAck::Pong {
                    client_epoch_ms,
                    server_epoch_ms: now,
                },
                IpcCommand::EmergencyStop { .. } => {
                    snapshot.connection_state = DeviceConnectionState::Stopped;
                    CommandAck::Stopped {
                        stopped_at_epoch_ms: now,
                        preempted_lease: preempted,
                    }
                }
                IpcCommand::StartPairing { .. } => CommandAck::PairingStarted {
                    pairing_id: "pair-42".to_string(),
                    expires_at_epoch_ms: now + 60_000,
                    verification_code: Some("842-913".to_string()),
                },
                IpcCommand::ConfigureLocalPolicy(cfg) => {
                    snapshot.local_policy = cfg;
                    CommandAck::Accepted {
                        message: "policy updated".to_string(),
                    }
                }
                IpcCommand::ConfigureNativeExec(cfg) => {
                    snapshot.native_exec = cfg;
                    CommandAck::Accepted {
                        message: "native exec updated".to_string(),
                    }
                }
                IpcCommand::ConfigureLifecycle {
                    mode,
                    autostart_on_login,
                    persist_in_background_on_ui_close,
                    tray_enabled,
                } => {
                    snapshot.lifecycle_mode = mode;
                    snapshot.autostart_on_login = autostart_on_login;
                    snapshot.keep_in_tray_on_close = persist_in_background_on_ui_close;
                    snapshot.tray_enabled = tray_enabled;
                    CommandAck::Accepted {
                        message: "lifecycle updated".to_string(),
                    }
                }
                IpcCommand::UiClosing { keep_in_tray, .. } => CommandAck::Accepted {
                    message: format!("ui_closing keep_in_tray={keep_in_tray}"),
                },
                IpcCommand::ShutdownService { reason } => CommandAck::Accepted {
                    message: format!("shutdown_service reason={reason}"),
                },
                _ => CommandAck::Accepted {
                    message: "ok".to_string(),
                },
            };

            server_ep
                .send_message(&IpcWireMessage::CommandResponse(CommandResponse {
                    protocol_version: IPC_PROTOCOL_VERSION,
                    session_id: req.session_id,
                    generation: req.generation,
                    request_id: req.request_id,
                    result: CommandResult::Ok(ack),
                }))
                .unwrap();
        }
    })
}

#[test]
fn default_launch_mode_is_ui_only_and_refuses_ipc_connection() {
    assert_eq!(AgentLaunchMode::default(), AgentLaunchMode::UiOnly);
    assert!(!AgentLaunchMode::UiOnly.should_spawn_local_agent());
    assert!(!AgentLaunchMode::UiOnly.should_connect_ipc());
    assert!(AgentLaunchMode::Unified.should_spawn_local_agent());
    assert!(AgentLaunchMode::Unified.should_connect_ipc());
    assert!(AgentLaunchMode::Headless.should_spawn_local_agent());
    assert!(AgentLaunchMode::Headless.should_connect_ipc());

    let (client_ep, _server_ep) = InMemoryEndpoint::pair(8, 100, 200);
    let mut bridge = DeviceBridge::<InMemoryEndpoint>::new_ui_only();
    assert_eq!(bridge.launch_mode(), AgentLaunchMode::UiOnly);
    assert!(!bridge.is_connected());

    let err = bridge
        .connect(client_ep, 100, true, "acct-1")
        .expect_err("UiOnly mode must never connect IPC");
    assert!(matches!(err, BridgeError::UiOnlyMode));
    assert!(!bridge.is_connected());
}

#[test]
fn offline_stop_vs_unreachable_stop_vs_reachable_stop() {
    let authority = TrustedShellAuthority::new_for_ui_shell(1);
    let token = authority.mint_token();

    // 1. Offline Stop (UiOnly mode — local agent never spawned)
    let mut ui_only_bridge = DeviceBridge::<InMemoryEndpoint>::new_ui_only();
    assert_eq!(
        ui_only_bridge.emergency_stop(&token, "user clicked stop"),
        StopOutcome::OfflineNotRunning
    );

    // 2. Unreachable Stop (Unified mode, never connected) -> NEVER StopOutcome::Stopped
    let mut disconnected_bridge =
        DeviceBridge::<InMemoryEndpoint>::new(AgentLaunchMode::Unified, 16);
    let outcome = disconnected_bridge.emergency_stop(&token, "user clicked stop");
    assert!(
        matches!(outcome, StopOutcome::Unreachable { .. }),
        "disconnected bridge must return Unreachable, got {outcome:?}"
    );

    // 3. Unreachable Stop (Unified mode, server drops pipe before replying) -> NEVER StopOutcome::Stopped
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(8, 300, 400);
    let drop_server = thread::spawn(move || {
        let mut leases = LeaseManager::default();
        let hello = match server_ep.recv_message().unwrap() {
            IpcWireMessage::HandshakeHello(h) => h,
            _ => panic!("expected hello"),
        };
        let (ack, _) = accept_handshake(
            &hello,
            300,
            400,
            &mut leases,
            DeviceStatusSnapshot::default(),
            1_000,
        )
        .unwrap();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();
        // Receive EmergencyStop then crash/close without acknowledging
        let _ = server_ep.recv_message();
        let _ = server_ep.close();
    });
    let mut broken_bridge = DeviceBridge::new(AgentLaunchMode::Unified, 16);
    broken_bridge
        .connect(client_ep, 300, true, "acct-1")
        .unwrap();
    let crash_outcome = broken_bridge.emergency_stop(&token, "emergency");
    assert!(
        matches!(crash_outcome, StopOutcome::Unreachable { .. }),
        "closed pipe during EmergencyStop must return Unreachable, got {crash_outcome:?}"
    );
    assert!(!broken_bridge.is_connected());
    drop_server.join().unwrap();

    // 4. Unreachable Stop (Unified mode, server hangs/times out) -> NEVER StopOutcome::Stopped
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(8, 301, 401);
    let client_ep = client_ep.with_read_timeout(Duration::from_millis(40));
    let slow_server = thread::spawn(move || {
        let mut leases = LeaseManager::default();
        let hello = match server_ep.recv_message().unwrap() {
            IpcWireMessage::HandshakeHello(h) => h,
            _ => panic!("expected hello"),
        };
        let (ack, _) = accept_handshake(
            &hello,
            301,
            401,
            &mut leases,
            DeviceStatusSnapshot::default(),
            1_000,
        )
        .unwrap();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();
        let _ = server_ep.recv_message();
        thread::sleep(Duration::from_millis(120));
    });
    let mut timeout_bridge = DeviceBridge::new(AgentLaunchMode::Unified, 16);
    timeout_bridge
        .connect(client_ep, 301, true, "acct-1")
        .unwrap();
    let timeout_outcome = timeout_bridge.emergency_stop(&token, "emergency");
    assert!(
        matches!(timeout_outcome, StopOutcome::Unreachable { .. }),
        "timed-out EmergencyStop must return Unreachable, got {timeout_outcome:?}"
    );
    slow_server.join().unwrap();

    // 5. Reachable Stop (server explicitly acknowledges CommandAck::Stopped)
    let (client_ep, server_ep) = InMemoryEndpoint::pair(8, 302, 8000);
    let ok_server = spawn_test_server(server_ep, 1);
    let mut live_bridge = DeviceBridge::new(AgentLaunchMode::Unified, 16);
    live_bridge.connect(client_ep, 302, true, "acct-1").unwrap();
    let ok_outcome = live_bridge.emergency_stop(&token, "confirmed stop");
    assert!(matches!(
        ok_outcome,
        StopOutcome::Stopped {
            stopped_at_epoch_ms: 2_000,
            preempted_lease: false
        }
    ));
    ok_server.join().unwrap();
}

#[test]
fn trusted_shell_token_isolates_privileged_commands_from_untrusted_payloads() {
    let authority = TrustedShellAuthority::new_for_ui_shell(42);
    let token = authority.mint_token();
    assert_eq!(token.shell_instance_id(), 42);
    assert_eq!(format!("{token:?}"), "TrustedShellToken([SEALED])");

    // Untrusted extension / customization / LLM JSON payloads CANNOT forge TrustedShellToken
    // or invoke privileged commands.
    let forged_payloads = [
        r#"{"command":"emergency_stop","args":{"reason":"forged"},"trusted_shell_token":42}"#,
        r#"{"query":"emergency_stop","reason":"forged"}"#,
        r#"{"query":"revoke","reason":"forged"}"#,
        r#"{"query":"unpair"}"#,
        r#"{"query":"configure_local_policy","allow_file_write":true}"#,
        r#"{"query":"get_cached_snapshot","trusted_shell_token":1}"#,
    ];
    for payload in forged_payloads {
        let res = parse_untrusted_query(payload);
        assert!(
            matches!(res, Err(BridgeError::UntrustedCallerAttempt { .. })),
            "untrusted payload must be rejected: {payload}"
        );
    }

    // Legitimate read-only queries succeed
    assert_eq!(
        parse_untrusted_query(r#"{"query":"get_cached_snapshot"}"#).unwrap(),
        UntrustedReadOnlyQuery::GetCachedSnapshot
    );
    assert_eq!(
        parse_untrusted_query(r#"{"query":"get_launch_mode"}"#).unwrap(),
        UntrustedReadOnlyQuery::GetLaunchMode
    );

    // Trusted UI shell with sealed token can dispatch privileged commands end-to-end
    let (client_ep, server_ep) = InMemoryEndpoint::pair(16, 500, 8000);
    let server = spawn_test_server(server_ep, 8);
    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 16);
    let snap = bridge.connect(client_ep, 500, true, "acct-1").unwrap();
    assert_eq!(snap.device_id.as_deref(), Some("dev-win-01"));

    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLocalPolicy(LocalPolicyConfig {
                allow_file_read: true,
                allow_file_write: true,
                allow_browser_relay: false,
                require_confirmation_for_destructive: true,
                allowed_workspace_roots: vec!["D:\\proj".to_string()],
                allowed_desktop_apps: vec!["code.exe".to_string()],
                allowed_browser_origins: vec!["https://spaces.example.invalid".to_string()],
                allow_screen_capture_opt_in: true,
                allow_desktop_input_opt_in: false,
            }),
        )
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureNativeExec(NativeExecConfig {
                enabled: true,
                max_concurrent_jobs: 2,
                timeout_secs: 45,
                allowlisted_profiles: vec!["lint".to_string()],
                workspace_id: Some("ws-main".to_string()),
                workspace_root: Some("D:\\proj".to_string()),
                allowed_operations: vec!["read_file".to_string(), "search".to_string()],
                cache_enabled: true,
                cache_max_entries: 2048,
                cache_max_bytes: 128 * 1024 * 1024,
                watch_filesystem: true,
                max_output_bytes: 512 * 1024,
                encoding_mode: "utf8".to_string(),
            }),
        )
        .unwrap();
    let pairing_ack = bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::StartPairingScoped {
                gateway_url: "wss://gw.example.invalid".to_string(),
                account_scope: "acct-1".to_string(),
                bootstrap_token: Some("boot-tok".to_string()),
                tenant_id: Some("tenant-1".to_string()),
                owner_user_id: Some("user-1".to_string()),
                server_origin: Some("https://gw.example.invalid".to_string()),
            },
        )
        .unwrap();
    assert!(matches!(
        pairing_ack,
        CommandAck::PairingStarted {
            ref verification_code,
            ..
        } if verification_code.as_deref() == Some("842-913")
    ));
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::CompletePairing {
                pairing_id: "pair-42".to_string(),
                confirmation_code: RedactedString::new("123456"),
            },
        )
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ReconcileUnknown {
                op_id: "op-1".to_string(),
                action: ReconcileAction::AbortAndQuarantine,
            },
        )
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ConfigureLifecycleExtended {
                mode: AgentLaunchMode::Unified,
                autostart_on_login: false,
                persist_in_background_on_ui_close: true,
                tray_enabled: true,
            },
        )
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::UiClosing {
                ui_instance_id: "ui-42".to_string(),
                keep_in_tray: false,
            },
        )
        .unwrap();
    bridge
        .dispatch_privileged(
            &token,
            PrivilegedCommand::ShutdownService {
                reason: "test_shutdown".to_string(),
            },
        )
        .unwrap();

    server.join().unwrap();
}

#[test]
fn non_blocking_event_queue_detects_event_gap_and_resyncs_on_refresh() {
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(16, 600, 700);

    let server = thread::spawn(move || {
        let mut leases = LeaseManager::default();
        let hello = match server_ep.recv_message().unwrap() {
            IpcWireMessage::HandshakeHello(h) => h,
            _ => panic!("expected hello"),
        };
        let (ack, mut fence) = accept_handshake(
            &hello,
            600,
            700,
            &mut leases,
            DeviceStatusSnapshot::default(),
            1_000,
        )
        .unwrap();
        let session_id = ack.session_id.clone();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();

        // Push 5 audit events into a client queue of capacity 2 to force an event gap
        for seq in 1..=5 {
            server_ep
                .send_message(&IpcWireMessage::EventPush(IpcEventEnvelope {
                    session_id: session_id.clone(),
                    seq,
                    event: IpcEvent::AuditLogAppended(AuditLogEntry {
                        entry_id: format!("a-{seq}"),
                        timestamp_epoch_ms: 1_000 + seq,
                        action: "ping".to_string(),
                        outcome: "ok".to_string(),
                        actor: "svc".to_string(),
                        detail: String::new(),
                    }),
                }))
                .unwrap();
        }

        // Wait for GetSnapshot resync
        let req = match server_ep.recv_message().unwrap() {
            IpcWireMessage::CommandRequest(r) => r,
            _ => panic!("expected GetSnapshot"),
        };
        fence.validate_and_advance(&req, 600).unwrap();
        let fresh = DeviceStatusSnapshot {
            snapshot_seq: 99,
            ..DeviceStatusSnapshot::default()
        };
        server_ep
            .send_message(&IpcWireMessage::CommandResponse(CommandResponse {
                protocol_version: IPC_PROTOCOL_VERSION,
                session_id: req.session_id,
                generation: req.generation,
                request_id: req.request_id,
                result: CommandResult::Ok(CommandAck::Snapshot(Box::new(fresh))),
            }))
            .unwrap();
    });

    let mut bridge = DeviceBridge::new(AgentLaunchMode::Unified, 2);
    bridge.connect(client_ep, 600, true, "acct-1").unwrap();

    // Give server a moment to push the 5 events into the in-memory channel
    thread::sleep(Duration::from_millis(20));

    let events = bridge.poll_ui_events(10).unwrap();
    assert!(
        events.iter().any(
            |e| matches!(e, IpcEvent::EventGap(g) if g.requires_resync && g.dropped_count >= 3)
        ),
        "expected EventGapNotification on overflow, got {events:?}"
    );
    assert!(bridge.requires_resync());

    // Refreshing snapshot clears requires_resync
    let snap = bridge.refresh_snapshot().unwrap();
    assert_eq!(snap.snapshot_seq, 99);
    assert!(!bridge.requires_resync());
    assert_eq!(bridge.cached_snapshot().unwrap().snapshot_seq, 99);

    server.join().unwrap();
}

#[test]
fn lifecycle_mode_compatibility_allows_headless_attach_and_rejects_mismatches() {
    use client_device_bridge::{is_lifecycle_mode_compatible, LifecycleMode};

    assert!(is_lifecycle_mode_compatible(
        LifecycleMode::Unified,
        LifecycleMode::Unified
    ));
    assert!(is_lifecycle_mode_compatible(
        LifecycleMode::Headless,
        LifecycleMode::Headless
    ));
    // Unified UI attaching to an existing Headless daemon is explicitly allowed by contract.
    assert!(is_lifecycle_mode_compatible(
        LifecycleMode::Unified,
        LifecycleMode::Headless
    ));
    // Any other mismatch must fail closed with StartupErrorKind::LifecycleMismatch.
    assert!(!is_lifecycle_mode_compatible(
        LifecycleMode::Unified,
        LifecycleMode::UiOnly
    ));
    assert!(!is_lifecycle_mode_compatible(
        LifecycleMode::Headless,
        LifecycleMode::UiOnly
    ));
    assert!(!is_lifecycle_mode_compatible(
        LifecycleMode::Headless,
        LifecycleMode::Unified
    ));
    assert!(!is_lifecycle_mode_compatible(
        LifecycleMode::UiOnly,
        LifecycleMode::Unified
    ));
}
