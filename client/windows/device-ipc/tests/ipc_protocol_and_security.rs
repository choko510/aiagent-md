use std::io::Cursor;
use std::thread;
use std::time::Duration;

use aiagent_device_ipc::{
    accept_handshake, decode_frame, derive_scoped_pipe_name, encode_frame, generate_random_id_with,
    read_frame, validate_handshake_hello, verify_handshake_ack, write_frame, AuditLogEntry,
    BoundedEventBuffer, CancelToken, CommandAck, CommandRequest, CommandResponse, CommandResult,
    DeviceConnectionState, DeviceStatusSnapshot, HandshakeHello, InMemoryEndpoint,
    IpcClientSession, IpcCommand, IpcError, IpcEvent, IpcEventEnvelope, IpcTransport,
    IpcWireMessage, LeaseManager, LifecycleMode, LocalPolicyConfig, NativeExecConfig, PairingState,
    PendingUnknownOp, ReconcileAction, RedactedString, SecretNonce, SessionFence,
    FRAME_HEADER_BYTES, IPC_PROTOCOL_VERSION, MAX_FRAME_BYTES,
};

fn sample_snapshot() -> DeviceStatusSnapshot {
    DeviceStatusSnapshot {
        device_id: Some("dev-01".to_string()),
        account_scope: "acct-primary".to_string(),
        connection_state: DeviceConnectionState::Connected,
        pairing_state: PairingState::Paired,
        lifecycle_mode: LifecycleMode::Unified,
        gateway_endpoint: Some("wss://gateway.example.invalid/v1".to_string()),
        local_policy: LocalPolicyConfig {
            allow_file_read: true,
            allow_file_write: false,
            allow_browser_relay: true,
            require_confirmation_for_destructive: true,
            allowed_workspace_roots: vec!["C:\\Users\\demo\\workspace".to_string()],
            allowed_desktop_apps: vec!["notepad.exe".to_string()],
            allowed_browser_origins: vec!["https://docs.example.com".to_string()],
            ..LocalPolicyConfig::default()
        },
        native_exec: NativeExecConfig {
            enabled: true,
            max_concurrent_jobs: 2,
            timeout_secs: 30,
            allowlisted_profiles: vec!["safe-build".to_string()],
            ..NativeExecConfig::default()
        },
        active_lease: None,
        pending_unknown_ops: vec![PendingUnknownOp {
            op_id: "op-99".to_string(),
            description: "interrupted patch".to_string(),
            detected_at_epoch_ms: 1_700_000_000_000,
            reconcilable: true,
        }],
        recent_audit_entries: vec![AuditLogEntry {
            entry_id: "aud-1".to_string(),
            timestamp_epoch_ms: 1_700_000_000_001,
            action: "connect_gateway".to_string(),
            outcome: "ok".to_string(),
            actor: "trusted_ui_shell".to_string(),
            detail: "connected".to_string(),
        }],
        snapshot_seq: 42,
        updated_at_epoch_ms: 1_700_000_000_002,
        ..DeviceStatusSnapshot::default()
    }
}

#[test]
fn frame_codec_accepts_exact_max_limit_and_rejects_limit_plus_one() {
    // Construct a JSON string whose serialized byte length is EXACTLY MAX_FRAME_BYTES.
    // A JSON string `"..."` adds 2 bytes for quotes.
    let exact_str = "a".repeat(MAX_FRAME_BYTES - 2);
    let encoded = encode_frame(&exact_str).expect("exact MAX_FRAME_BYTES payload must succeed");
    assert_eq!(encoded.len(), FRAME_HEADER_BYTES + MAX_FRAME_BYTES);

    let (decoded, consumed): (String, usize) =
        decode_frame(&encoded).expect("exact MAX_FRAME_BYTES frame must decode");
    assert_eq!(decoded.len(), exact_str.len());
    assert_eq!(consumed, encoded.len());

    // Stream read_frame / write_frame at exact limit.
    let mut buf = Vec::new();
    write_frame(&mut buf, &exact_str).expect("write_frame at exact limit must succeed");
    let mut cursor = Cursor::new(buf);
    let stream_decoded: String =
        read_frame(&mut cursor).expect("read_frame at exact limit must succeed");
    assert_eq!(stream_decoded.len(), exact_str.len());

    // Limit + 1 must fail closed on encode.
    let over_str = "a".repeat(MAX_FRAME_BYTES - 1);
    let err = encode_frame(&over_str).expect_err("MAX_FRAME_BYTES + 1 must be rejected on encode");
    assert!(matches!(
        err,
        IpcError::FrameTooLarge {
            len,
            max
        } if len == MAX_FRAME_BYTES + 1 && max == MAX_FRAME_BYTES
    ));

    // Limit + 1 length header must fail closed on decode and read_frame without allocating huge memory.
    let mut oversized_header = Vec::new();
    oversized_header.extend_from_slice(&((MAX_FRAME_BYTES as u32) + 1).to_le_bytes());
    oversized_header.extend_from_slice(b"{}");
    assert!(matches!(
        decode_frame::<serde_json::Value>(&oversized_header),
        Err(IpcError::FrameTooLarge { .. })
    ));
    let mut huge_header = Cursor::new(u32::MAX.to_le_bytes().to_vec());
    assert!(matches!(
        read_frame::<_, serde_json::Value>(&mut huge_header),
        Err(IpcError::FrameTooLarge { .. })
    ));
}

