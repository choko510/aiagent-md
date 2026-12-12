use aiagent_device_core::mock::mock_grant;
use aiagent_device_core::{
    make_start_permit, ActionRequest, CloudPairingConfig, Decision, Epoch, Fence, LocalAdapters,
    Operation, Target,
};
use aiagent_device_drivers::authority_gate::DriverScopeBinding;
use aiagent_device_service::{
    enrollment_file_path, generate_csprng_token_with, guard_release_only_feature, AuditQueryFilter,
    DeviceService, LocalPolicyInput, NativeExecConfigInput, PersistedEnrollment, ScopeBindingKey,
    SingleInstanceGuard, StartupPreferences, DEFAULT_UNCONNECTED_ENDPOINT,
};
use std::path::Path;
use std::sync::Arc;
use tempfile::TempDir;

fn sample_driver_scope(ws_id: &str) -> DriverScopeBinding {
    DriverScopeBinding {
        device_id: "01940000-0000-7000-8000-000000000031".to_owned(),
        user_id: "01940000-0000-7000-8000-000000000011".to_owned(),
        tenant_id: "01940000-0000-7000-8000-0000000000a1".to_owned(),
        workspace_id: ws_id.to_owned(),
        device_identity_id: "01940000-0000-7000-8000-000000000021".to_owned(),
        os_user: "test-user".to_owned(),
        run_id: "run-1".to_owned(),
        task_id: "task-1".to_owned(),
        attempt_id: "att-1".to_owned(),
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
        revocation_generation: Epoch(0),
    }
}

fn write_dummy_enrollment_and_keys(dir: &Path) -> (std::path::PathBuf, std::path::PathBuf) {
    let journal_path = dir.join("journal.db");
    let enr_path = enrollment_file_path(&journal_path);
    let id_dir = dir.join("device-identities-v1");
    std::fs::create_dir_all(&id_dir).unwrap();

    let enr = PersistedEnrollment {
        connect_url: "wss://gateway.example.com/v1/device/connect".into(),
        server_origin: "https://gateway.example.com".into(),
        tenant_id: "tenant-1".into(),
        owner_user_id: "owner-1".into(),
        device_identity_id: "01940000-0000-7000-8000-000000000021".into(),
        device_id: "01940000-0000-7000-8000-000000000031".into(),
        workspace_id: "ws-1".into(),
        task_id: "task-1".into(),
        server_verifying_key_hex: "7".repeat(64),
        revocation_generation: 0,
        real_drivers_enabled: true,
        identity_store_root: dir.to_path_buf(),
        ca_pin_sha256: Some("b".repeat(64)),
    };
    let key_name = aiagent_device_service::identity_key_filename_for_enrollment(&enr).unwrap();
    let key_path = id_dir.join(key_name);
    std::fs::write(&key_path, b"ADI1-SECRET-KEY-MATERIAL-DO-NOT-LEAVE-ON-DISK").unwrap();
    aiagent_device_service::write_enrollment_atomic(&enr_path, &enr).unwrap();
    (enr_path, key_path)
}

#[test]
fn unpaired_never_authorizes_device_actions() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
    let s = svc.snapshot().unwrap();
    assert!(!s.cloud_authorized);
    assert!(!s.real_device_io_enabled);
    assert_eq!(s.connection, "UNPAIRED_OFFLINE");
    assert_eq!(s.phase, "UNPAIRED");
    // RSK-04: healthy startup hydrates persisted == true.
    assert!(s.persisted);
    assert_eq!(s.server_endpoint, DEFAULT_UNCONNECTED_ENDPOINT);
    assert_eq!(s.device_id, "unpaired-device");
}

#[test]
fn rsk01_csprng_token_fails_closed_without_pid_fallback() {
    let err = generate_csprng_token_with(|_| Err("entropy source offline".into())).unwrap_err();
    assert_eq!(err.code, "CSPRNG_UNAVAILABLE");
    assert!(!err.recoverable);
    assert!(!err.message.contains("fallback-locked"));

    let zero_err = generate_csprng_token_with(|buf| {
        buf.fill(0);
        Ok(())
    })
    .unwrap_err();
    assert_eq!(zero_err.code, "CSPRNG_DEGENERATE_OUTPUT");

    let ok = generate_csprng_token_with(|buf| {
        for (i, b) in buf.iter_mut().enumerate() {
            *b = (i as u8).wrapping_add(1);
        }
        Ok(())
    })
    .unwrap();
    assert_eq!(ok.len(), 64);
    assert!(!ok.starts_with("fallback-locked"));
}

