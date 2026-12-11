//! Production Windows Device Service daemon binary (`aiagent-device`).
//!
//! Explicitly refuses non-Windows production execution while the library crate
//! remains cross-platform testable on Linux and Windows.

#[cfg(not(target_os = "windows"))]
fn main() -> std::process::ExitCode {
    eprintln!(
        "ERROR: aiagent-device daemon is supported on Windows only. \
         Non-Windows production execution is refused by product policy."
    );
    std::process::ExitCode::from(2)
}

#[cfg(target_os = "windows")]
fn main() -> std::process::ExitCode {
    use aiagent_device_ipc::{
        parse_agent_cli_args, LifecycleMode, NamedPipeServer, WindowsEstopPipeListener,
        WindowsShutdownEvent, AGENT_CLI_USAGE,
    };
    use aiagent_device_service::{
        default_journal_path, DataMigrator, DeviceIpcServer, DeviceService,
        InteractiveSessionGuard, LifecycleConfig, LifecycleManager, PlatformAutostartBackend,
        SingleInstanceGuard,
    };
    use std::path::Path;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    // 0. Parse CLI arguments using the single source of truth in aiagent-device-ipc (R11-01).
    let mode = match parse_agent_cli_args(std::env::args().skip(1)) {
        Ok(m) => m,
        Err(err) => {
            eprintln!("ERROR: {err}. {AGENT_CLI_USAGE}");
            return std::process::ExitCode::from(2);
        }
    };

    let journal_path = match default_journal_path() {
        Ok(p) => p,
        Err(err) => {
            eprintln!("FATAL: failed to resolve journal path: {err}");
            return std::process::ExitCode::from(1);
        }
    };
    let data_dir = journal_path.parent().unwrap_or_else(|| Path::new("."));

    // 1. Acquire SingleInstanceGuard once and hold it continuously through migration and
    //    DeviceService startup (zero release/re-acquire TOCTOU gap).
    let startup_guard = match SingleInstanceGuard::acquire(&journal_path) {
        Ok(g) => g,
        Err(err) => {
            eprintln!("FATAL: single-instance guard rejected launch: {err}");
            return std::process::ExitCode::from(1);
        }
    };

    // 2. Run versioned, idempotent, fail-closed data migration in-place while holding guard.
    if let Err(err) = DataMigrator::migrate_if_needed(data_dir, None) {
        eprintln!("FATAL: data migration failed closed: {err}");
        return std::process::ExitCode::from(1);
    }

    let session_guard = Arc::new(InteractiveSessionGuard::os_default());

    // 3. Hand off the already-acquired SingleInstanceGuard and InteractiveSessionGuard directly
    //    into DeviceService without releasing the lock.
    let service = match DeviceService::open_in_with_guard(
        &journal_path,
        startup_guard,
        Arc::clone(&session_guard),
    ) {
        Ok(svc) => Arc::new(svc),
        Err(err) => {
            eprintln!("FATAL: failed to start aiagent-device service: {err}");
            return std::process::ExitCode::from(1);
        }
    };

    // 4. Hydrate LifecycleManager from persisted StartupPreferences (R11-01 / R11-02).
    let persisted_prefs = service
        .snapshot()
        .map(|s| s.startup_prefs)
        .unwrap_or_default();
    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode,
            persist_in_background_on_ui_close: persisted_prefs.background_resident
                || matches!(mode, LifecycleMode::Headless),
            autostart_on_login: persisted_prefs.launch_at_login,
        },
        Arc::new(PlatformAutostartBackend),
        std::env::current_exe().ok(),
    )));

    // 5. Create shared shutdown event + flag so UiOnly / UiClosing / ShutdownService / Ctrl+C
    //    all wake overlapped pipe I/O immediately and exit cleanly.
    let shutdown_event = match WindowsShutdownEvent::new() {
        Ok(ev) => Arc::new(ev),
        Err(err) => {
            eprintln!("FATAL: failed to create Windows shutdown event: {err}");
            return std::process::ExitCode::from(1);
        }
    };
    let shutdown_flag = Arc::new(AtomicBool::new(false));
    let shutdown_event_cb = Arc::clone(&shutdown_event);
    let ipc_server = Arc::new(
        DeviceIpcServer::new(
            Arc::clone(&service),
            Arc::clone(&lifecycle),
            Arc::clone(&session_guard),
            std::process::id(),
        )
        .with_shutdown_signal(
            Arc::clone(&shutdown_flag),
            Some(Arc::new(move || {
                shutdown_event_cb.signal();
            })),
        ),
    );

    // 6. Bind BOTH Main IPC Named Pipe and Dedicated Emergency Stop Named Pipe BEFORE
    //    starting enrolled WSS autostart (R11-01 / R11-03).
    let main_listener =
        match NamedPipeServer::bind_current_user_with_shutdown(Arc::clone(&shutdown_event)) {
            Ok(l) => Some(l),
            Err(err) => {
                eprintln!("WARN: initial Main Named Pipe bind failed (will retry): {err}");
                None
            }
        };
    let estop_listener = match WindowsEstopPipeListener::bind_current_user_with_shutdown(
        Arc::clone(&shutdown_event),
    ) {
        Ok(l) => Some(l),
        Err(err) => {
            eprintln!("WARN: initial Estop Named Pipe bind failed (will retry): {err}");
            None
        }
    };
    let both_pipes_bound = main_listener.is_some() && estop_listener.is_some();

    // 7. Spawn Dedicated Emergency Stop Named Pipe listener thread (independent of Main IPC).
    let estop_shutdown = Arc::clone(&shutdown_flag);
    let estop_shutdown_ev = Arc::clone(&shutdown_event);
    let estop_server_ref = Arc::clone(&ipc_server);
    let estop_handle = service.emergency_stop_handle();
    let estop_thread = std::thread::Builder::new()
        .name("aiagent-device-estop-ipc".to_owned())
        .spawn(move || {
            let mut active_listener = estop_listener;
            let mut consecutive_bind_failures: u32 = 0;
            while !estop_shutdown.load(Ordering::SeqCst) {
                let mut listener = match active_listener.take() {
                    Some(l) => {
                        consecutive_bind_failures = 0;
                        l
                    }
                    None => match WindowsEstopPipeListener::bind_current_user_with_shutdown(
                        Arc::clone(&estop_shutdown_ev),
                    ) {
                        Ok(l) => {
                            consecutive_bind_failures = 0;
                            l
                        }
                        Err(err) => {
                            consecutive_bind_failures =
                                consecutive_bind_failures.saturating_add(1);
                            if !estop_shutdown.load(Ordering::SeqCst) {
                                eprintln!(
                                    "WARN: Estop Named Pipe bind failed (attempt {consecutive_bind_failures}): {err}"
                                );
                                if consecutive_bind_failures >= 10 {
                                    estop_handle.trigger();
                                }
                                let backoff_ms =
                                    (200u64 * u64::from(consecutive_bind_failures)).min(2000);
                                std::thread::sleep(Duration::from_millis(backoff_ms));
                            }
                            continue;
                        }
                    },
                };

                while !estop_shutdown.load(Ordering::SeqCst) {
                    match listener.accept() {
                        Ok(stream) => {
                            let srv = Arc::clone(&estop_server_ref);
                            let _ = std::thread::Builder::new()
                                .name("aiagent-device-estop-conn".to_owned())
                                .spawn(move || {
                                    let _ = WindowsEstopPipeListener::handle_estop_stream(
                                        stream,
                                        move |req, _peer_pid| {
                                            srv.handle_emergency_stop_request(&req)
                                        },
                                    );
                                });
                        }
                        Err(aiagent_device_ipc::IpcError::Cancelled) => break,
                        Err(err) => {
                            if !estop_shutdown.load(Ordering::SeqCst) {
                                eprintln!("WARN: Estop Named Pipe accept failed: {err}");
                                std::thread::sleep(Duration::from_millis(100));
                            }
                        }
                    }
                }
            }
        });

    // 8. Spawn Main Multi-Instance Named Pipe IPC server loop.
    let pipe_shutdown = Arc::clone(&shutdown_flag);
    let pipe_shutdown_ev = Arc::clone(&shutdown_event);
    let pipe_server_ref = Arc::clone(&ipc_server);
    let pipe_estop = service.emergency_stop_handle();
    let ipc_thread = std::thread::Builder::new()
        .name("aiagent-device-ipc".to_owned())
        .spawn(move || {
            let mut active_listener = main_listener;
            let mut consecutive_bind_failures: u32 = 0;
            while !pipe_shutdown.load(Ordering::SeqCst) {
                let mut listener = match active_listener.take() {
                    Some(l) => {
                        consecutive_bind_failures = 0;
                        l
                    }
                    None => match NamedPipeServer::bind_current_user_with_shutdown(Arc::clone(
                        &pipe_shutdown_ev,
                    )) {
                        Ok(l) => {
                            consecutive_bind_failures = 0;
                            l
                        }
                        Err(err) => {
                            consecutive_bind_failures =
                                consecutive_bind_failures.saturating_add(1);
                            if !pipe_shutdown.load(Ordering::SeqCst) {
                                eprintln!(
                                    "WARN: Named Pipe bind failed (attempt {consecutive_bind_failures}): {err}"
                                );
                                if consecutive_bind_failures >= 10 {
                                    pipe_estop.trigger();
                                }
                                let backoff_ms =
                                    (200u64 * u64::from(consecutive_bind_failures)).min(2000);
                                std::thread::sleep(Duration::from_millis(backoff_ms));
                            }
                            continue;
                        }
                    },
                };

                while !pipe_shutdown.load(Ordering::SeqCst) {
                    match listener.accept() {
                        Ok(mut stream) => {
                            let server_conn = Arc::clone(&pipe_server_ref);
                            let _ = std::thread::Builder::new()
                                .name("aiagent-device-ipc-conn".to_owned())
                                .spawn(move || {
                                    let _ = server_conn.serve_connection(&mut stream);
                                });
                        }
                        Err(aiagent_device_ipc::IpcError::Cancelled) => break,
                        Err(err) => {
                            if !pipe_shutdown.load(Ordering::SeqCst) {
                                eprintln!("WARN: Named Pipe accept failed: {err}");
                                std::thread::sleep(Duration::from_millis(200));
                            }
                        }
                    }
                }
            }
        });

    // 9. Start enrolled WSS autostart ONLY AFTER both IPC pipes are bound and listening.
    let can_autostart_wss = service
        .snapshot()
        .map(|s| {
            InteractiveSessionGuard::ensure_restart_autostart_safe(
                s.stopped,
                s.revoked,
                s.unknown_count,
            )
            .is_ok()
        })
        .unwrap_or(false);
    if both_pipes_bound && can_autostart_wss {
        service.try_autostart_enrolled_wss();
    } else if !both_pipes_bound && can_autostart_wss {
        eprintln!(
            "WARN: skipping enrolled WSS autostart because Main or Estop Named Pipe failed initial bind"
        );
    }

    // 10. Wait until either Ctrl+C or an IPC-triggered ordered shutdown (UiOnly/UiClosing/ShutdownService).
    let rt = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(rt) => rt,
        Err(err) => {
            eprintln!("FATAL: failed to build signal runtime: {err}");
            shutdown_flag.store(true, Ordering::SeqCst);
            shutdown_event.signal();
            service.shutdown_wss_runtime();
            return std::process::ExitCode::from(1);
        }
    };

    let wait_flag = Arc::clone(&shutdown_flag);
    rt.block_on(async move {
        let poll_shutdown = async {
            while !wait_flag.load(Ordering::SeqCst) {
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        };
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {}
            _ = poll_shutdown => {}
        }
    });

    shutdown_flag.store(true, Ordering::SeqCst);
    shutdown_event.signal();
    service.shutdown_wss_runtime();

    if let Ok(handle) = estop_thread {
        let _ = handle.join();
    }
    if let Ok(handle) = ipc_thread {
        let _ = handle.join();
    }

    std::process::ExitCode::SUCCESS
}
