//! Campaign R11 contract tests for `aiagent-device-service` + `aiagent-device-ipc`.
//!
//! Covers:
//! - R11-01: CLI canonical args & strict parsing/rejection
//! - R11-02: Ordered `UiOnly`, `UiClosing`, and `ShutdownService` shutdown (ACK before shutdown)
//! - R11-03: Dedicated lock-free Emergency Stop preemption under mutex contention
//! - R11-04: Typed `IpcIdentityBinding`, handshake scope verification, forbidden sentinel rejection
//! - R11-06/R11-07: `LocalPolicyConfig` + `NativeExecConfig` persistence across restart & scope switch,
//!   `cache_enabled=false` vs `enabled=false`, and `DevicePermissions.desktop_input`.

use aiagent_device_ipc::{
    canonical_launch_args, parse_agent_cli_args, CliError, CommandAck, CommandResult,
    DeviceConnectionState, EmergencyStopRequest, HandshakeHello, InMemoryEndpoint,
    IpcClientSession, IpcCommand, IpcError, IpcWireMessage, LifecycleMode, RuntimeLifecycleState,
    SecretNonce, IPC_PROTOCOL_VERSION,
};
use aiagent_device_service::{
    parse_ipc_account_scope, AtomicSessionProbe, AutostartBackend, DeviceIpcServer, DeviceService,
    InMemoryAutostartBackend, InteractiveSessionGuard, InteractiveSessionState, LifecycleConfig,
    LifecycleManager, LocalPolicyInput, NativeExecConfigInput, ScopeBindingKey,
};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tempfile::TempDir;

fn make_server(
    dir: &TempDir,
    mode: LifecycleMode,
) -> (
    Arc<DeviceService>,
    Arc<DeviceIpcServer>,
    Arc<AtomicBool>,
    Arc<InMemoryAutostartBackend>,
) {
    let journal_path = dir.path().join("journal.db");
    let service = Arc::new(DeviceService::open_in(&journal_path).unwrap());
    let autostart = Arc::new(InMemoryAutostartBackend::default());
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode,
            persist_in_background_on_ui_close: matches!(mode, LifecycleMode::Headless),
            autostart_on_login: false,
        },
        Arc::clone(&autostart) as Arc<dyn aiagent_device_service::AutostartBackend>,
        Some(std::path::PathBuf::from(
            r"C:\Program Files\AiAgent\aiagent-device.exe",
        )),
    )));
    let probe = Arc::new(AtomicSessionProbe::new(
        InteractiveSessionState::Interactive,
    ));
    let session_guard = Arc::new(InteractiveSessionGuard::with_probe(probe));
    let shutdown_flag = Arc::new(AtomicBool::new(false));
    let server = Arc::new(
        DeviceIpcServer::new(Arc::clone(&service), lifecycle, session_guard, 8001)
            .with_shutdown_signal(Arc::clone(&shutdown_flag), None),
    );
    (service, server, shutdown_flag, autostart)
}

#[test]
fn r11_01_cli_contract_and_autostart_command_format() {
    assert_eq!(
        canonical_launch_args(LifecycleMode::Unified).unwrap(),
        &["--mode", "unified"]
    );
    assert_eq!(
        canonical_launch_args(LifecycleMode::Headless).unwrap(),
        &["--mode", "headless"]
    );
    assert_eq!(
        canonical_launch_args(LifecycleMode::UiOnly),
        Err(CliError::UiOnlyNotSpawnable)
    );
    assert_eq!(
        parse_agent_cli_args(["--mode", "unified"]).unwrap(),
        LifecycleMode::Unified
    );
    assert_eq!(
        parse_agent_cli_args(["--mode=headless"]).unwrap(),
        LifecycleMode::Headless
    );
    assert_eq!(
        parse_agent_cli_args(std::iter::empty::<&str>()).unwrap(),
        LifecycleMode::Headless
    );
    assert!(parse_agent_cli_args(["--mode", "ui_only"]).is_err());
    assert!(parse_agent_cli_args(["--unknown-flag"]).is_err());
    assert!(parse_agent_cli_args(["--unified", "--headless"]).is_err());
}