#[test]
fn ipc_session_requires_main_window_single_claim_and_valid_token() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
    assert_eq!(
        svc.claim_ipc_session("secondary").unwrap_err().code,
        "IPC_INVALID_WINDOW"
    );
    let boot = svc.claim_ipc_session("main").unwrap();
    assert_eq!(boot.ipc_token.len(), 64);
    assert_eq!(
        svc.claim_ipc_session("main").unwrap_err().code,
        "IPC_SESSION_ALREADY_CLAIMED"
    );
    assert!(svc.authorize_ipc("main", &boot.ipc_token).is_ok());
    assert_eq!(
        svc.authorize_ipc("main", &"0".repeat(64)).unwrap_err().code,
        "IPC_UNAUTHORIZED"
    );
    assert_eq!(
        svc.authorize_ipc("popup", &boot.ipc_token)
            .unwrap_err()
            .code,
        "IPC_INVALID_WINDOW"
    );
}

#[test]
fn rsk02_revoke_and_unpair_zeroize_and_delete_identity_keys_and_enrollment() {
    // 1. unpair_local zeroizes & deletes device-identities-v1/<digest>.key and enrollment.json
    {
        let dir = TempDir::new().unwrap();
        let (enr_path, key_path) = write_dummy_enrollment_and_keys(dir.path());
        assert!(enr_path.exists());
        assert!(key_path.exists());

        let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
        let snap = svc.unpair_local().unwrap();
        assert_eq!(snap.phase, "UNPAIRED");
        assert!(
            !enr_path.exists(),
            "enrollment.json must be deleted on unpair"
        );
        assert!(
            !key_path.exists(),
            "device-identities-v1/<digest>.key must be zeroized & deleted on unpair"
        );
    }

    // 2. revoke_local zeroizes & deletes device-identities-v1/<digest>.key and enrollment.json
    {
        let dir = TempDir::new().unwrap();
        let (enr_path, key_path) = write_dummy_enrollment_and_keys(dir.path());
        assert!(enr_path.exists());
        assert!(key_path.exists());

        let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
        let snap = svc.revoke_local().unwrap();
        assert!(snap.revoked);
        assert_eq!(snap.phase, "REVOKED");
        assert!(
            !enr_path.exists(),
            "enrollment.json must be deleted on revoke"
        );
        assert!(
            !key_path.exists(),
            "device-identities-v1/<digest>.key must be zeroized & deleted on revoke"
        );
    }
}

