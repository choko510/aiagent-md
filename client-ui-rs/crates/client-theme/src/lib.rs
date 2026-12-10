pub mod builtins;
pub mod recovery;
pub mod safe_start;
pub mod sha256;
pub mod snapshot;
pub mod storage;
pub mod tokens_v2;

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
pub use recovery::{
    BisectOutcome, BootDecision, BootSource, ConfigElement, ConfigSnapshotLkg,
    DEFAULT_GLOBAL_CASCADE_QUARANTINE_THRESHOLD, DEFAULT_GLOBAL_MAX_NODES,
    DEFAULT_GLOBAL_MAX_RENDER_MS, DEFAULT_GLOBAL_MAX_UPDATES_PER_SEC,
    DEFAULT_TELEMETRY_FRAME_STRIDE, DEFAULT_TELEMETRY_MIN_INTERVAL_MS,
    DEFAULT_WATCHDOG_MAX_CRASHES, DEFAULT_WATCHDOG_MAX_EVENTS_PER_SEC,
    DEFAULT_WATCHDOG_MAX_EXPR_OPS, DEFAULT_WATCHDOG_MAX_NODES, DEFAULT_WATCHDOG_MAX_RENDER_MS,
    DdminOutcome, DeltaDebugger, ExtensionBisect, ExtensionCandidate, ExtensionHealthRecord,
    ExtensionQuota, ExtensionRenderPhaseTiming, ExtensionUsageSample, ExtensionWatchdog,
    FrameTelemetryGuard, GlobalWatchdogBudget, MAX_LKG_RING_SIZE,
    MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE, ProbeResult, REVOCATION_TOMBSTONES_FILENAME,
    RecoveryBlockReason, RevocationTombstoneStore, TelemetryContextFlags, TelemetrySampleOutcome,
    TombstoneScope, WatchdogState, WatchdogTelemetrySampler, WholeConfigSafeStart,
};
pub use safe_start::{
    ATTEMPT_STORAGE_KEY, LKG_STORAGE_KEY, LkgPointer, QUARANTINE_STORAGE_KEY, QuarantineReason,
    QuarantineRecord, SafeStartController, SafeStartOutcome, SafeStartSource, StartupAttemptMarker,
};
pub use snapshot::{
    ProtectedPalette, ProtectedShellInvariants, RgbaColor, ThemeError, ThemePalette, ThemeRadii,
    ThemeSnapshot, ThemeSpacing, parse_and_validate_theme,
};
#[cfg(not(target_arch = "wasm32"))]
pub use storage::FsThemeStorage;
pub use storage::{MemoryThemeStorage, ThemeStorage, ThemeStorageError};
pub use tokens_v2::{
    ALLOWED_THEME_ASSET_MIMES, AssetTargetProfile, ColorSchemeV2, DensityV2, EffectiveColorScheme,
    IconStyleV2, MAX_DECODED_RGBA_DESKTOP_BYTES, MAX_DECODED_RGBA_MOBILE_BYTES,
    MAX_MOTION_DURATION_MS, MAX_REDUCED_MOTION_DURATION_MS, MAX_THEME_ASSET_BYTES,
    MAX_THEME_ASSETS, MAX_THEME_IMAGE_DIMENSION, MAX_THEME_TOTAL_ASSET_BYTES, MotionV2,
    ProtectedShellTokens, ResolvedThemeV2, SemanticTokensV2, ThemeAssetError, ThemeAssetRef,
    ThemeFallbackDiagnostic, ThemeLayer, ThemeLayerPatchV2, WCAG_AA_TEXT_CONTRAST_MIN,
    WCAG_AA_UI_CONTRAST_MIN, is_valid_font_family, parse_hex_rgb, relative_luminance,
    resolve_theme_v2, to_cssom_properties, validate_theme_assets, wcag_contrast_ratio,
};

/// Semantic alias for [`ThemeSnapshot`] representing the validated design token bundle.
pub type ThemeTokens = ThemeSnapshot;
