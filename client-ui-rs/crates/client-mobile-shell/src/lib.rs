//! Shared pure-Rust Mobile UX, Discord-style navigation invariants, lifecycle state machine,
//! incremental DOM patch contract, and locally bundled zero-React HTML/CSS shell contract
//! for Android, iOS, and Mobile Web.

pub mod dom_patch;
pub mod html_shell;
pub mod lifecycle;
pub mod navigation;
pub mod parity;

pub use dom_patch::{
    MobileDomAttributes, MobileDomPatch, MobileDomPatchItem, MobileDomPatchRegion,
    MobileDomPatchTracker, MobileDomShellSnapshot,
};
pub use html_shell::{
    BUILTIN_WARM_LIGHT_JSON, MOBILE_SHELL_CSP, MobileAssetResponse, MobileShellRenderInput,
    MobileThemePreset, MobileTimelineMessage, builtin_warm_light, render_mobile_shell_asset,
    render_mobile_shell_html,
};
pub use lifecycle::{
    LifecycleCommand, MobileLifecycleController, MobileLifecycleEvent, MobileLifecycleState,
    ProtectedOperation, ProtectedOperationDenied,
};
pub use navigation::{
    ChannelDrawerPresentation, ComposerGeometry, DEFAULT_CHANNEL_DRAWER_WIDTH_PX,
    DEFAULT_SPACE_RAIL_WIDTH_PX, KeyboardInset, LayoutInvariantViolation,
    MIN_ANDROID_TAP_TARGET_DP, MIN_IOS_TAP_TARGET_PT, MIN_MOBILE_WEB_TAP_TARGET_PX,
    MIN_SPACE_RAIL_WIDTH_PX, MobileNavConfig, MobileNavigationState, MobilePlatform,
    SafeAreaInsets, SpaceRailPlacement, TapTargetSpec, compute_composer_geometry,
    validate_space_rail, validate_tap_target, validate_tap_targets,
};
pub use parity::{
    MOBILE_PARITY_ALLOWED_WEB_ACTIONS, MobileParityAction, MobileParityDispatchOutcome,
    MobileParityState, MobileParityTransportRequest, MobileStudioRelease, MobileStudioState,
    MobileStudioTier, MobileWatchItem,
};