#[test]
fn r11_02_ordered_ui_only_and_ui_closing_shutdown() {
    // 1. Unified -> ConfigureLifecycle(UiOnly) must send ACK + UiOnlyConfirmed snapshot BEFORE setting shutdown_flag.
    let dir = TempDir::new().unwrap();
    let (_svc, server, shutdown_flag, autostart) = make_server(&dir, LifecycleMode::Unified);
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(64, 2001, 8001);
    let srv_clone = Arc::clone(&server);
    let handle = thread::spawn(move || {
        let _ = srv_clone.serve_connection(&mut server_ep);
    });

    let mut session = IpcClientSession::connect(client_ep, 2001, true, "unpaired-ui", 64).unwrap();
    let initial_snap = session.latest_snapshot().clone();
    assert_eq!(
        initial_snap.runtime_lifecycle_state,
        RuntimeLifecycleState::Unified
    );
    assert!(!shutdown_flag.load(Ordering::SeqCst));

    let resp = session
        .send_command(
            "req-uionly",
            IpcCommand::ConfigureLifecycle {
                mode: LifecycleMode::UiOnly,
                autostart_on_login: false,
                persist_in_background_on_ui_close: false,
                tray_enabled: false,
            },
        )
        .unwrap();
    assert!(matches!(
        resp.result,
        CommandResult::Ok(CommandAck::Accepted { .. })
    ));
    handle.join().unwrap();

    assert!(shutdown_flag.load(Ordering::SeqCst));
    assert_eq!(
        server.runtime_lifecycle_state(),
        RuntimeLifecycleState::UiOnlyConfirmed
    );
    let final_snap = server.build_snapshot(9999);
    assert!(
        final_snap.active_lease.is_none(),
        "ordered shutdown must preempt active controller lease"
    );
    assert!(autostart
        .query_user_login_entry(aiagent_device_service::WINDOWS_HKCU_RUN_VALUE_NAME)
        .unwrap()
        .is_none());

    // 2. Unified (non-tray) -> UiClosing must shut down; Headless -> UiClosing stays alive.
    let dir2 = TempDir::new().unwrap();
    let (_svc2, server2, shutdown_flag2, _) = make_server(&dir2, LifecycleMode::Unified);
    let (c2, mut s2) = InMemoryEndpoint::pair(64, 2002, 8001);
    let srv2_clone = Arc::clone(&server2);
    let h2 = thread::spawn(move || {
        let _ = srv2_clone.serve_connection(&mut s2);
    });
    let mut sess2 = IpcClientSession::connect(c2, 2002, true, "unpaired-ui", 64).unwrap();
    let r2 = sess2
        .send_command(
            "req-close",
            IpcCommand::UiClosing {
                ui_instance_id: "ui-1".into(),
                keep_in_tray: false,
            },
        )
        .unwrap();
    assert!(matches!(
        r2.result,
        CommandResult::Ok(CommandAck::Accepted { .. })
    ));
    h2.join().unwrap();
    assert!(shutdown_flag2.load(Ordering::SeqCst));
    assert_eq!(
        server2.runtime_lifecycle_state(),
        RuntimeLifecycleState::StoppedConfirmed
    );

    let dir3 = TempDir::new().unwrap();
    let (_svc3, server3, shutdown_flag3, _) = make_server(&dir3, LifecycleMode::Headless);
    let (c3, mut s3) = InMemoryEndpoint::pair(64, 2003, 8001);
    let srv3_clone = Arc::clone(&server3);
    let h3 = thread::spawn(move || {
        let _ = srv3_clone.serve_connection(&mut s3);
    });
    let mut sess3 = IpcClientSession::connect(c3, 2003, true, "unpaired-ui", 64).unwrap();
    let r3 = sess3
        .send_command(
            "req-close-headless",
            IpcCommand::UiClosing {
                ui_instance_id: "ui-2".into(),
                keep_in_tray: false,
            },
        )
        .unwrap();
    assert!(matches!(
        r3.result,
        CommandResult::Ok(CommandAck::Accepted { .. })
    ));
    assert!(!shutdown_flag3.load(Ordering::SeqCst));
    let _ = sess3.close();
    h3.join().unwrap();
}