#[test]
fn frame_codec_rejects_zero_length_truncated_invalid_utf8_and_malformed_json() {
    // Zero-length frame
    let zero = 0u32.to_le_bytes();
    assert!(matches!(
        decode_frame::<IpcWireMessage>(&zero),
        Err(IpcError::ZeroLengthFrame)
    ));
    assert!(matches!(
        read_frame::<_, IpcWireMessage>(&mut Cursor::new(zero.to_vec())),
        Err(IpcError::ZeroLengthFrame)
    ));

    // Truncated header
    assert!(matches!(
        decode_frame::<IpcWireMessage>(&[1, 2]),
        Err(IpcError::TruncatedFrame {
            expected: 4,
            actual: 2
        })
    ));

    // Truncated body
    let mut trunc = Vec::new();
    trunc.extend_from_slice(&10u32.to_le_bytes());
    trunc.extend_from_slice(b"{\"a\":");
    assert!(matches!(
        decode_frame::<IpcWireMessage>(&trunc),
        Err(IpcError::TruncatedFrame {
            expected: 14,
            actual: 9
        })
    ));
    assert!(matches!(
        read_frame::<_, IpcWireMessage>(&mut Cursor::new(trunc)),
        Err(IpcError::TruncatedFrame {
            expected: 10,
            actual: 5
        })
    ));

    // Invalid UTF-8
    let mut bad_utf8 = Vec::new();
    bad_utf8.extend_from_slice(&3u32.to_le_bytes());
    bad_utf8.extend_from_slice(&[0xff, 0xfe, 0xfd]);
    assert!(matches!(
        decode_frame::<IpcWireMessage>(&bad_utf8),
        Err(IpcError::InvalidUtf8(_))
    ));

    // Malformed JSON
    let mut bad_json = Vec::new();
    bad_json.extend_from_slice(&5u32.to_le_bytes());
    bad_json.extend_from_slice(b"{bad}");
    assert!(matches!(
        decode_frame::<IpcWireMessage>(&bad_json),
        Err(IpcError::MalformedJson(_))
    ));
}

#[test]
fn protocol_rejects_disallowed_arbitrary_exec_mcp_cdp_and_key_export_commands() {
    let disallowed_payloads = [
        r#"{"command":"exec_shell","args":{"cmd":"powershell -enc ..."}}"#,
        r#"{"command":"run_command","args":{"argv":["cmd","/c","whoami"]}}"#,
        r#"{"command":"raw_mcp","args":{"method":"tools/call"}}"#,
        r#"{"command":"raw_cdp","args":{"method":"Runtime.evaluate"}}"#,
        r#"{"command":"export_private_key","args":{"format":"pem"}}"#,
        r#"{"command":"get_snapshot","unexpected_field":true}"#,
    ];

    for payload in disallowed_payloads {
        let parsed: Result<IpcCommand, _> = serde_json::from_str(payload);
        assert!(
            parsed.is_err(),
            "disallowed command payload must be rejected: {payload}"
        );
    }
}

