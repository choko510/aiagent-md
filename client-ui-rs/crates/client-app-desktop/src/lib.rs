pub mod bench;
pub mod chat_view;
pub mod cli;
pub mod fonts;
pub mod ime_clipboard;
pub mod navigation_view;
pub mod product_bridge;
pub mod sample_data;
pub mod shell;
pub mod state;
pub mod virtualizer;

pub use cli::{BenchMode, CliConfig, EXPERIMENTAL_BADGE_TEXT, READ_ONLY_APPROVAL_NOTICE};
pub use shell::{DesktopShellRenderTelemetry, render_trusted_desktop_shell_bar};
pub use state::{CenterView, DesktopAppState, FrameTelemetry};