#[test]
fn r11_03_dedicated_estop_lock_free_preemption_under_contention() {
    let dir = TempDir::new().unwrap();
    let (service, server, _, _) = make_server(&dir, LifecycleMode::Unified);

    // Hold DeviceService core mutex on a background thread for 250ms.
    let svc_blocker = Arc::clone(&service);
    let (tx_locked, rx_locked) = std::sync::mpsc::channel();
    let blocker = thread::spawn(move || {
        let _ = svc_blocker.with_core(|_c| {
            let _ = tx_locked.send(());
            thread::sleep(Duration::from_millis(250));
        });
    });
    rx_locked.recv().unwrap();

    let started = Instant::now();
    let ack = server.handle_emergency_stop_request(&EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 9999,
        request_id: "estop-oob-1".into(),
        reason: "user_panic_button".into(),
    });
    let elapsed = started.elapsed();

    assert!(elapsed < Duration::from_millis(150));
    assert_eq!(ack.request_id, "estop-oob-1");
    assert_eq!(ack.server_pid, 8001);
    assert!(
        !ack.control_persisted,
        "contended fast path must report honest control_persisted=false"
    );
    assert!(service.is_emergency_stopped());

    blocker.join().unwrap();
    thread::sleep(Duration::from_millis(60));
    assert!(service.snapshot().unwrap().stopped);

    // Uncontended call returns control_persisted=true.
    let ack2 = server.handle_emergency_stop_request(&EmergencyStopRequest {
        protocol_version: IPC_PROTOCOL_VERSION,
        client_pid: 9999,
        request_id: "estop-oob-2".into(),
        reason: "second_stop".into(),
    });
    assert!(ack2.control_persisted);
    let snap = server.build_snapshot(12345);
    assert_eq!(snap.connection_state, DeviceConnectionState::Stopped);
}

#[test]
fn r11_04_identity_binding_and_handshake_scope_verification() {
    // Forbidden sentinels rejected by parse_ipc_account_scope.
    assert!(parse_ipc_account_scope("default").is_err());
    assert!(parse_ipc_account_scope("bare-label").is_err());
    assert!(parse_ipc_account_scope("https://local.aiagent.invalid|t|o|d").is_err());
    assert!(parse_ipc_account_scope("https://gw.example.com|t1|u1|d1").is_ok());

    let dir = TempDir::new().unwrap();
    let (_svc, server, _, _) = make_server(&dir, LifecycleMode::Unified);

    // 1. Handshake with forbidden "default" is rejected fail-closed.
    let (mut client_bad, mut server_bad) = InMemoryEndpoint::pair(64, 3001, 8001);
    let srv_clone = Arc::clone(&server);
    let h_bad = thread::spawn(move || srv_clone.serve_connection(&mut server_bad));
    use aiagent_device_ipc::IpcTransport;
    client_bad
        .send_message(&IpcWireMessage::HandshakeHello(HandshakeHello {
            protocol_version: IPC_PROTOCOL_VERSION,
            client_pid: 3001,
            client_nonce: SecretNonce::generate().unwrap(),
            request_controller_lease: false,
            account_scope: "default".into(),
        }))
        .unwrap();
    let err = h_bad.join().unwrap().unwrap_err();
    assert!(matches!(err, IpcError::InvalidScope(_)));

    // 2. Switch to an enrolled scope, then verify a mismatched handshake scope is rejected.
    let (c1, mut s1) = InMemoryEndpoint::pair(64, 3002, 8001);
    let srv_clone2 = Arc::clone(&server);
    let h1 = thread::spawn(move || {
        let _ = srv_clone2.serve_connection(&mut s1);
    });
    let mut sess = IpcClientSession::connect(c1, 3002, true, "unpaired-ui", 64).unwrap();
    let snap0 = sess.latest_snapshot().clone();
    assert_eq!(snap0.account_scope, "");
    assert!(snap0.identity_binding.os_user_sid.is_some());

    let target_scope = "https://gw.example.com|tenant-1|owner-1|dev-1|dev-id-1";
    let sw = sess
        .send_command(
            "req-sw",
            IpcCommand::SwitchAccountScope {
                account_scope: target_scope.into(),
            },
        )
        .unwrap();
    assert!(matches!(
        sw.result,
        CommandResult::Ok(CommandAck::Accepted { .. })
    ));
    let _ = sess.close();
    h1.join().unwrap();

    // Mismatched scope on next handshake must fail with InvalidScope.
    let (mut c_mismatch, mut s_mismatch) = InMemoryEndpoint::pair(64, 3003, 8001);
    let srv_clone3 = Arc::clone(&server);
    let h_mismatch = thread::spawn(move || srv_clone3.serve_connection(&mut s_mismatch));
    c_mismatch
        .send_message(&IpcWireMessage::HandshakeHello(HandshakeHello {
            protocol_version: IPC_PROTOCOL_VERSION,
            client_pid: 3003,
            client_nonce: SecretNonce::generate().unwrap(),
            request_controller_lease: false,
            account_scope: "https://other.example.com|t2|u2|d2".into(),
        }))
        .unwrap();
    let err_mismatch = h_mismatch.join().unwrap().unwrap_err();
    assert!(matches!(err_mismatch, IpcError::InvalidScope(_)));
}