#[test]
fn csprng_fails_closed_on_rng_error_and_all_zero_output() {
    let err = SecretNonce::generate_with(|_| Err("entropy source unavailable".to_string()))
        .expect_err("RNG error must fail closed");
    assert!(matches!(err, IpcError::RngFailure(_)));

    let zero_err = SecretNonce::generate_with(|buf| {
        buf.fill(0);
        Ok(())
    })
    .expect_err("all-zero nonce must fail closed");
    assert!(matches!(zero_err, IpcError::RngFailure(_)));

    let id_err = generate_random_id_with("sess", |_| Err("rng offline".to_string()))
        .expect_err("ID RNG error must fail closed");
    assert!(matches!(id_err, IpcError::RngFailure(_)));
}

#[test]
fn sensitive_secrets_nonces_and_pairing_codes_are_redacted_in_debug_and_display() {
    let nonce = SecretNonce::from_bytes([0xab; 32]).unwrap();
    let secret_code = RedactedString::new("SUPER-SECRET-PAIRING-998877");
    let digest = RedactedString::new("deadbeefcafebabe1234567890abcdef");

    let hello = HandshakeHello {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 1234,
        client_nonce: nonce.clone(),
        request_controller_lease: true,
        account_scope: "acct-1".to_string(),
    };
    let cmd = IpcCommand::CompletePairing {
        pairing_id: "pair-1".to_string(),
        confirmation_code: secret_code.clone(),
    };

    let debug_outputs = [
        format!("{nonce:?}"),
        format!("{nonce}"),
        format!("{secret_code:?}"),
        format!("{secret_code}"),
        format!("{digest:?}"),
        format!("{hello:?}"),
        format!("{cmd:?}"),
    ];

    for out in &debug_outputs {
        assert!(!out.contains("abababab"), "nonce leaked in: {out}");
        assert!(
            !out.contains("SUPER-SECRET-PAIRING-998877"),
            "pairing code leaked in: {out}"
        );
        assert!(!out.contains("deadbeefcafebabe"), "digest leaked in: {out}");
        assert!(
            out.contains("REDACTED"),
            "expected REDACTED marker in: {out}"
        );
    }
}

#[test]
fn handshake_restores_snapshot_and_enforces_version_pid_and_challenge_binding() {
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(16, 4001, 9001);
    let initial_snap = sample_snapshot();
    let expected_snap = initial_snap.clone();

    let server_handle = thread::spawn(move || {
        let mut leases = LeaseManager::default();
        let msg = server_ep.recv_message().unwrap();
        let hello = match msg {
            IpcWireMessage::HandshakeHello(h) => h,
            other => panic!("unexpected msg: {other:?}"),
        };
        let peer_pid = server_ep.peer_pid().unwrap();
        let (ack, mut fence) =
            accept_handshake(&hello, peer_pid, 9001, &mut leases, initial_snap, 10_000).unwrap();
        server_ep
            .send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))
            .unwrap();

        // Handle a Ping command
        let req = match server_ep.recv_message().unwrap() {
            IpcWireMessage::CommandRequest(r) => r,
            other => panic!("unexpected msg: {other:?}"),
        };
        fence.validate_and_advance(&req, peer_pid).unwrap();
        leases.authorize_command(&req, 10_500).unwrap();
        server_ep
            .send_message(&IpcWireMessage::CommandResponse(CommandResponse {
                protocol_version: IPC_PROTOCOL_VERSION,
                session_id: req.session_id,
                generation: req.generation,
                request_id: req.request_id,
                result: CommandResult::Ok(CommandAck::Pong {
                    client_epoch_ms: 10_500,
                    server_epoch_ms: 10_501,
                }),
            }))
            .unwrap();
    });

    let mut session = IpcClientSession::connect(client_ep, 4001, true, "acct-primary", 16)
        .expect("handshake should succeed");
    assert_eq!(
        session.latest_snapshot().snapshot_seq,
        expected_snap.snapshot_seq
    );
    assert_eq!(session.latest_snapshot().device_id, expected_snap.device_id);
    assert!(session.lease().is_some());
    assert_eq!(session.server_pid(), 9001);

    let resp = session
        .send_command(
            "req-1",
            IpcCommand::Ping {
                client_epoch_ms: 10_500,
            },
        )
        .unwrap();
    assert!(matches!(
        resp.result,
        CommandResult::Ok(CommandAck::Pong {
            client_epoch_ms: 10_500,
            server_epoch_ms: 10_501
        })
    ));
    server_handle.join().unwrap();
}