#[test]
fn rsk03_connection_ca_pin_and_local_policy_persist_and_sync_to_drivers() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    let expected_pin = "a1b2c3d4".repeat(8);

    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        // Validation rejects invalid endpoint & invalid CA pin without bricking state.
        assert_eq!(
            svc.configure_connection("http://insecure.local".into(), String::new())
                .unwrap_err()
                .code,
            "INVALID_WSS_ENDPOINT"
        );
        assert_eq!(
            svc.configure_connection("wss://gw.example.com/ws".into(), "not-hex".into())
                .unwrap_err()
                .code,
            "INVALID_CA_PIN_SHA256"
        );

        let configured = svc
            .configure_connection(
                "wss://gw.example.com:8443/ws".into(),
                expected_pin.to_uppercase(),
            )
            .unwrap();
        assert_eq!(configured.server_endpoint, "wss://gw.example.com:8443/ws");
        assert_eq!(
            configured.ca_pin_sha256.as_deref(),
            Some(expected_pin.as_str())
        );

        // Verify bound WSS endpoint carries persisted ca_pin_sha256.
        let bound = svc
            .with_core(|c| c.build_bound_wss_endpoint(None))
            .unwrap()
            .unwrap();
        assert_eq!(bound.wss.connect_url, "wss://gw.example.com:8443/ws");
        assert_eq!(bound.ca_pin_sha256.as_deref(), Some(expected_pin.as_str()));

        // Invalid browser origin fails closed without mutating policy.
        assert!(svc
            .configure_local_policy(LocalPolicyInput {
                allowed_desktop_apps: vec!["notepad.exe".into()],
                allowed_browser_origins: vec!["javascript:alert(1)".into()],
                allow_mock_build: false,
                allow_mock_android: false,
                ..Default::default()
            })
            .is_err());

        // Valid policy persists and syncs into RealDriverContext.
        let with_policy = svc
            .configure_local_policy(LocalPolicyInput {
                allowed_desktop_apps: vec!["notepad.exe".into()],
                allowed_browser_origins: vec!["https://app.example.com".into()],
                allow_mock_build: true,
                allow_mock_android: false,
                ..Default::default()
            })
            .unwrap();
        assert_eq!(
            with_policy.active_permissions.allowed_desktop_apps,
            vec!["notepad.exe".to_string()]
        );
        assert_eq!(
            with_policy.active_permissions.allowed_browser_origins,
            vec!["https://app.example.com".to_string()]
        );

        svc.with_core(|c| {
            assert!(c
                .driver_ctx
                .win32_targets
                .allowed_process_names
                .contains("notepad.exe"));
            assert!(c
                .driver_ctx
                .chrome_policy
                .allowed_origins
                .contains("https://app.example.com"));
        })
        .unwrap();

        // Also syncs into an attached live GatewayDispatchHandler!
        let handler = svc
            .attach_gateway_runtime(
                "wss://gw.example.com:8443/ws".into(),
                [5u8; 32],
                sample_driver_scope("ws-sync"),
                true,
            )
            .unwrap();
        {
            let h = handler.lock().unwrap();
            assert!(h
                .context
                .win32_targets
                .allowed_process_names
                .contains("notepad.exe"));
            assert!(h
                .context
                .chrome_policy
                .allowed_origins
                .contains("https://app.example.com"));
        }

        // Updating policy while attached updates the live handler context too.
        svc.configure_local_policy(LocalPolicyInput {
            allowed_desktop_apps: vec!["calc.exe".into()],
            allowed_browser_origins: vec!["https://docs.example.com".into()],
            allow_mock_build: false,
            allow_mock_android: false,
            ..Default::default()
        })
        .unwrap();
        {
            let h = handler.lock().unwrap();
            assert!(h
                .context
                .win32_targets
                .allowed_process_names
                .contains("calc.exe"));
            assert!(!h
                .context
                .win32_targets
                .allowed_process_names
                .contains("notepad.exe"));
            assert!(h
                .context
                .chrome_policy
                .allowed_origins
                .contains("https://docs.example.com"));
        }
    }

    // Reopen from disk -> ca_pin_sha256, server_endpoint, desktop_apps, browser_origins all hydrate!
    let reopened = DeviceService::open_in(&journal_path).unwrap();
    let snap = reopened.snapshot().unwrap();
    assert!(snap.persisted);
    assert_eq!(snap.server_endpoint, "wss://gw.example.com:8443/ws");
    assert_eq!(snap.ca_pin_sha256.as_deref(), Some(expected_pin.as_str()));
    assert_eq!(
        snap.active_permissions.allowed_desktop_apps,
        vec!["calc.exe".to_string()]
    );
    assert_eq!(
        snap.active_permissions.allowed_browser_origins,
        vec!["https://docs.example.com".to_string()]
    );
    reopened
        .with_core(|c| {
            assert!(c
                .driver_ctx
                .win32_targets
                .allowed_process_names
                .contains("calc.exe"));
            assert!(c
                .driver_ctx
                .chrome_policy
                .allowed_origins
                .contains("https://docs.example.com"));
        })
        .unwrap();
}

#[test]
fn rsk04_hydrates_control_persisted_on_startup_and_returns_structured_errors() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");

    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        let snap = svc.pause_local().unwrap();
        assert!(snap.paused);
        assert!(snap.persisted);
    }

    // Reopen: control_persisted hydrates as true immediately so resume_local succeeds without bricking!
    let reopened = DeviceService::open_in(&journal_path).unwrap();
    let initial = reopened.snapshot().unwrap();
    assert!(initial.paused);
    assert!(initial.persisted);
    let resumed = reopened.resume_local().unwrap();
    assert!(!resumed.paused);
    assert!(resumed.persisted);

    // Structured error DTO on invalid input leaves state completely healthy and unbricked.
    let err = reopened
        .configure_connection("ftp://bad".into(), String::new())
        .unwrap_err();
    assert_eq!(err.code, "INVALID_WSS_ENDPOINT");
    assert!(err.recoverable);
    let after_err = reopened.snapshot().unwrap();
    assert!(!after_err.stopped);
    assert!(after_err.persisted);
}