#[test]
fn r11_06_07_policy_and_native_exec_persist_across_restart_and_scope_switch() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let ws_root = dir.path().join("ws-persist");
    std::fs::create_dir_all(&ws_root).unwrap();
    let ws_str = ws_root
        .canonicalize()
        .unwrap()
        .to_string_lossy()
        .into_owned();

    // 1. Configure LocalPolicy (including desktop_input opt-in) and NativeExec (enabled=true, cache_enabled=false).
    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        let snap_pol = svc
            .configure_local_policy(LocalPolicyInput {
                allowed_desktop_apps: vec!["notepad.exe".into()],
                allowed_browser_origins: vec!["https://app.example.com".into()],
                allow_file_read: true,
                allow_file_write: false,
                allow_browser_relay: true,
                require_confirmation_for_destructive: true,
                allowed_workspace_roots: vec![ws_str.clone()],
                allow_screen_capture_opt_in: true,
                allow_desktop_input_opt_in: true,
                ..Default::default()
            })
            .unwrap();
        // Fail-closed while unpaired: active_permissions.desktop_input stays false even when opt-in is persisted.
        assert!(!snap_pol.active_permissions.desktop_input);

        let snap_exec = svc
            .configure_native_exec(NativeExecConfigInput {
                enabled: true,
                workspace_id: Some("ws-1".into()),
                workspace_root: Some(ws_str.clone()),
                cache_enabled: false,
                max_cache_bytes: Some(16 * 1024 * 1024),
                allowed_operations: vec!["read_file".into(), "search".into()],
                allowlisted_profiles: vec!["readonly".into()],
                cache_max_entries: Some(256),
                watch_filesystem: Some(false),
                max_concurrent_jobs: Some(2),
                timeout_secs: Some(12),
                max_output_bytes: Some(65_536),
                encoding_mode: Some("utf8".into()),
            })
            .unwrap();
        assert!(!snap_exec.active_permissions.native_cache_enabled);
        assert_eq!(
            snap_exec.active_permissions.native_workspace_id.as_deref(),
            Some("ws-1")
        );
    }

    // 2. Reopen service and verify full hydration into DeviceIpcServer snapshot.
    let reopened = Arc::new(DeviceService::open_in(&journal_path).unwrap());
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig::default(),
        Arc::new(InMemoryAutostartBackend::default()),
        None,
    )));
    let guard = Arc::new(InteractiveSessionGuard::with_probe(Arc::new(
        AtomicSessionProbe::new(InteractiveSessionState::Interactive),
    )));
    let server = DeviceIpcServer::new(Arc::clone(&reopened), lifecycle, guard, 8002);
    let snap = server.build_snapshot(1000);
    assert!(snap.local_policy.allow_file_read);
    assert!(snap.local_policy.allow_desktop_input_opt_in);
    assert!(snap.local_policy.allow_screen_capture_opt_in);
    assert_eq!(
        snap.local_policy.allowed_workspace_roots,
        vec![ws_str.clone()]
    );
    assert!(snap.native_exec.enabled);
    assert!(!snap.native_exec.cache_enabled);
    assert_eq!(snap.native_exec.cache_max_entries, 256);
    assert!(!snap.native_exec.watch_filesystem);
    assert_eq!(snap.native_exec.max_concurrent_jobs, 2);
    assert_eq!(snap.native_exec.timeout_secs, 12);
    assert_eq!(snap.native_exec.encoding_mode, "utf8");
    assert_eq!(snap.native_exec.workspace_id.as_deref(), Some("ws-1"));

    // 3. Switch to a clean scope -> native_exec & policy reset without leaking.
    let scope_b = ScopeBindingKey::new(
        "https://beta.example.com",
        "os-u",
        "tenant-b",
        "owner-b",
        "dev-b",
    )
    .unwrap();
    let snap_b = reopened
        .switch_account_scope(scope_b, "dev-id-b".into(), false)
        .unwrap();
    assert!(!snap_b.active_permissions.desktop_input);
    assert!(snap_b.active_permissions.native_workspace_id.is_none());
}