#[test]
fn version_mismatch_and_tampered_handshake_ack_are_rejected() {
    let bad_hello = HandshakeHello {
        protocol_version: IPC_PROTOCOL_VERSION + 1,
        client_pid: 100,
        client_nonce: SecretNonce::generate().unwrap(),
        request_controller_lease: true,
        account_scope: "acct".to_string(),
    };
    assert!(matches!(
        validate_handshake_hello(&bad_hello, 100),
        Err(IpcError::VersionMismatch {
            client: 2,
            server: 1
        })
    ));

    // Spoofed PID in handshake
    let spoofed_pid_hello = HandshakeHello {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 999,
        client_nonce: SecretNonce::generate().unwrap(),
        request_controller_lease: true,
        account_scope: "acct".to_string(),
    };
    assert!(matches!(
        validate_handshake_hello(&spoofed_pid_hello, 100),
        Err(IpcError::UnauthorizedPeer { .. })
    ));

    // Tampered challenge digest in HandshakeAck
    let valid_hello = HandshakeHello {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 100,
        client_nonce: SecretNonce::generate().unwrap(),
        request_controller_lease: true,
        account_scope: "acct".to_string(),
    };
    let mut leases = LeaseManager::default();
    let (mut ack, _) = accept_handshake(
        &valid_hello,
        100,
        200,
        &mut leases,
        sample_snapshot(),
        1_000,
    )
    .unwrap();
    ack.challenge_digest = RedactedString::new("00000000000000000000000000000000");
    assert!(matches!(
        verify_handshake_ack(&valid_hello, &ack, 200),
        Err(IpcError::HandshakeFailed(_))
    ));

    // Server version mismatch in HandshakeAck
    let (mut ack_ver, _) = accept_handshake(
        &valid_hello,
        100,
        200,
        &mut leases,
        sample_snapshot(),
        1_000,
    )
    .unwrap();
    ack_ver.protocol_version = 99;
    assert!(matches!(
        verify_handshake_ack(&valid_hello, &ack_ver, 200),
        Err(IpcError::VersionMismatch {
            client: 1,
            server: 99
        })
    ));
}

#[test]
fn session_fence_rejects_replay_stale_generation_wrong_session_and_wrong_owner() {
    let mut fence = SessionFence::new("sess-alpha".to_string(), 500, 0);

    let make_req = |session_id: &str, gen: u64, pid: u32| CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: session_id.to_string(),
        generation: gen,
        lease_id: None,
        client_pid: pid,
        request_id: format!("r-{gen}"),
        command: IpcCommand::GetSnapshot,
    };

    // Generation 0 rejected
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-alpha", 0, 500), 500),
        Err(IpcError::StaleGeneration {
            expected_min: 1,
            actual: 0
        })
    ));

    // Generation 1 accepted
    fence
        .validate_and_advance(&make_req("sess-alpha", 1, 500), 500)
        .unwrap();
    // Generation 2 accepted
    fence
        .validate_and_advance(&make_req("sess-alpha", 2, 500), 500)
        .unwrap();

    // Replay of generation 2 rejected
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-alpha", 2, 500), 500),
        Err(IpcError::ReplayDetected { generation: 2 })
    ));

    // Stale generation 1 rejected
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-alpha", 1, 500), 500),
        Err(IpcError::StaleGeneration {
            expected_min: 3,
            actual: 1
        })
    ));

    // Wrong session rejected
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-beta", 3, 500), 500),
        Err(IpcError::SessionMismatch { .. })
    ));

    // Wrong owner PID rejected
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-alpha", 3, 501), 500),
        Err(IpcError::UnauthorizedPeer { .. })
    ));
    assert!(matches!(
        fence.validate_and_advance(&make_req("sess-alpha", 3, 500), 501),
        Err(IpcError::UnauthorizedPeer { .. })
    ));
}