#[test]
fn rsk05_single_instance_lock_rejects_duplicate_open_and_releases_on_drop() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");

    {
        let _svc1 = DeviceService::open_in(&journal_path).unwrap();

        // Second DeviceService opening the same journal must fail closed with INSTANCE_ALREADY_RUNNING.
        let dup_err = DeviceService::open_in(&journal_path)
            .err()
            .expect("duplicate DeviceService must be rejected");
        assert_eq!(dup_err.code, "INSTANCE_ALREADY_RUNNING");

        // Direct duplicate SingleInstanceGuard on the same journal must also be rejected.
        let guard_err = SingleInstanceGuard::acquire(&journal_path)
            .err()
            .expect("duplicate SingleInstanceGuard must be rejected");
        assert_eq!(guard_err.code, "INSTANCE_ALREADY_RUNNING");
    }

    // Once the first instance drops cleanly, reopening succeeds.
    let svc2 = DeviceService::open_in(&journal_path).unwrap();
    assert!(svc2.snapshot().unwrap().persisted);
}

#[test]
fn lock_free_emergency_stop_works_under_contended_mutex_and_offline() {
    let dir = TempDir::new().unwrap();
    let svc = Arc::new(DeviceService::open_in(&dir.path().join("journal.db")).unwrap());
    let stop_handle = svc.emergency_stop_handle();
    assert!(!stop_handle.is_triggered());

    // Hold the DeviceService core mutex on a background thread (simulating contention while offline).
    let (tx_locked, rx_locked) = std::sync::mpsc::channel();
    let (tx_release, rx_release) = std::sync::mpsc::channel();
    let svc_bg = Arc::clone(&svc);
    let holder = std::thread::spawn(move || {
        svc_bg
            .with_core(|_c| {
                tx_locked.send(()).unwrap();
                rx_release.recv().unwrap();
            })
            .unwrap();
    });

    rx_locked.recv().unwrap();

    // EmergencyStopHandle::trigger() MUST complete immediately without blocking on the held mutex
    // or requiring server connectivity!
    let start = std::time::Instant::now();
    stop_handle.trigger();
    assert!(
        start.elapsed() < std::time::Duration::from_millis(200),
        "emergency stop must be lock-free and immediate"
    );
    assert!(stop_handle.is_triggered());
    assert!(svc.is_emergency_stopped());

    tx_release.send(()).unwrap();
    holder.join().unwrap();

    // Service now observes emergency stop and refuses resume.
    assert_eq!(
        svc.resume_local().unwrap_err().code,
        "LOCAL_STOP_OR_REVOKED"
    );
    let snap = svc.snapshot().unwrap();
    assert!(snap.stopped);
    assert!(snap.paused);
    assert!(!snap.cloud_authorized);
}

#[test]
fn persistence_status_tracks_last_write_attempt_and_fails_closed_on_stop() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
    svc.with_core(|c| {
        c.persist_control().unwrap();
        assert!(c.snapshot().persisted);
        c.journal = None;
        assert!(c.persist_control().is_err());
        let snapshot = c.snapshot();
        assert!(!snapshot.persisted);
        assert!(!snapshot.cloud_authorized && !snapshot.real_device_io_enabled);

        // Emergency stop fails closed and latches revoked if persistence fails while disconnected.
        assert!(c.stop_local_emergency().is_err());
        assert!(c.stopped && c.revoked);
    })
    .unwrap();
}

#[test]
fn stop_and_revoke_persist_across_reopen() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("journal.db");
    {
        let svc = DeviceService::open_in(&path).unwrap();
        let snap = svc.revoke_local().unwrap();
        assert!(snap.stopped);
        assert!(snap.revoked);
    }
    let reloaded = DeviceService::open_in(&path).unwrap().snapshot().unwrap();
    assert!(reloaded.stopped);
    assert!(reloaded.revoked);
    assert_eq!(reloaded.phase, "REVOKED");
    assert_eq!(reloaded.connection, "REVOKED");
}

#[test]
fn pause_works_when_disconnected_and_unknown_blocks_resume_until_confirmed() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("journal.db");
    {
        let svc = DeviceService::open_in(&path).unwrap();
        svc.with_core(|c| {
            c.persist_control().unwrap();
            let j = c.journal.as_mut().unwrap();
            j.begin("intent-in-flight", "fp-1", "1", "g-1", "p-1")
                .unwrap();
        })
        .unwrap();
    }
    // Reopening detects STARTED row from previous process as UNKNOWN requiring confirmation.
    let reopened = DeviceService::open_in(&path).unwrap();
    let snap = reopened.snapshot().unwrap();
    assert_eq!(snap.unknown_count, 1);
    assert!(snap.paused);
    assert_eq!(
        reopened.resume_local().unwrap_err().code,
        "UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION"
    );
    // Pause works offline.
    assert!(reopened.pause_local().unwrap().paused);
    // Explicit user confirmation clears UNKNOWN without retrying.
    let confirmed = reopened
        .confirm_unknown_intent("intent-in-flight", false)
        .unwrap();
    assert_eq!(confirmed.unknown_count, 0);
    let resumed = reopened.resume_local().unwrap();
    assert!(!resumed.paused);
}

