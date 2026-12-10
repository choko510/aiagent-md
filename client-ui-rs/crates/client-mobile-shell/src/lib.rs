//! Shared pure-Rust Mobile UX, Discord-style navigation invariants, lifecycle state machine,
//! incremental DOM patch contract, and locally bundled zero-React HTML/CSS shell contract
//! for Android, iOS, and Mobile Web.

pub mod customization_v2;
pub mod dom_patch;
pub mod html_shell;
pub mod lifecycle;
pub mod navigation;
pub mod parity;

pub use customization_v2::{
    ALL_16_STABLE_SLOTS, CustomizationV2ApplyPayload, MOBILE_MAX_VISIBLE_CONTRIBUTIONS,
    MOBILE_MIN_TOUCH_TARGET_PX, MobileAdaptiveMode, MobileCustomizationV2State,
    MobileExtensionContribution, MobileExtensionManagerEntry, MobileMessageSlotContext,
    MobilePendingCapabilityConfirmation, MobileSafeModeState, MobileStudioV2State,
    MobileThemeV2Env, MobileV2ApplySummary, adaptive_mode_for_slot,
    annotate_declarative_surface_html, is_protected_slot_target, min_touch_target_px_for,
    render_mobile_capability_confirm_modal_html, render_mobile_customization_v2_html,
    render_mobile_message_slots_html, render_mobile_slot_anchor_html,
    render_mobile_slot_anchor_html_timed, theme_v2_cssom_json, theme_v2_cssom_properties,
    theme_v2_root_css_vars,
};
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
