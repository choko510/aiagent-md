pub mod binding;
pub mod catalog;
pub mod theme_bridge;
pub mod trusted_shell;

pub use binding::{resolve_binding, value_to_display_string};
pub use catalog::{RenderOutput, SurfaceRenderState, SurfaceRenderer};
pub use theme_bridge::{apply_theme_to_egui, to_color32};
pub use trusted_shell::{
    AuthStatus, PendingApprovalBanner, TrustedShellChrome, TrustedShellEvents, TrustedShellState,
};