#[test]
fn single_controller_lease_enforces_exclusivity_expiry_and_emergency_stop_preemption() {
    let mut mgr = LeaseManager::new(5_000);
    let lease_a = mgr.acquire("sess-a", 1001, 1_000).unwrap();

    // Competing writer rejected while lease A is active
    assert!(matches!(
        mgr.acquire("sess-b", 1002, 2_000),
        Err(IpcError::LeaseContention {
            current_owner_pid: 1001,
            requester_pid: 1002
        })
    ));

    // Competing writer cannot execute mutating commands
    let competing_pause = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "sess-b".to_string(),
        generation: 1,
        lease_id: Some(lease_a.lease_id.clone()),
        client_pid: 1002,
        request_id: "r1".to_string(),
        command: IpcCommand::Pause { reason: None },
    };
    assert!(matches!(
        mgr.authorize_command(&competing_pause, 2_500),
        Err(IpcError::LeaseOwnerMismatch {
            expected_pid: 1001,
            actual_pid: 1002
        })
    ));

    // Competing reader CAN still execute read-only GetSnapshot
    let competing_read = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "sess-b".to_string(),
        generation: 2,
        lease_id: None,
        client_pid: 1002,
        request_id: "r2".to_string(),
        command: IpcCommand::GetSnapshot,
    };
    assert!(!mgr.authorize_command(&competing_read, 2_600).unwrap());

    // Competing writer CAN preempt active lease via EmergencyStop
    let competing_estop = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "sess-b".to_string(),
        generation: 3,
        lease_id: None,
        client_pid: 1002,
        request_id: "r3".to_string(),
        command: IpcCommand::EmergencyStop {
            reason: "operator emergency".to_string(),
        },
    };
    assert!(mgr.authorize_command(&competing_estop, 2_700).unwrap());

    // Original owner A's lease was preempted and now fails closed
    let owner_a_mut = CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "sess-a".to_string(),
        generation: 4,
        lease_id: Some(lease_a.lease_id),
        client_pid: 1001,
        request_id: "r4".to_string(),
        command: IpcCommand::Resume,
    };
    assert!(matches!(
        mgr.authorize_command(&owner_a_mut, 2_800),
        Err(IpcError::LeaseExpired { .. })
    ));

    // Acquire fresh lease and verify natural TTL expiry allows takeover
    let _lease_c = mgr.acquire("sess-c", 1003, 3_000).unwrap();
    let lease_d = mgr.acquire("sess-d", 1004, 8_001).unwrap();
    assert_eq!(lease_d.owner_pid, 1004);
}

#[test]
fn scoped_pipe_name_is_deterministic_and_rejects_session_zero_or_empty_sid() {
    let p1 = derive_scoped_pipe_name("S-1-5-21-1000-2000-3000-1001", 1).unwrap();
    let p2 = derive_scoped_pipe_name("S-1-5-21-1000-2000-3000-1001", 1).unwrap();
    let p_diff_session = derive_scoped_pipe_name("S-1-5-21-1000-2000-3000-1001", 2).unwrap();
    let p_diff_sid = derive_scoped_pipe_name("S-1-5-21-1000-2000-3000-1002", 1).unwrap();

    assert_eq!(p1, p2);
    assert!(p1.starts_with(r"\\.\pipe\aiagent-device-v1-"));
    assert_ne!(p1, p_diff_session);
    assert_ne!(p1, p_diff_sid);

    assert!(matches!(
        derive_scoped_pipe_name("", 1),
        Err(IpcError::InvalidScope(_))
    ));
    assert!(matches!(
        derive_scoped_pipe_name("S-1-5-21-1000-2000-3000-1001", 0),
        Err(IpcError::UnauthorizedPeer { .. })
    ));
}

