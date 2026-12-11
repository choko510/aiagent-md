//! R12-04: Windows Real-Process Product E2E integration tests.
//!
//! On Windows (`#[cfg(windows)]`), these tests spawn the real `aiagent-device.exe`
//! binary through the real `client-app-desktop` (`DevicePanelState`) launch path
//! and communicate over real Windows Named Pipes through `client-device-bridge`:
//!   (a) `UiOnly` default mode -> Agent is NOT launched, bridge disconnected.
//!   (b) Switch to `Unified` -> Agent IS launched via the real product launch function.
//!   (c) Real Named Pipe Handshake through `client-device-bridge` (lifecycle/status/policy verified).
//!   (d) Independent E-stop while normal IPC is saturated/stalled -> succeeds promptly over Estop pipe.
//!   (e) Switch back to `UiOnly` -> Agent terminates cleanly (process exits and pipes close).
//!   (f) Graceful shutdown (`UiClosing` + `shutdown_on_exit`) & restart -> no orphan/lock, handshake passes again.
//!   (g) Account switch & logout -> old/mismatched/default scopes blocked and session invalidated.
//!
//! On non-Windows (`#[cfg(not(windows))]`), compiles cleanly with zero clippy warnings and
//! zero `#[ignore]` tests while verifying the non-Windows platform-isolation & mode-transition contract.