#[test]
fn corrupted_journal_path_fails_closed() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_fail_closed_fallback(dir.path());
    let snap = svc.snapshot().unwrap();
    assert!(snap.stopped);
    assert!(snap.paused);
    assert!(!snap.persisted);
    assert!(!snap.cloud_authorized);
    assert!(!snap.real_device_io_enabled);
    assert_eq!(snap.connection, "JOURNAL_UNAVAILABLE");
}

#[test]
fn release_hardening_guards_reject_debug_only_features() {
    let err = guard_release_only_feature(false, "test-ca").unwrap_err();
    assert_eq!(err.code, "DEBUG_ONLY_FEATURE_DISABLED_IN_RELEASE");
    assert!(!err.recoverable);

    let err_sim = guard_release_only_feature(false, "simulator-recovery").unwrap_err();
    assert_eq!(err_sim.code, "DEBUG_ONLY_FEATURE_DISABLED_IN_RELEASE");

    assert!(guard_release_only_feature(true, "test-ca").is_ok());
}

#[test]
fn account_origin_switch_a_b_a_isolates_state_and_blocks_unresolved_unknown() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();

    let scope_a = ScopeBindingKey::new(
        "https://alpha.example.com",
        "alice",
        "tenant-a",
        "owner-a",
        "device-a",
    )
    .unwrap();
    let scope_b = ScopeBindingKey::new(
        "https://beta.example.com",
        "alice",
        "tenant-b",
        "owner-b",
        "device-b",
    )
    .unwrap();

    // Switch into Scope A and configure A-specific endpoint & policy.
    let snap_a0 = svc
        .switch_account_scope(scope_a.clone(), "dev-id-a".into(), false)
        .unwrap();
    assert!(snap_a0.paused);
    svc.resume_local().unwrap();
    svc.configure_connection("wss://alpha.example.com/ws".into(), "a".repeat(64))
        .unwrap();
    svc.configure_local_policy(LocalPolicyInput {
        allowed_desktop_apps: vec!["notepad.exe".into()],
        allowed_browser_origins: vec!["https://alpha.example.com".into()],
        allow_mock_build: false,
        allow_mock_android: false,
        ..Default::default()
    })
    .unwrap();

    // Inject an unresolved UNKNOWN effect in Scope A -> switch without force MUST be blocked!
    svc.with_core(|c| {
        let j = c.journal.as_mut().unwrap();
        j.begin("intent-scope-a", "fp-a", "1", "g-a", "p-a")
            .unwrap();
        j.finish(
            "intent-scope-a",
            aiagent_device_core::journal::EffectState::Unknown,
        )
        .unwrap();
    })
    .unwrap();
    let blocked_err = svc
        .switch_account_scope(scope_b.clone(), "dev-id-b".into(), false)
        .unwrap_err();
    assert_eq!(blocked_err.code, "UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION");

    // Resolve Scope A's UNKNOWN operation, then switch A -> B cleanly.
    svc.confirm_unknown_intent("intent-scope-a", true).unwrap();
    let snap_b = svc
        .switch_account_scope(scope_b.clone(), "dev-id-b".into(), false)
        .unwrap();
    assert!(snap_b.paused);
    assert_eq!(snap_b.server_endpoint, DEFAULT_UNCONNECTED_ENDPOINT);
    assert!(snap_b.ca_pin_sha256.is_none());
    assert!(snap_b.active_permissions.allowed_desktop_apps.is_empty());
    assert!(snap_b.active_permissions.allowed_browser_origins.is_empty());
    assert!(
        snap_b.journal_history.is_empty(),
        "Scope A journal history must never leak into Scope B"
    );

    // Configure Scope B with distinct endpoint & policy.
    svc.resume_local().unwrap();
    svc.configure_connection("wss://beta.example.com/ws".into(), "b".repeat(64))
        .unwrap();
    svc.configure_local_policy(LocalPolicyInput {
        allowed_desktop_apps: vec!["calc.exe".into()],
        allowed_browser_origins: vec!["https://beta.example.com".into()],
        allow_mock_build: false,
        allow_mock_android: false,
        ..Default::default()
    })
    .unwrap();

    // Switch B -> A: Scope A's isolated endpoint, CA pin, policy, and journal history return cleanly!
    let snap_a_back = svc
        .switch_account_scope(scope_a, "dev-id-a".into(), false)
        .unwrap();
    assert!(snap_a_back.paused);
    assert_eq!(snap_a_back.server_endpoint, "wss://alpha.example.com/ws");
    assert_eq!(
        snap_a_back.ca_pin_sha256.as_deref(),
        Some("a".repeat(64).as_str())
    );
    assert_eq!(
        snap_a_back.active_permissions.allowed_desktop_apps,
        vec!["notepad.exe".to_string()]
    );
    assert_eq!(
        snap_a_back.active_permissions.allowed_browser_origins,
        vec!["https://alpha.example.com".to_string()]
    );
    assert_eq!(snap_a_back.journal_history.len(), 1);
    assert_eq!(snap_a_back.journal_history[0].intent_id, "intent-scope-a");
}

