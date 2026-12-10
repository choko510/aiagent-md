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
    use aiagent_device_service::DeviceService;

    let service = match DeviceService::open_default() {
        Ok(svc) => svc,
        Err(err) => {
            eprintln!("FATAL: failed to start aiagent-device service: {err}");
            return std::process::ExitCode::from(1);
        }
    };

    service.try_autostart_enrolled_wss();

    let rt = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(rt) => rt,
        Err(err) => {
            eprintln!("FATAL: failed to build signal runtime: {err}");
            service.shutdown_wss_runtime();
            return std::process::ExitCode::from(1);
        }
    };

    rt.block_on(async {
        let _ = tokio::signal::ctrl_c().await;
    });

    service.shutdown_wss_runtime();
    std::process::ExitCode::SUCCESS
}