#[test]
fn backpressure_event_gap_coalescing_and_cancellation() {
    // 1. Backpressure on bounded InMemoryEndpoint
    let (mut client, _server) = InMemoryEndpoint::pair(2, 10, 20);
    let ping = IpcWireMessage::CommandRequest(CommandRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id: "s".to_string(),
        generation: 1,
        lease_id: None,
        client_pid: 10,
        request_id: "1".to_string(),
        command: IpcCommand::Ping { client_epoch_ms: 1 },
    });
    client.send_message(&ping).unwrap();
    client.send_message(&ping).unwrap();
    assert!(matches!(
        client.send_message(&ping),
        Err(IpcError::BackpressureExceeded { capacity: 2 })
    ));

    // 2. BoundedEventBuffer coalesces SnapshotUpdated without creating an event gap
    let mut buf = BoundedEventBuffer::new(2);
    for seq in 1..=5 {
        let mut snap = sample_snapshot();
        snap.snapshot_seq = seq;
        buf.push(IpcEventEnvelope {
            session_id: "s".to_string(),
            seq,
            event: IpcEvent::SnapshotUpdated(Box::new(snap)),
        });
    }
    assert_eq!(buf.coalesced_snapshots(), 4);
    assert_eq!(buf.dropped_count(), 0);
    let drained = buf.drain(10);
    assert_eq!(drained.len(), 1);
    assert!(matches!(
        &drained[0].event,
        IpcEvent::SnapshotUpdated(s) if s.snapshot_seq == 5
    ));

    // 3. Overflow on non-coalescable AuditLogAppended triggers EventGapNotification
    let mut audit_buf = BoundedEventBuffer::new(2);
    for seq in 1..=4 {
        audit_buf.push(IpcEventEnvelope {
            session_id: "s".to_string(),
            seq,
            event: IpcEvent::AuditLogAppended(AuditLogEntry {
                entry_id: format!("e-{seq}"),
                timestamp_epoch_ms: seq,
                action: "pause".to_string(),
                outcome: "ok".to_string(),
                actor: "ui".to_string(),
                detail: String::new(),
            }),
        });
    }
    let drained = audit_buf.drain(10);
    assert!(matches!(
        &drained[0].event,
        IpcEvent::EventGap(gap) if gap.dropped_count == 2 && gap.requires_resync
    ));
    assert_eq!(drained.len(), 3); // 1 EventGap + 2 retained AuditLogAppended

    // 4. Cancellation wakes blocked receiver immediately
    let token = CancelToken::new();
    let (mut rx_client, _tx_server) = InMemoryEndpoint::pair(4, 10, 20);
    rx_client = rx_client.with_cancel_token(token.clone());
    let wake_copy = rx_client.clone();
    let cancel_thread = thread::spawn(move || {
        thread::sleep(Duration::from_millis(20));
        token.cancel();
        wake_copy.wake();
    });
    assert!(matches!(
        rx_client.recv_raw_frame(),
        Err(IpcError::Cancelled)
    ));
    cancel_thread.join().unwrap();
}

#[test]
fn property_monotonic_generations_and_randomized_frame_roundtrips() {
    // Deterministic xorshift64 property test (128 iterations)
    let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
    let mut next_u64 = || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed
    };

    let mut fence = SessionFence::new("sess-prop".to_string(), 777, 0);
    let mut current_gen = 0u64;

    for i in 0..128u64 {
        let step = (next_u64() % 5) + 1;
        current_gen += step;
        let payload_len = (next_u64() % 2048) as usize;
        let detail = "x".repeat(payload_len);
        let req = CommandRequest {
            protocol_version: IPC_PROTOCOL_VERSION,
            session_id: "sess-prop".to_string(),
            generation: current_gen,
            lease_id: None,
            client_pid: 777,
            request_id: format!("prop-{i}"),
            command: IpcCommand::ReconcileUnknown {
                op_id: detail,
                action: ReconcileAction::MarkFailed,
            },
        };

        let wire = IpcWireMessage::CommandRequest(req.clone());
        let frame = encode_frame(&wire).unwrap();
        let (decoded, consumed): (IpcWireMessage, usize) = decode_frame(&frame).unwrap();
        assert_eq!(consumed, frame.len());
        assert_eq!(decoded, wire);

        fence.validate_and_advance(&req, 777).unwrap();

        // Any generation <= current_gen must be rejected
        let replay = CommandRequest {
            generation: current_gen,
            ..req.clone()
        };
        assert!(matches!(
            fence.validate_and_advance(&replay, 777),
            Err(IpcError::ReplayDetected { .. })
        ));
        let stale = CommandRequest {
            generation: current_gen - 1,
            ..req
        };
        assert!(matches!(
            fence.validate_and_advance(&stale, 777),
            Err(IpcError::StaleGeneration { .. })
        ));
    }
}