#[test]
fn native_exec_config_capability_and_concurrent_stop_revoke() {
    let dir = TempDir::new().unwrap();
    let ws_root = dir.path().join("workspace_r1");
    std::fs::create_dir_all(&ws_root).unwrap();
    let ws_canonical = ws_root.canonicalize().unwrap();
    std::fs::write(ws_canonical.join("hello.txt"), "hello-from-r1\n").unwrap();

    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();

    // Enabling without workspace fails closed.
    assert_eq!(
        svc.configure_native_exec(NativeExecConfigInput {
            enabled: true,
            workspace_id: None,
            workspace_root: None,
            cache_enabled: true,
            max_cache_bytes: None,
            ..Default::default()
        })
        .unwrap_err()
        .code,
        "NATIVE_WORKSPACE_REQUIRED_WHEN_ENABLED"
    );

    // Configuring while unpaired must NOT advertise workspace_read_native.
    let offline = svc
        .configure_native_exec(NativeExecConfigInput {
            enabled: true,
            workspace_id: Some("ws-r1".into()),
            workspace_root: Some(ws_canonical.to_string_lossy().into_owned()),
            cache_enabled: true,
            max_cache_bytes: Some(32 * 1024 * 1024),
            ..Default::default()
        })
        .unwrap();
    assert!(!offline.active_permissions.workspace_read_native);
    assert!(!offline
        .capabilities
        .iter()
        .any(|c| c == "workspace_read_native"));

    // Attach gateway runtime -> capability activates and revision bumps.
    let handler = svc
        .attach_gateway_runtime(
            "wss://gateway.aiagent.local:8443/v1/device/connect".into(),
            [7u8; 32],
            sample_driver_scope("ws-r1"),
            true,
        )
        .unwrap();
    let online = svc.snapshot().unwrap();
    assert_eq!(online.mode, "REAL_GATEWAY_RUNTIME");
    assert!(online.active_permissions.workspace_read_native);
    assert!(online
        .capabilities
        .iter()
        .any(|c| c == "workspace_read_native"));
    assert!(svc
        .query_gateway_receipt("intent-unknown")
        .unwrap()
        .contains(r#""sent":false"#));

    // While handler mutex is contended, configure_native_exec & resume fail closed with DISPATCH_IN_FLIGHT_RETRY,
    // while stop_local immediately cancels live_control without blocking!
    let (tx_locked, rx_locked) = std::sync::mpsc::channel();
    let (tx_release, rx_release) = std::sync::mpsc::channel();
    let handler_worker = Arc::clone(&handler);
    let worker = std::thread::spawn(move || {
        let guard = handler_worker.lock().unwrap();
        let ctrl = guard.control_handle();
        tx_locked.send(()).unwrap();
        rx_release.recv().unwrap();
        assert!(ctrl.is_cancelled());
        assert!(!ctrl.is_online_and_active());
    });

    rx_locked.recv().unwrap();
    assert_eq!(
        svc.configure_native_exec(NativeExecConfigInput {
            enabled: true,
            workspace_id: Some("ws-r1".into()),
            workspace_root: Some(ws_canonical.to_string_lossy().into_owned()),
            cache_enabled: false,
            max_cache_bytes: None,
            ..Default::default()
        })
        .unwrap_err()
        .code,
        "DISPATCH_IN_FLIGHT_RETRY"
    );
    svc.pause_local().unwrap();
    assert_eq!(
        svc.resume_local().unwrap_err().code,
        "DISPATCH_IN_FLIGHT_RETRY"
    );

    let stopped = svc.stop_local().unwrap();
    assert!(stopped.stopped);
    assert!(!stopped.active_permissions.workspace_read_native);
    tx_release.send(()).unwrap();
    worker.join().unwrap();

    // Revoke blocks further reconfiguration.
    svc.revoke_local().unwrap();
    assert_eq!(
        svc.configure_native_exec(NativeExecConfigInput {
            enabled: true,
            workspace_id: Some("ws-r1".into()),
            workspace_root: Some(ws_canonical.to_string_lossy().into_owned()),
            cache_enabled: true,
            max_cache_bytes: None,
            ..Default::default()
        })
        .unwrap_err()
        .code,
        "LOCAL_STOP_OR_REVOKED"
    );
}

#[test]
fn admitted_action_routes_through_agent_execute_and_enforces_stop() {
    let dir = TempDir::new().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();
    let fence = Fence {
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        restore_incarnation: Epoch(1),
        connection_generation: Epoch(1),
        goal_revision: Epoch(1),
        policy_revision: Epoch(1),
    };
    let ws = dir.path().join("ws-1");
    std::fs::create_dir_all(&ws).unwrap();

    svc.with_core(|c| {
        let req = ActionRequest::new(
            c.scope.clone(),
            fence.clone(),
            "intent-svc-1".into(),
            Epoch(1),
            Operation::BuildRun,
            Target::Build {
                workspace_id: "ws-1".into(),
            },
            b"cargo check".to_vec(),
        );
        let grant = mock_grant(&req, "g-1", 200);
        assert_eq!(
            c.execute_admitted_action(&req, &grant, None, 100),
            Decision::Denied("UNPAIRED")
        );

        c.policy.allow_mock_build = true;
        let cfg = CloudPairingConfig {
            endpoint: "wss://control.aiagent.example/ws".into(),
            ca_pin_sha256: "c".repeat(64),
            client_cert_present: true,
            tls_handshake_verified: true,
        };
        let adapters = LocalAdapters {
            build_root: Some(dir.path().to_path_buf()),
            ..Default::default()
        };
        assert_eq!(
            c.pair_cloud(cfg, fence, adapters).unwrap_err().code,
            "AUTHENTICATED_TRANSPORT_UNAVAILABLE"
        );
        let permit = make_start_permit(&req, &grant, "p-1", 200);
        assert_eq!(
            c.execute_admitted_action(&req, &grant, Some(permit), 100),
            Decision::Denied("UNPAIRED")
        );
        c.stopped = true;
        assert_eq!(
            c.execute_admitted_action(&req, &grant, None, 100),
            Decision::Denied("LOCAL_STOP_OR_REVOKED")
        );
    })
    .unwrap();
}

#[test]
fn audit_query_and_startup_preferences_persist() {
    let dir = TempDir::new().unwrap();
    let journal_path = dir.path().join("journal.db");
    {
        let svc = DeviceService::open_in(&journal_path).unwrap();
        let snap = svc
            .configure_startup_preferences(StartupPreferences {
                launch_at_login: true,
                background_resident: true,
                ..Default::default()
            })
            .unwrap();
        assert!(snap.startup_prefs.launch_at_login);
        assert!(snap.startup_prefs.background_resident);

        let res = svc
            .query_audit(&AuditQueryFilter {
                contains: Some("STARTUP_PREFS_UPDATED".into()),
                limit: Some(5),
                only_unresolved_unknown: false,
            })
            .unwrap();
        assert_eq!(res.audit_entries.len(), 1);
        assert_eq!(res.unresolved_unknown_count, 0);
    }

    let reopened = DeviceService::open_in(&journal_path).unwrap();
    let snap = reopened.snapshot().unwrap();
    assert!(snap.startup_prefs.launch_at_login);
    assert!(snap.startup_prefs.background_resident);
}

#[cfg(not(target_os = "windows"))]
#[test]
fn daemon_binary_refuses_non_windows_execution() {
    let bin = env!("CARGO_BIN_EXE_aiagent-device");
    let output = std::process::Command::new(bin).output().unwrap();
    assert!(
        !output.status.success(),
        "aiagent-device daemon must refuse non-Windows production execution"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("Windows only"),
        "expected clear Windows-only error message, got: {stderr}"
    );
}

#[test]
fn r7_qr_pairing_bundle_profile_bound_and_separate_from_pc_control_grant() {
    let dir = tempfile::tempdir().unwrap();
    let svc = DeviceService::open_in(&dir.path().join("journal.db")).unwrap();

    let key_hex = "11".repeat(32);
    let pairing_id = "22".repeat(16);
    let nonce_hex = "33".repeat(32);
    let token_hex = "44".repeat(32);
    let pin_hex = "ab".repeat(32);

    let json_bundle = serde_json::json!({
        "version": "3.0",
        "profileId": "profile-work-1",
        "pairUrl": "wss://gw.example.com/v1/device/pair",
        "connectUrl": "wss://gw.example.com/v1/device/connect",
        "tenantId": "tenant-1",
        "ownerUserId": "owner-1",
        "deviceIdentityId": "ident-1",
        "deviceId": "dev-1",
        "workspaceId": "ws-1",
        "taskId": "task-1",
        "serverVerifyingKeyHex": key_hex,
        "pairingIdHex": pairing_id,
        "nonceHex": nonce_hex,
        "issuedMs": 1000,
        "expiresMs": 60_000,
        "tokenHex": token_hex,
        "caPinSha256": pin_hex,
    })
    .to_string();

    // Valid profile-bound enrollment plan forces real_drivers_enabled = false (no implicit PC control grant)
    let plan = svc
        .prepare_profile_bound_enrollment(&json_bundle, Some("profile-work-1"), 2000)
        .expect("valid QR bundle must succeed");
    assert_eq!(plan.profile_id, "profile-work-1");
    assert_eq!(plan.ca_pin_sha256.as_deref(), Some(pin_hex.as_str()));
    assert!(!plan.request.real_drivers_enabled);

    // URI format also supported
    let uri_bundle = format!(
        "aiagent-pair://v1?profileId=profile-work-1&pairUrl=wss%3A%2F%2Fgw.example.com%2Fv1%2Fdevice%2Fpair&connectUrl=wss%3A%2F%2Fgw.example.com%2Fv1%2Fdevice%2Fconnect&tenantId=tenant-1&ownerUserId=owner-1&deviceIdentityId=ident-1&deviceId=dev-1&workspaceId=ws-1&taskId=task-1&serverVerifyingKeyHex={key_hex}&pairingIdHex={pairing_id}&nonceHex={nonce_hex}&issuedMs=1000&expiresMs=60000&tokenHex={token_hex}"
    );
    let uri_plan = svc
        .prepare_profile_bound_enrollment(&uri_bundle, Some("profile-work-1"), 2000)
        .expect("valid URI QR bundle must succeed");
    assert!(!uri_plan.request.real_drivers_enabled);

    // Mismatched profile fails closed
    let mismatch = svc
        .prepare_profile_bound_enrollment(&json_bundle, Some("profile-other"), 2000)
        .unwrap_err();
    assert_eq!(mismatch.code(), "PAIRING_PROFILE_MISMATCH");

    // Expired bundle fails closed
    let expired = svc
        .prepare_profile_bound_enrollment(&json_bundle, Some("profile-work-1"), 60_000)
        .unwrap_err();
    assert_eq!(expired.code(), "QR_PAIRING_BUNDLE_EXPIRED");

    // Bundle smuggling UI session tokens or realDriversEnabled fails closed
    let smuggled = serde_json::json!({
        "version": "3.0",
        "profileId": "profile-work-1",
        "pairUrl": "wss://gw.example.com/v1/device/pair",
        "connectUrl": "wss://gw.example.com/v1/device/connect",
        "tenantId": "tenant-1",
        "ownerUserId": "owner-1",
        "deviceIdentityId": "ident-1",
        "deviceId": "dev-1",
        "workspaceId": "ws-1",
        "taskId": "task-1",
        "serverVerifyingKeyHex": key_hex,
        "pairingIdHex": pairing_id,
        "nonceHex": nonce_hex,
        "issuedMs": 1000,
        "expiresMs": 60_000,
        "tokenHex": token_hex,
        "realDriversEnabled": true,
    })
    .to_string();
    assert_eq!(
        svc.prepare_profile_bound_enrollment(&smuggled, Some("profile-work-1"), 2000)
            .unwrap_err()
            .code(),
        "INVALID_QR_PAIRING_BUNDLE"
    );

    // Local E-stop blocks QR enrollment
    let _ = svc.stop_local().unwrap();
    let estop_err = svc
        .prepare_profile_bound_enrollment(&json_bundle, Some("profile-work-1"), 2000)
        .unwrap_err();
    assert_eq!(estop_err.code(), "LOCAL_STOP_OR_REVOKED");
}