#[cfg(windows)]
mod windows_real_process_e2e {
    use client_app_desktop::device_panel::{
        DesktopAgentLaunchMode, DesktopRuntimeLifecycleState, DevicePanelAction, DevicePanelState,
        LocalDeviceStatusBadge, LocalStopStatus,
    };
    use client_device_bridge::{
        AgentLaunchMode, BridgeError, LifecycleMode, PairingState, ProbeUiOnlyShutdownOutcome,
        RuntimeLifecycleState, TrustedShellAuthority, WindowsDeviceBridgeWorker,
        WindowsWorkerEvent,
    };
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, Mutex, MutexGuard, OnceLock};
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

    /// Serializes all real-process Named Pipe E2E tests because Windows Named Pipes
    /// (`\\.\pipe\aiagent-device-v1-<sid_hash>`) are scoped per OS user.
    static PIPE_TEST_MUTEX: Mutex<()> = Mutex::new(());
    static SIBLING_AGENT_READY: OnceLock<PathBuf> = OnceLock::new();

    const CONNECT_TIMEOUT: Duration = Duration::from_secs(12);
    const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(8);
    const POLL_STEP: Duration = Duration::from_millis(40);

    struct RealProcessTestEnv {
        _lock: MutexGuard<'static, ()>,
        temp_dir: PathBuf,
        cleanup_scopes: Vec<String>,
    }

    impl RealProcessTestEnv {
        fn enter(tag: &str) -> Self {
            let lock = PIPE_TEST_MUTEX
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            ensure_sibling_agent_binary();
            ensure_no_stray_daemon("");

            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("system clock after UNIX_EPOCH")
                .as_nanos();
            let temp_dir = std::env::temp_dir().join(format!(
                "aiagent-r12-04-e2e-{tag}-{}-{nanos}",
                std::process::id()
            ));
            std::fs::create_dir_all(&temp_dir).expect("create isolated temp dir");

            let journal_path = temp_dir.join("journal.db");
            let enrollment_path = temp_dir.join("enrollment.json");
            // SAFETY: Serialized by `PIPE_TEST_MUTEX`; no concurrent test threads modify env vars.
            unsafe {
                std::env::set_var("AIAGENT_DEVICE_JOURNAL_PATH", &journal_path);
                std::env::set_var("AIAGENT_DEVICE_ENROLLMENT_PATH", &enrollment_path);
            }

            Self {
                _lock: lock,
                temp_dir,
                cleanup_scopes: vec![String::new()],
            }
        }

        fn set_cleanup_scope(&mut self, scope: impl Into<String>) {
            let scope = scope.into();
            if !self.cleanup_scopes.iter().any(|s| s == &scope) {
                self.cleanup_scopes.push(scope);
            }
        }
    }

    impl Drop for RealProcessTestEnv {
        fn drop(&mut self) {
            for scope in self.cleanup_scopes.iter().rev() {
                if WindowsDeviceBridgeWorker::is_local_daemon_pipe_absent() {
                    break;
                }
                ensure_no_stray_daemon(scope);
            }
            // SAFETY: Serialized by `PIPE_TEST_MUTEX`; restoring env vars on test teardown.
            unsafe {
                std::env::remove_var("AIAGENT_DEVICE_JOURNAL_PATH");
                std::env::remove_var("AIAGENT_DEVICE_ENROLLMENT_PATH");
            }
            let _ = std::fs::remove_dir_all(&self.temp_dir);
        }
    }

    /// Ensures `aiagent-device.exe` exists beside the current test executable so
    /// `WindowsDeviceBridgeWorker::spawn` (the real product launch function) finds it.
    fn ensure_sibling_agent_binary() -> &'static Path {
        SIBLING_AGENT_READY.get_or_init(|| {
            let exe_dir = std::env::current_exe()
                .expect("resolve current_exe")
                .parent()
                .expect("current_exe parent dir")
                .to_path_buf();
            let target_sibling = exe_dir.join("aiagent-device.exe");

            // When AIAGENT_DEVICE_EXE is explicitly set (e.g. CI packaged release binary),
            // always refresh the sibling copy so we test that exact binary.
            if let Some(explicit) = std::env::var_os("AIAGENT_DEVICE_EXE") {
                let src = PathBuf::from(explicit);
                assert!(
                    src.exists(),
                    "AIAGENT_DEVICE_EXE points to missing binary: {}",
                    src.display()
                );
                if src != target_sibling {
                    std::fs::copy(&src, &target_sibling).unwrap_or_else(|e| {
                        panic!(
                            "failed to copy AIAGENT_DEVICE_EXE {} -> {}: {e}",
                            src.display(),
                            target_sibling.display()
                        )
                    });
                }
                return target_sibling;
            }

            if target_sibling.exists() {
                return target_sibling;
            }

            let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
            let candidates = [
                manifest_dir.join("../../dist/aiagent-windows-x86_64/aiagent-device.exe"),
                manifest_dir.join("../../target/release/aiagent-device.exe"),
                manifest_dir.join("../../target/debug/aiagent-device.exe"),
            ];
            for candidate in candidates {
                if candidate.exists() {
                    std::fs::copy(&candidate, &target_sibling).unwrap_or_else(|e| {
                        panic!(
                            "failed to copy {} -> {}: {e}",
                            candidate.display(),
                            target_sibling.display()
                        )
                    });
                    return target_sibling;
                }
            }

            panic!(
                "aiagent-device.exe not found next to test binary ({}) or in dist/target; \
                 build it with `cargo build --manifest-path client/Cargo.toml -p aiagent-device-service --bin aiagent-device --locked` \
                 or set AIAGENT_DEVICE_EXE",
                target_sibling.display()
            );
        })
    }

    fn mint_test_token() -> client_device_bridge::TrustedShellToken {
        let authority = TrustedShellAuthority::new_for_ui_shell(u64::from(std::process::id()));
        authority.mint_token()
    }

    fn ensure_no_stray_daemon(scope: &str) {
        let deadline = Instant::now() + SHUTDOWN_TIMEOUT;
        while Instant::now() < deadline {
            let outcome = WindowsDeviceBridgeWorker::probe_and_request_ui_only_shutdown(
                mint_test_token(),
                scope,
            );
            if matches!(
                outcome,
                ProbeUiOnlyShutdownOutcome::PipeNotFound | ProbeUiOnlyShutdownOutcome::Confirmed
            ) && wait_for_pipe_not_found(Duration::from_secs(3))
            {
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    fn wait_for_pipe_not_found(timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if WindowsDeviceBridgeWorker::is_local_daemon_pipe_absent() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        false
    }

    fn try_wait_until_panel_connected(
        panel: &mut DevicePanelState,
        ctx: &egui::Context,
        timeout: Duration,
    ) -> Result<(), String> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let _ = panel.drain_ui_events(ctx, 64);
            if panel.ipc_connected
                && panel.runtime_lifecycle_state == DesktopRuntimeLifecycleState::Unified
                && panel.pending_local_action.is_none()
            {
                return Ok(());
            }
            if panel.runtime_lifecycle_state == DesktopRuntimeLifecycleState::Failed {
                return Err(format!(
                    "device panel failed while starting Unified agent: {:?}",
                    panel.inline_error_message
                ));
            }
            std::thread::sleep(POLL_STEP);
        }
        Err(format!(
            "timed out waiting for Unified IPC connection (ipc_connected={}, lifecycle={:?}, pending={:?}, err={:?})",
            panel.ipc_connected,
            panel.runtime_lifecycle_state,
            panel.pending_local_action,
            panel.inline_error_message
        ))
    }

    fn wait_until_panel_connected(
        panel: &mut DevicePanelState,
        ctx: &egui::Context,
        timeout: Duration,
    ) {
        if let Err(err) = try_wait_until_panel_connected(panel, ctx, timeout) {
            panic!("{err}");
        }
    }

    fn wait_until_panel_ui_only_confirmed(
        panel: &mut DevicePanelState,
        ctx: &egui::Context,
        timeout: Duration,
    ) {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let _ = panel.drain_ui_events(ctx, 64);
            if !panel.ipc_connected
                && !panel.has_active_windows_worker()
                && panel.runtime_lifecycle_state == DesktopRuntimeLifecycleState::UiOnlyConfirmed
            {
                return;
            }
            std::thread::sleep(POLL_STEP);
        }
        panic!(
            "timed out waiting for UiOnlyConfirmed (ipc_connected={}, worker_active={}, lifecycle={:?}, err={:?})",
            panel.ipc_connected,
            panel.has_active_windows_worker(),
            panel.runtime_lifecycle_state,
            panel.inline_error_message
        );
    }

    fn wait_until_registered_owner(
        panel: &mut DevicePanelState,
        ctx: &egui::Context,
        expected_owner: &str,
        timeout: Duration,
    ) {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let _ = panel.drain_ui_events(ctx, 64);
            if panel.pending_local_action.is_none()
                && panel.account_binding.agent_registered_owner.as_deref() == Some(expected_owner)
            {
                return;
            }
            std::thread::sleep(POLL_STEP);
        }
        panic!(
            "timed out waiting for registered owner {expected_owner:?} (pending={:?}, owner={:?}, err={:?})",
            panel.pending_local_action,
            panel.account_binding.agent_registered_owner,
            panel.inline_error_message
        );
    }

    fn wait_until_pending_action_cleared(
        panel: &mut DevicePanelState,
        ctx: &egui::Context,
        timeout: Duration,
    ) {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let _ = panel.drain_ui_events(ctx, 64);
            if panel.pending_local_action.is_none() {
                return;
            }
            std::thread::sleep(POLL_STEP);
        }
        panic!(
            "timed out waiting for pending action {:?} to complete (err={:?})",
            panel.pending_local_action, panel.inline_error_message
        );
    }

    fn wait_for_worker_handshake_outcome(
        worker: &WindowsDeviceBridgeWorker,
        timeout: Duration,
    ) -> Result<client_device_bridge::DeviceStatusSnapshot, String> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            for ev in worker.try_drain_events(32) {
                match ev {
                    WindowsWorkerEvent::Connected { snapshot } => return Ok(*snapshot),
                    WindowsWorkerEvent::StartupFailed { message, .. } => return Err(message),
                    WindowsWorkerEvent::Disconnected { reason } => return Err(reason),
                    _ => {}
                }
            }
            std::thread::sleep(POLL_STEP);
        }
        Err("timed out waiting for WindowsDeviceBridgeWorker handshake outcome".to_string())
    }

    /// Scenarios (a), (b), (c), and (e):
    /// - (a) Default `UiOnly` mode never spawns `aiagent-device.exe` and leaves bridge disconnected.
    /// - (b) Switching to `Unified` spawns the real `aiagent-device.exe` via the real product launch path.
    /// - (c) Real Named Pipe Handshake through `client-device-bridge` verifies lifecycle, status, and policy capabilities.
    /// - (e) Switching back to `UiOnly` terminates `aiagent-device.exe` cleanly and closes Named Pipes.
    #[test]
    fn r12_04_ui_only_unified_launch_handshake_and_ui_only_shutdown() {
        let _env = RealProcessTestEnv::enter("lifecycle-handshake");
        let ctx = egui::Context::default();
        let mut panel = DevicePanelState::default();

        // (a) UiOnly mode -> Agent is NOT launched, bridge disconnected.
        assert_eq!(panel.launch_mode, DesktopAgentLaunchMode::UiOnly);
        assert!(panel.is_ui_only());
        assert!(!panel.agent_enabled);
        assert!(!panel.agent_spawn_attempted);
        assert!(!panel.ipc_connect_attempted);
        assert!(!panel.ipc_connected);
        assert!(!panel.has_active_windows_worker());
        assert_eq!(
            panel.runtime_lifecycle_state,
            DesktopRuntimeLifecycleState::UiOnlyConfirmed
        );
        assert!(matches!(
            WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::UiOnly, ""),
            Err(BridgeError::UiOnlyMode)
        ));
        assert_eq!(
            WindowsDeviceBridgeWorker::probe_and_request_ui_only_shutdown(mint_test_token(), ""),
            ProbeUiOnlyShutdownOutcome::PipeNotFound
        );
        assert_eq!(
            panel.trigger_trusted_shell_local_stop("r12-04-ui-only-check"),
            LocalStopStatus::OfflineNotRunning
        );
        assert!(!panel.agent_spawn_attempted);
        assert!(!panel.ipc_connected);

        // (b) Change to Unified -> Agent IS launched via the real product launch function.
        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::Unified,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("ConfigureLifecycle(Unified) should dispatch");
        assert!(panel.agent_enabled);
        assert!(panel.agent_spawn_attempted);
        assert!(panel.has_active_windows_worker());

        wait_until_panel_connected(&mut panel, &ctx, CONNECT_TIMEOUT);

        // (c) Real Named Pipe Handshake through `client-device-bridge` (version/status/capabilities).
        assert!(panel.ipc_connected);
        assert_eq!(
            panel.runtime_lifecycle_state,
            DesktopRuntimeLifecycleState::Unified
        );
        assert_eq!(panel.local_status, LocalDeviceStatusBadge::Unpaired);

        // Verify direct snapshot fields returned by the real bridge handshake on an attached worker.
        let mut observer = WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, "")
            .expect("attach observer bridge worker");
        let snapshot = wait_for_worker_handshake_outcome(&observer, CONNECT_TIMEOUT)
            .expect("real Named Pipe handshake should succeed");
        assert_eq!(snapshot.lifecycle_mode, LifecycleMode::Unified);
        assert_eq!(
            snapshot.runtime_lifecycle_state,
            RuntimeLifecycleState::Unified
        );
        assert_eq!(snapshot.pairing_state, PairingState::Unpaired);
        assert!(
            snapshot.updated_at_epoch_ms > 0,
            "handshake snapshot must carry a valid server timestamp"
        );
        assert!(
            !snapshot.local_policy.allow_file_write
                && !snapshot.local_policy.allow_desktop_input_opt_in
                && !snapshot.local_policy.allow_screen_capture_opt_in,
            "default fail-safe local policy must keep mutating/capture capabilities disabled"
        );
        observer.shutdown();

        // Refresh snapshot through the product DevicePanelState over the live Named Pipe.
        panel
            .apply_local_action(DevicePanelAction::RefreshSnapshot)
            .expect("RefreshSnapshot should dispatch");
        wait_until_pending_action_cleared(&mut panel, &ctx, CONNECT_TIMEOUT);
        assert!(panel.ipc_connected);
        assert!(panel.inline_error_message.is_none());

        // (e) Switch back to UiOnly -> Agent terminates cleanly (process exits and pipes close).
        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::UiOnly,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("ConfigureLifecycle(UiOnly) should dispatch");
        wait_until_panel_ui_only_confirmed(&mut panel, &ctx, SHUTDOWN_TIMEOUT);

        assert!(!panel.ipc_connected);
        assert!(!panel.has_active_windows_worker());
        assert_eq!(panel.local_status, LocalDeviceStatusBadge::Offline);
        assert_eq!(
            WindowsDeviceBridgeWorker::probe_and_request_ui_only_shutdown(mint_test_token(), ""),
            ProbeUiOnlyShutdownOutcome::PipeNotFound
        );
        assert_eq!(
            panel.trigger_trusted_shell_local_stop("r12-04-post-ui-only-check"),
            LocalStopStatus::OfflineNotRunning
        );
    }

    /// Scenario (d): Independent E-stop while normal IPC is saturated/blocked.
    ///
    /// Saturates both the product worker's FIFO command queue and the main Named Pipe
    /// with continuous snapshot requests, then invokes Trusted Shell Emergency Stop
    /// over the independent Estop Named Pipe (`\\.\pipe\aiagent-device-estop-v1-<sid_hash>`)
    /// and asserts it succeeds promptly without waiting for the main IPC queue.
    #[test]
    fn r12_04_independent_estop_succeeds_promptly_while_main_ipc_saturated() {
        let _env = RealProcessTestEnv::enter("independent-estop");
        let ctx = egui::Context::default();
        let mut panel = DevicePanelState::default();

        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::Unified,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("launch Unified agent");
        wait_until_panel_connected(&mut panel, &ctx, CONNECT_TIMEOUT);

        // Start a secondary main-pipe saturation worker on a background thread and wait for
        // explicit readiness proving it has connected and begun issuing `refresh_snapshot()` calls.
        let keep_flooding = Arc::new(AtomicBool::new(true));
        let flood_flag = Arc::clone(&keep_flooding);
        let (flood_ready_tx, flood_ready_rx) = std::sync::mpsc::channel::<Result<(), String>>();
        let flood_handle = std::thread::spawn(move || {
            let mut worker = match WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, "") {
                Ok(w) => w,
                Err(err) => {
                    let _ = flood_ready_tx.send(Err(format!("spawn flood worker failed: {err}")));
                    return;
                }
            };
            if let Err(err) = wait_for_worker_handshake_outcome(&worker, CONNECT_TIMEOUT) {
                worker.shutdown();
                let _ = flood_ready_tx.send(Err(format!("flood worker handshake failed: {err}")));
                return;
            }
            let _ = worker.refresh_snapshot();
            let _ = flood_ready_tx.send(Ok(()));
            while flood_flag.load(Ordering::Relaxed) {
                let _ = worker.refresh_snapshot();
                let _ = worker.try_drain_events(16);
                std::thread::sleep(Duration::from_millis(5));
            }
            worker.shutdown();
        });

        match flood_ready_rx.recv_timeout(CONNECT_TIMEOUT) {
            Ok(Ok(())) => {}
            Ok(Err(err)) => {
                keep_flooding.store(false, Ordering::Relaxed);
                let _ = flood_handle.join();
                panic!("background flood worker failed to start: {err}");
            }
            Err(err) => {
                keep_flooding.store(false, Ordering::Relaxed);
                let _ = flood_handle.join();
                panic!("timed out waiting for background flood worker readiness: {err}");
            }
        }

        // Also saturate the primary panel worker's FIFO queue with back-to-back main IPC requests.
        for _ in 0..24 {
            let _ = panel.apply_local_action(DevicePanelAction::RefreshSnapshot);
        }

        // Invoke Emergency Stop over the dedicated out-of-band Estop Named Pipe.
        let estop_start = Instant::now();
        let stop_outcome =
            panel.trigger_trusted_shell_local_stop("r12-04-independent-estop-under-load");
        let estop_elapsed = estop_start.elapsed();

        keep_flooding.store(false, Ordering::Relaxed);
        let _ = flood_handle.join();

        match stop_outcome {
            LocalStopStatus::Stopped {
                stopped_at_epoch_ms,
                preempted_lease,
            } => {
                assert!(stopped_at_epoch_ms > 0, "stop ack must carry timestamp");
                assert!(preempted_lease, "independent estop must preempt lease");
            }
            other => panic!("expected LocalStopStatus::Stopped from Estop pipe, got {other:?}"),
        }
        assert!(
            estop_elapsed < Duration::from_millis(1_500),
            "independent E-stop must complete promptly without waiting on main IPC (took {estop_elapsed:?})"
        );
        assert_eq!(panel.local_status, LocalDeviceStatusBadge::Stopped);

        // Cleanly tear down the daemon via UiOnly.
        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::UiOnly,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("UiOnly shutdown after estop");
        wait_until_panel_ui_only_confirmed(&mut panel, &ctx, SHUTDOWN_TIMEOUT);
    }

    /// Scenario (f): Graceful shutdown & restart (clean exit, no orphan/lock, restart succeeds
    /// and Named Pipe handshake passes again using the same journal path).
    #[test]
    fn r12_04_graceful_shutdown_and_restart_without_orphan_or_lock() {
        let _env = RealProcessTestEnv::enter("shutdown-restart");
        let ctx = egui::Context::default();

        // First boot in Unified mode.
        let mut panel1 = DevicePanelState::default();
        panel1
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::Unified,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("first Unified launch");
        wait_until_panel_connected(&mut panel1, &ctx, CONNECT_TIMEOUT);

        // Graceful UI shutdown sequence (`UiClosing(keep_in_tray=false)` + `shutdown_on_exit`).
        panel1.notify_ui_closing("r12-04-ui-instance-1", false);
        panel1.shutdown_on_exit();
        assert!(!panel1.ipc_connected);
        assert!(!panel1.has_active_windows_worker());
        assert!(
            wait_for_pipe_not_found(SHUTDOWN_TIMEOUT),
            "daemon pipe must close cleanly after graceful UI shutdown (no orphan/lock)"
        );

        // Brief settle so the exiting daemon process finishes releasing its SingleInstanceGuard
        // after closing the Named Pipe, with a bounded retry in case of an OS process-exit race.
        std::thread::sleep(Duration::from_millis(250));

        // Restart with a fresh DevicePanelState against the exact same journal & SingleInstanceGuard.
        let mut panel2 = DevicePanelState::default();
        let mut last_restart_err = None;
        for attempt in 0..3 {
            panel2 = DevicePanelState::default();
            panel2
                .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                    mode: DesktopAgentLaunchMode::Unified,
                    keep_in_tray_on_close: false,
                    autostart_on_login: false,
                })
                .expect("second Unified launch after clean shutdown");
            match try_wait_until_panel_connected(&mut panel2, &ctx, CONNECT_TIMEOUT) {
                Ok(()) => {
                    last_restart_err = None;
                    break;
                }
                Err(err) => {
                    panel2.shutdown_on_exit();
                    last_restart_err = Some(err);
                    if attempt < 2 {
                        std::thread::sleep(Duration::from_millis(250));
                    }
                }
            }
        }
        if let Some(err) = last_restart_err {
            panic!("restart after clean shutdown failed after retries: {err}");
        }
        assert!(panel2.ipc_connected);
        assert_eq!(
            panel2.runtime_lifecycle_state,
            DesktopRuntimeLifecycleState::Unified
        );

        panel2
            .apply_local_action(DevicePanelAction::RefreshSnapshot)
            .expect("RefreshSnapshot after restart");
        wait_until_pending_action_cleared(&mut panel2, &ctx, CONNECT_TIMEOUT);
        assert!(panel2.inline_error_message.is_none());

        // Clean UiOnly shutdown after restart verification.
        panel2
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::UiOnly,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("UiOnly shutdown after restart");
        wait_until_panel_ui_only_confirmed(&mut panel2, &ctx, SHUTDOWN_TIMEOUT);
    }

    /// Scenario (g): Account switch & logout -> old/mismatched/default scopes are blocked
    /// by the real daemon handshake and logout invalidates the active UI bridge session.
    #[test]
    fn r12_04_account_switch_and_logout_invalidate_old_session() {
        let mut env = RealProcessTestEnv::enter("account-switch-logout");
        let ctx = egui::Context::default();
        let mut panel = DevicePanelState::default();

        let scope_a = "https://spaces.example.com|tenant-a|user-alpha|dev-e2e|id-alpha";
        let scope_b = "https://spaces.example.com|tenant-b|user-beta|dev-e2e|id-beta";

        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::Unified,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("launch Unified agent");
        wait_until_panel_connected(&mut panel, &ctx, CONNECT_TIMEOUT);

        // Bind UI identity & daemon to Account A.
        panel.sync_ui_identity(
            Some(scope_a.to_string()),
            Some("https://spaces.example.com".to_string()),
        );
        env.set_cleanup_scope(scope_a);
        panel
            .apply_local_action(DevicePanelAction::SwitchAccountScope {
                account_scope: scope_a.to_string(),
            })
            .expect("SwitchAccountScope -> scope_a");
        wait_until_registered_owner(&mut panel, &ctx, "user-alpha", CONNECT_TIMEOUT);
        assert!(
            panel.inline_error_message.is_none(),
            "scope_a switch should succeed, got {:?}",
            panel.inline_error_message
        );

        // Forbidden `"default"` sentinel scope must be rejected by real daemon handshake.
        let mut default_probe =
            WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, "default")
                .expect("spawn probe worker for default sentinel");
        let default_res = wait_for_worker_handshake_outcome(&default_probe, CONNECT_TIMEOUT);
        default_probe.shutdown();
        assert!(
            default_res.is_err(),
            "forbidden 'default' scope must be rejected by real daemon handshake"
        );

        // Mismatched Account B scope must be rejected while Account A is active.
        let mut wrong_b_probe = WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, scope_b)
            .expect("spawn probe worker for scope_b");
        let wrong_b_res = wait_for_worker_handshake_outcome(&wrong_b_probe, CONNECT_TIMEOUT);
        wrong_b_probe.shutdown();
        assert!(
            wrong_b_res.is_err(),
            "mismatched scope_b must be rejected while scope_a is active"
        );

        // Switch UI identity & daemon to Account B (clears stale owner projection and
        // dispatches SwitchAccountScope through the real product sync_ui_identity path).
        env.set_cleanup_scope(scope_b);
        panel.sync_ui_identity(
            Some(scope_b.to_string()),
            Some("https://spaces.example.com".to_string()),
        );
        wait_until_registered_owner(&mut panel, &ctx, "user-beta", CONNECT_TIMEOUT);
        assert!(
            panel.inline_error_message.is_none(),
            "scope_b switch should succeed, got {:?}",
            panel.inline_error_message
        );

        // Old Account A scope is now blocked/invalidated on handshake.
        let mut stale_a_probe = WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, scope_a)
            .expect("spawn probe worker for stale scope_a");
        let stale_a_res = wait_for_worker_handshake_outcome(&stale_a_probe, CONNECT_TIMEOUT);
        stale_a_probe.shutdown();
        assert!(
            stale_a_res.is_err(),
            "stale scope_a must be rejected after switching to scope_b"
        );

        // New Account B scope passes handshake cleanly.
        let mut valid_b_probe = WindowsDeviceBridgeWorker::spawn(AgentLaunchMode::Unified, scope_b)
            .expect("spawn probe worker for active scope_b");
        let valid_b_snap = wait_for_worker_handshake_outcome(&valid_b_probe, CONNECT_TIMEOUT)
            .expect("active scope_b handshake must succeed");
        assert_eq!(valid_b_snap.account_scope, scope_b);
        valid_b_probe.shutdown();

        // Simulate UI logout -> tears down active IPC worker and purges all cached identity/state.
        panel.account_binding.ui_account_id = Some("user-beta".to_string());
        panel.account_binding.ui_server_origin = Some("https://spaces.example.com".to_string());
        panel.purge_on_logout();
        assert!(!panel.ipc_connected);
        assert!(!panel.has_active_windows_worker());
        assert!(panel.account_binding.ui_account_id.is_none());
        assert!(panel.account_binding.ui_server_origin.is_none());
        assert!(panel.account_binding.agent_registered_owner.is_none());
        assert!(panel.local_device_id.is_none());
        assert!(panel.advertised_capabilities.is_empty());

        // Verify fail-closed UI mismatch guard blocks mutating local actions when accounts diverge.
        panel.account_binding.ui_account_id = Some("user-gamma".to_string());
        panel.account_binding.agent_registered_owner = Some("user-beta".to_string());
        assert!(panel.account_origin_mismatch().is_some());
        assert!(
            panel
                .apply_local_action(DevicePanelAction::PauseLocal)
                .is_err(),
            "mutating local action must be blocked on account mismatch"
        );

        // Confirm clean daemon shutdown using the active scope_b.
        assert_eq!(
            WindowsDeviceBridgeWorker::probe_and_request_ui_only_shutdown(
                mint_test_token(),
                scope_b
            ),
            ProbeUiOnlyShutdownOutcome::Confirmed
        );
    }
}

