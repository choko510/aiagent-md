pub mod activity_panel;
pub mod artifact_panel;
pub mod bench;
pub mod chat_view;
pub mod cli;
pub mod device_panel;
pub mod fonts;
pub mod ime_clipboard;
pub mod navigation_view;
pub mod observe_panel;
pub mod product_bridge;
pub mod sample_data;
pub mod shell;
pub mod state;
pub mod studio_panel;
pub mod virtualizer;
#[cfg(target_os = "windows")]
pub mod windows_secret_store;
#[cfg(target_os = "windows")]
pub mod windows_tray;
pub mod workspace_links;

pub use cli::{BenchMode, CliConfig, EXPERIMENTAL_BADGE_TEXT, READ_ONLY_APPROVAL_NOTICE};
pub use device_panel::{
    DesktopAgentLaunchMode, DesktopRuntimeLifecycleState, DevicePanelAction, DevicePanelState,
    DeviceSubTab, LEGACY_CONTROL_PARITY_TABLE, LocalStopStatus, RemoteDevicesViewModel, UiLocale,
    origins_match_server_and_gateway,
};
pub use shell::{
    DesktopShellRenderTelemetry, render_trusted_desktop_shell_bar,
    render_trusted_desktop_shell_bar_with_device_stop,
};
pub use state::{CenterView, DesktopAppState, FrameTelemetry};
