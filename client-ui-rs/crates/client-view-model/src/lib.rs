//! Pure-Rust, renderer-agnostic ViewModel & projection layer shared across
//! Windows (`egui`), Web (Rust/WASM DOM), Android, and iOS targets.

pub mod markdown;
pub mod shell;
pub mod surface;
pub mod tokens;
pub mod trusted_shell;

pub use markdown::{
    MarkdownBlock, MarkdownInline, TableAlignment, escape_html, inlines_to_plain_text,
    parse_inlines, parse_markdown, sanitize_markdown_url,
};
pub use shell::{
    ActiveRunIndicator, ActivityBadgeCounts, ArtifactItemViewModel, ArtifactsPanelViewModel,
    AttachmentChipViewModel, AttachmentUploadState, BrowserObservationState,
    BrowserObservationViewModel, ChannelDrawerEdge, ChannelItemViewModel, ComposerPlacement,
    ComposerViewModel, DEFAULT_SAFARI_IME_GUARD_MS, DeliveryStatus, HISTORY_HOVER_DELAY_MS,
    HistoryActionIntent, HistoryChatItemViewModel, HistoryOverlayViewModel, IME_PROCESS_KEY_CODE,
    ImeCompositionGuard, KeysetPaginationViewModel, LayoutFormFactor, MessageRole,
    MobileNavigationLayout, ModelOptionViewModel, ModelSelectorViewModel, NavDestination,
    NavRailViewModel, NoteItemViewModel, NotesPanelViewModel, OverlayTriggerMode, RightPanelTab,
    RightPanelViewModel, RunSummaryViewModel, RunsAndApprovalsPanelViewModel, ShellActionIntent,
    SpaceRailItemViewModel, SpaceRailOrientation, StreamingIndicatorViewModel,
    ThreadPanelViewModel, TimelineLoadState, TimelineMessageViewModel, TimelineViewModel,
    V8ShellViewModel, VirtualScrollWindow, WatchSummaryViewModel, compute_virtual_window,
};
pub use surface::{
    ProjectedActionBinding, ProjectedChartPoint, ProjectedChartSeries, ProjectedNode,
    ProjectedProps, ProjectedSelectOption, ProjectedSurface, ProjectedTabItem,
    ProjectedTableColumn, SemanticRole, SurfaceProjectionError, project_surface, resolve_binding,
    value_to_display_string,
};
pub use tokens::{
    ColorScheme, DesignTokensProjection, NumericDesignTokens, NumericMotionTokens,
    NumericOpacityTokens, NumericPaletteTokens, NumericProtectedPaletteTokens,
    NumericProtectedShellTokens, NumericRadiiTokens, NumericSpacingTokens, NumericTypographyTokens,
    rgba_to_css_hex,
};
pub use trusted_shell::{
    BrowserTakeoverBanner, BrowserTakeoverState, EmergencyStopControl,
    GENERATED_SURFACE_MAX_Z_INDEX, ReservedEdge, ReservedRegionContract, SafeStartBannerViewModel,
    TRUSTED_SHELL_MIN_HEIGHT_PX, TRUSTED_SHELL_Z_INDEX, TrustedApprovalBanner, TrustedAuthStatus,
    TrustedShellViewModel, TrustedShellViolation,
};
