pub mod activity;
pub mod browser_observe;
pub mod chat;
pub mod idempotency;
pub mod navigation;
pub mod ports;
pub mod product_workspace;
pub mod reducer;
pub mod session;
pub mod sse;
pub mod studio;

pub use activity::{
    ActivityBadgeCounts, ActivityFilter, ActivityItem, ActivityItemKind, ApprovalItem,
    ApprovalStatus, ArtifactDownloadState, ArtifactItem, ArtifactPreviewState,
    DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES, NotificationItem, RunItem, RunStatus, WatchItem,
    WatchStatus, WorkspaceActivityState,
};
pub use browser_observe::{
    BrowserObserveState, FrameBuffer, ObserveFrameMeta, ObserveFreshness, ObserveRejectReason,
    TakeoverTrustedState,
};
pub use chat::{
    ActiveRunSnapshot, AttachmentDraft, AttachmentUploadStatus, ChatManagementState, ChatMessage,
    ChatTimelineState, DEFAULT_IME_GRACE_MS, DeliveryStatus, ImeCompositionGuard,
    KeysetCursorState, KeysetPageInfo, MAX_RECENT_FINALIZED_RUNS, MessageRole,
    RunStateApplyOutcome, ScrollAnchor, StreamCursor, StreamDeltaInput, StreamingRunBuffer,
    VirtualWindow, VirtualizerState, estimate_message_height,
};
pub use idempotency::{
    ApprovalDecisionExpectation, DEFAULT_SUCCEEDED_RETENTION_MS, IdempotencyError,
    IdempotencyTracker, MAX_COMPLETED_GEN_ENTRIES, MAX_SETTLED_ENTRIES, MAX_UNRESOLVED_OPERATIONS,
    OperationKind, OperationOutcome, ReconciliationResult, SessionScopeKey, TrackedOperation,
    UnknownRecoveryPolicy, UnresolvedOperationSnapshot,
};
pub use navigation::{
    ChannelSummary, ComposerPlacement, HISTORY_HOVER_DELAY_MS, HistoryOverlayState,
    NavigationState, NoteSummary, PersonalChatSummary, PrimarySection, RightPanel, SpaceSummary,
    ThreadSummary,
};
pub use ports::{
    ClockPort, FixedClock, KeyValueStoragePort, MemoryKvStore, MemorySecretStore, PortError,
    REDACTED_PLACEHOLDER, SecretStorePort, SecretString, redact_secret_text, zeroize_bytes,
};
pub use reducer::{
    Action, AppState, ApprovalSettleResult, Effect, logout_and_purge, reduce,
    switch_account_or_workspace,
};
pub use session::{
    AuthMode, AuthStatus, AuthenticatedSessionInput, Capabilities, ScopeEpoch, SessionState,
};
pub use sse::{
    DEFAULT_SSE_DEDUP_WINDOW, DEFAULT_SSE_MAX_QUEUE_SIZE, DEFAULT_SSE_REORDER_BUFFER_LIMIT,
    SseEventKind, SseIncomingEvent, SseIngestOutcome, SseIngestionQueue, SseQueueMetrics,
    SseRecoveryAction,
};
pub use studio::{
    MAX_STUDIO_REPAIR_ATTEMPTS, StudioDraft, StudioError, StudioPackageKind, StudioReleaseRecord,
    StudioReleaseStatus, StudioState,
};

pub use product_workspace::{
    CapabilityBadge, ConsoleSubTab, ConsoleTaskSummary, InstalledSkillItem, LegacyUrlRoute,
    MarketplaceCatalogItem, McpDiscoverySnapshot, McpProviderItem, McpUpgradeDraft,
    EmergencyStopStatus, MultimodalArtifactSummary, PendingWorkspaceConfirmation,
    ProductWorkspaceState, ReconciliationUiStatus, SafeStartState,
    SkillReleaseSnapshot, SystemStatusSnapshot, WorkspaceOperationIntent, WorkspaceTab,
    migrate_legacy_safestart_json, parse_legacy_url_query,
};