#[cfg(not(windows))]
mod non_windows_platform_isolation_contract {
    use client_app_desktop::device_panel::{
        DesktopAgentLaunchMode, DesktopRuntimeLifecycleState, DevicePanelAction, DevicePanelState,
        LocalDeviceStatusBadge, LocalStopStatus,
    };

    /// Verifies on non-Windows targets that `DevicePanelState` enforces default-off `UiOnly`,
    /// fail-closed mode/autostart transitions, fail-closed Emergency Stop, and logout/account-switch
    /// invalidation without any Windows Named Pipe or device-service dependency.
    #[test]
    fn r12_04_non_windows_platform_isolation_and_lifecycle_contract() {
        let mut panel = DevicePanelState::default();

        // (a) Default UiOnly invariants.
        assert_eq!(panel.launch_mode, DesktopAgentLaunchMode::UiOnly);
        assert!(panel.is_ui_only());
        assert!(!panel.agent_enabled);
        assert!(!panel.agent_spawn_attempted);
        assert!(!panel.ipc_connected);
        assert_eq!(
            panel.runtime_lifecycle_state,
            DesktopRuntimeLifecycleState::UiOnlyConfirmed
        );
        assert_eq!(
            panel.trigger_trusted_shell_local_stop("r12-04-non-windows-ui-only"),
            LocalStopStatus::OfflineNotRunning
        );

        // Autostart in UiOnly is rejected fail-closed.
        assert!(
            panel
                .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                    mode: DesktopAgentLaunchMode::UiOnly,
                    keep_in_tray_on_close: false,
                    autostart_on_login: true,
                })
                .is_err()
        );

        // (b)/(e) Switching to Unified and back to UiOnly never fakes a Windows IPC connection.
        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::Unified,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("Unified mode transition");
        assert!(panel.agent_enabled);
        assert!(!panel.ipc_connected);
        assert!(matches!(
            panel.trigger_trusted_shell_local_stop("r12-04-non-windows-unreachable"),
            LocalStopStatus::Unreachable { .. }
        ));

        panel
            .apply_local_action(DevicePanelAction::ConfigureLifecycle {
                mode: DesktopAgentLaunchMode::UiOnly,
                keep_in_tray_on_close: false,
                autostart_on_login: false,
            })
            .expect("UiOnly mode transition");
        assert!(!panel.agent_enabled);
        assert!(!panel.ipc_connected);
        assert_eq!(panel.local_status, LocalDeviceStatusBadge::Offline);
        assert_eq!(
            panel.runtime_lifecycle_state,
            DesktopRuntimeLifecycleState::UiOnlyConfirmed
        );

        // (g) Account mismatch guard & logout purge contract.
        panel.sync_ui_identity(
            Some("user-alpha".to_string()),
            Some("https://spaces.example.com".to_string()),
        );
        panel.account_binding.agent_registered_owner = Some("user-beta".to_string());
        assert!(panel.account_origin_mismatch().is_some());
        assert!(
            panel
                .apply_local_action(DevicePanelAction::PauseLocal)
                .is_err()
        );

        panel.purge_on_logout();
        assert!(panel.account_binding.ui_account_id.is_none());
        assert!(panel.account_binding.ui_server_origin.is_none());
        assert!(panel.account_binding.agent_registered_owner.is_none());
        assert!(!panel.ipc_connected);
    }
}
