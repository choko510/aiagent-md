pub mod builtins;
pub mod safe_start;
pub mod sha256;
pub mod snapshot;

pub use builtins::{
    BUILTIN_DARK_JSON, BUILTIN_HIGH_CONTRAST_JSON, BUILTIN_LIGHT_JSON, BUILTIN_OLED_JSON,
    builtin_by_id, builtin_dark, builtin_high_contrast, builtin_light, builtin_oled,
    builtin_snapshots,
};
pub use client_ui_model::{
    RejectCode, ThemeBase, ThemeDensity, ThemeManifestV1, ThemeMotionV1, ThemeOpacityV1,
    ThemeProtectedShellV1, ThemeTypographyV1, contrast_ratio, validate_theme_raw,
    validate_theme_str, validate_theme_value,
};
pub use safe_start::{
    LkgPointer, QuarantineReason, QuarantineRecord, SafeStartController, SafeStartOutcome,
    SafeStartSource, StartupAttemptMarker,
};
pub use snapshot::{
    ProtectedPalette, ProtectedShellInvariants, RgbaColor, ThemeError, ThemePalette, ThemeRadii,
    ThemeSnapshot, ThemeSpacing, parse_and_validate_theme,
};
