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
    use aiagent_device_ipc::{LifecycleMode, NamedPipeServer};
    use aiagent_device_service::{
        default_journal_path, DataMigrator, DeviceIpcServer, DeviceService,
        InteractiveSessionGuard, LifecycleConfig, LifecycleManager, PlatformAutostartBackend,
        SingleInstanceGuard,
    };
    use std::path::Path;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, Mutex};

    let mut mode = LifecycleMode::Headless;
    for arg in std::env::args().skip(1) {
        match arg.as_str() {
            "--headless" => mode = LifecycleMode::Headless,
            "--unified" => mode = LifecycleMode::Unified,
            other => {
                eprintln!(
                    "ERROR: unsupported argument '{other}'. Usage: aiagent-device [--headless | --unified]"
                );
                return std::process::ExitCode::from(2);
            }
        }
    }

    let journal_path = match default_journal_path() {
        Ok(p) => p,
        Err(err) => {
            eprintln!("FATAL: failed to resolve journal path: {err}");
            return std::process::ExitCode::from(1);
        }
    };
    let data_dir = journal_path.parent().unwrap_or_else(|| Path::new("."));

    // 1. Acquire SingleInstanceGuard first to prevent concurrent migration/journal races,
    //    then release right before DeviceService::open_in re-acquires it atomically.
    {
        let _startup_guard = match SingleInstanceGuard::acquire(&journal_path) {
            Ok(g) => g,
            Err(err) => {
                eprintln!("FATAL: single-instance guard rejected launch: {err}");
                return std::process::ExitCode::from(1);
            }
        };

        // 2. Run versioned, idempotent, fail-closed data migration in-place.
        if let Err(err) = DataMigrator::migrate_if_needed(data_dir, None) {
            eprintln!("FATAL: data migration failed closed: {err}");
            return std::process::ExitCode::from(1);
        }
    }

    // 3. Open DeviceService (re-acquires SingleInstanceGuard for lifetime of service).
    let service = match DeviceService::open_in(&journal_path) {
        Ok(svc) => Arc::new(svc),
        Err(err) => {
            eprintln!("FATAL: failed to start aiagent-device service: {err}");
            return std::process::ExitCode::from(1);
        }
    };

    let lifecycle = Arc::new(Mutex::new(LifecycleManager::new(
        LifecycleConfig {
            mode,
            persist_in_background_on_ui_close: matches!(mode, LifecycleMode::Headless),
            autostart_on_login: false,
        },
        Arc::new(PlatformAutostartBackend),
        std::env::current_exe().ok(),
    )));
    let session_guard = Arc::new(InteractiveSessionGuard::os_default());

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
    if can_autostart_wss {
        service.try_autostart_enrolled_wss();
    }

    // 4. Bind dedicated per-user Windows Named Pipe IPC server loop.
    let ipc_server = Arc::new(DeviceIpcServer::new(
        Arc::clone(&service),
        Arc::clone(&lifecycle),
        Arc::clone(&session_guard),
        std::process::id(),
    ));
    let shutdown_flag = Arc::new(AtomicBool::new(false));
    let pipe_shutdown = Arc::clone(&shutdown_flag);
    let pipe_server_ref = Arc::clone(&ipc_server);

    let _ipc_thread = std::thread::Builder::new()
        .name("aiagent-device-ipc".to_owned())
        .spawn(move || {
            while !pipe_shutdown.load(Ordering::SeqCst) {
                match NamedPipeServer::bind_current_user() {
                    Ok(mut listener) => match listener.accept() {
                        Ok(mut stream) => {
                            let _ = pipe_server_ref.serve_connection(&mut stream);
                        }
                        Err(err) => {
                            if !pipe_shutdown.load(Ordering::SeqCst) {
                                eprintln!("WARN: Named Pipe accept failed: {err}");
                                std::thread::sleep(std::time::Duration::from_millis(200));
                            }
                        }
                    },
                    Err(err) => {
                        if !pipe_shutdown.load(Ordering::SeqCst) {
                            eprintln!("FATAL: Named Pipe bind failed: {err}");
                        }
                        break;
                    }
                }
            }
        });

    let rt = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(rt) => rt,
        Err(err) => {
            eprintln!("FATAL: failed to build signal runtime: {err}");
            shutdown_flag.store(true, Ordering::SeqCst);
            service.shutdown_wss_runtime();
            return std::process::ExitCode::from(1);
        }
    };

    rt.block_on(async {
        let _ = tokio::signal::ctrl_c().await;
    });

    shutdown_flag.store(true, Ordering::SeqCst);
    service.shutdown_wss_runtime();
    std::process::ExitCode::SUCCESS
}
