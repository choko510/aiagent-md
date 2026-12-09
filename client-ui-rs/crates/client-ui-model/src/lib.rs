pub mod json_scanner;
pub mod queue;
pub mod sha256;
pub mod types;
pub mod validator;

pub use json_scanner::{
    StrictParseError, parse_strict_json_object_bytes, parse_strict_json_object_str,
};
pub use queue::SurfaceUpdateQueue;
pub use sha256::{StreamingSha256, sha256_bytes, sha256_hex};
pub use types::{
    ActionIntentV1, ActionKind, CATALOG_ID, CanonicalUiSurfaceV1, ComponentKind, MAX_ACTIONS,
    MAX_ACTIVE_SURFACES, MAX_AGGREGATE_UPDATES_PER_SEC, MAX_CHART_POINTS, MAX_CHILDREN_PER_NODE,
    MAX_DATA_MODEL_BYTES_UTF8, MAX_DEPTH, MAX_GLOBAL_QUEUED_UPDATES, MAX_NODES,
    MAX_SNAPSHOT_BYTES_UTF8, MAX_STRING_BYTES_UTF8, MAX_TABLE_ROWS, MIN_SURFACE_UPDATE_INTERVAL_MS,
    RejectCode, SCHEMA_VERSION, StreamApplyResult, StreamEnvelopeV1, StreamPatchOp,
    SurfaceStreamState, ThemeBase, ThemeDensity, ThemeManifestV1, ThemeMotionV1, ThemeOpacityV1,
    ThemeProtectedShellV1, ThemeTypographyV1, UiActionV1, UiNodeV1, ValidationResult,
};
pub use validator::{
    contains_external_url, contrast_ratio, has_unsafe_control_char, is_hex_color,
    is_opaque_hex_color, is_safe_binding_path, is_valid_artifact_ref, is_valid_identifier,
    is_valid_theme_asset_ref, is_valid_theme_id, validate_action_intent,
    validate_action_intent_raw, validate_action_intent_str, validate_action_intent_value,
    validate_surface_raw, validate_surface_str, validate_surface_value, validate_theme_raw,
    validate_theme_str, validate_theme_value,
};