#[cfg(not(target_os = "windows"))]
#[test]
fn non_windows_named_pipe_entrypoints_fail_closed_with_unsupported_platform() {
    use aiagent_device_ipc::{NamedPipeClient, NamedPipeServer};

    assert!(matches!(
        NamedPipeServer::bind_current_user(),
        Err(IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC"))
    ));
    assert!(matches!(
        NamedPipeClient::connect_current_user(),
        Err(IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC"))
    ));
}

#[test]
fn estop_frame_codec_and_pipe_name_contract() {
    use aiagent_device_ipc::{
        decode_estop_frame, encode_estop_frame, estop_pipe_name_for_sid, EmergencyStopAck,
        EmergencyStopRequest, IpcIdentityBinding, RuntimeLifecycleState, MAX_ESTOP_FRAME_BYTES,
    };

    let pipe_a = estop_pipe_name_for_sid("S-1-5-21-100-200-300-1001");
    let pipe_b = estop_pipe_name_for_sid("S-1-5-21-100-200-300-1002");
    assert!(pipe_a.starts_with(r"\\.\pipe\aiagent-device-estop-v1-"));
    assert_ne!(pipe_a, pipe_b);

    let req = EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 4242,
        request_id: "estop-1".to_string(),
        reason: "user_clicked_stop".to_string(),
    };
    let encoded = encode_estop_frame(&req).expect("valid estop request must encode");
    let (decoded, consumed): (EmergencyStopRequest, usize) =
        decode_estop_frame(&encoded).expect("valid estop request must decode");
    assert_eq!(decoded, req);
    assert_eq!(consumed, encoded.len());

    let ack = EmergencyStopAck {
        protocol_version: IPC_PROTOCOL_VERSION,
        request_id: "estop-1".to_string(),
        stopped_at_epoch_ms: 1_700_000_000_000,
        control_persisted: true,
        server_pid: 9999,
    };
    let encoded_ack = encode_estop_frame(&ack).expect("valid estop ack must encode");
    let (decoded_ack, _): (EmergencyStopAck, usize) =
        decode_estop_frame(&encoded_ack).expect("valid estop ack must decode");
    assert_eq!(decoded_ack, ack);

    let oversized = EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 4242,
        request_id: "estop-big".to_string(),
        reason: "x".repeat(MAX_ESTOP_FRAME_BYTES + 1),
    };
    assert!(matches!(
        encode_estop_frame(&oversized),
        Err(IpcError::FrameTooLarge { max, .. }) if max == MAX_ESTOP_FRAME_BYTES
    ));

    let def_snap = DeviceStatusSnapshot::default();
    assert_eq!(def_snap.account_scope, "");
    assert_eq!(
        def_snap.runtime_lifecycle_state,
        RuntimeLifecycleState::UiOnlyConfirmed
    );
    assert_eq!(def_snap.identity_binding, IpcIdentityBinding::default());
}

#[test]
fn estop_request_and_ack_validation_enforces_version_request_id_and_pid() {
    use aiagent_device_ipc::{
        validate_estop_ack, validate_estop_request, EmergencyStopAck, EmergencyStopRequest,
        IpcError, IPC_PROTOCOL_VERSION,
    };

    let req = EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 4242,
        request_id: "estop-req-1".into(),
        reason: "panic".into(),
    };
    assert!(validate_estop_request(&req, 4242).is_ok());

    let bad_ver_req = EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION + 1,
        ..req.clone()
    };
    assert!(matches!(
        validate_estop_request(&bad_ver_req, 4242),
        Err(IpcError::VersionMismatch { .. })
    ));
    assert!(matches!(
        validate_estop_request(&req, 9999),
        Err(IpcError::UnauthorizedPeer { .. })
    ));

    let ack = EmergencyStopAck {
        protocol_version: IPC_PROTOCOL_VERSION,
        request_id: "estop-req-1".into(),
        stopped_at_epoch_ms: 1_700_000_000_000,
        control_persisted: true,
        server_pid: 8888,
    };
    assert!(validate_estop_ack(&ack, "estop-req-1", 8888).is_ok());

    let bad_ver_ack = EmergencyStopAck {
        protocol_version: IPC_PROTOCOL_VERSION + 2,
        ..ack.clone()
    };
    assert!(matches!(
        validate_estop_ack(&bad_ver_ack, "estop-req-1", 8888),
        Err(IpcError::VersionMismatch { .. })
    ));
    assert!(matches!(
        validate_estop_ack(&ack, "estop-req-other", 8888),
        Err(IpcError::MalformedJson(_))
    ));
    assert!(matches!(
        validate_estop_ack(&ack, "estop-req-1", 7777),
        Err(IpcError::UnauthorizedPeer { .. })
    ));
}