#[test]
fn r11_08_configure_native_exec_derives_deterministic_workspace_id_from_policy_root() {
    let dir = TempDir::new().unwrap();
    let ws_root = dir.path().join("ws-policy-fallback");
    std::fs::create_dir_all(&ws_root).unwrap();
    let ws_str = ws_root
        .canonicalize()
        .unwrap()
        .to_string_lossy()
        .into_owned();

    let (_svc, server, _, _) = make_server(&dir, LifecycleMode::Unified);
    let (client_ep, mut server_ep) = InMemoryEndpoint::pair(64, 4001, 8001);
    let srv_clone = Arc::clone(&server);
    let handle = thread::spawn(move || {
        let _ = srv_clone.serve_connection(&mut server_ep);
    });

    use aiagent_device_ipc::{LocalPolicyConfig, NativeExecConfig};
    let mut session = IpcClientSession::connect(client_ep, 4001, true, "unpaired-ui", 64).unwrap();

    // First configure local policy with allowed_workspace_roots.
    let r_pol = session
        .send_command(
            "req-pol",
            IpcCommand::ConfigureLocalPolicy(LocalPolicyConfig {
                allowed_workspace_roots: vec![ws_str.clone()],
                ..Default::default()
            }),
        )
        .unwrap();
    assert!(matches!(
        r_pol.result,
        CommandResult::Ok(CommandAck::Accepted { .. })
    ));

    // Enable native_exec without explicit workspace_id/workspace_root -> must derive deterministic ws-<hex> ID.
    let r_exec = session
        .send_command(
            "req-exec",
            IpcCommand::ConfigureNativeExec(NativeExecConfig {
                enabled: true,
                workspace_id: None,
                workspace_root: None,
                cache_enabled: false,
                ..Default::default()
            }),
        )
        .unwrap();
    assert!(
        matches!(
            r_exec.result,
            CommandResult::Ok(CommandAck::Accepted { .. })
        ),
        "ConfigureNativeExec fallback should succeed, got {:?}",
        r_exec.result
    );

    let snap = server.build_snapshot(2000);
    assert!(snap.native_exec.enabled);
    assert_eq!(
        snap.native_exec.workspace_root.as_deref(),
        Some(ws_str.as_str())
    );
    let derived_id = snap
        .native_exec
        .workspace_id
        .as_deref()
        .expect("derived workspace_id should be present");
    assert!(derived_id.starts_with("ws-") && derived_id.len() == 19);

    let _ = session.close();
    handle.join().unwrap();
}
