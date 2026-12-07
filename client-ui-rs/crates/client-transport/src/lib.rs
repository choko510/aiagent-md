pub mod auth;
pub mod dto;
pub mod error;
/// Legacy pure-Rust read-only TCP/HTTP/1.1 transport isolated for backward compatibility and tests.
/// New product code should use [`product_http::ProductClient`] on native targets.
pub mod http;
pub mod observe_ws;
#[cfg(not(target_arch = "wasm32"))]
pub mod product_http;
pub mod secret_store;
pub mod sha256;
pub mod sse;
pub mod sse_client;

pub use auth::{
    AuthConfig, AuthCredentials, ClientConfig, OriginConfig, OriginPolicy, ProductClientConfig,
    ProductOrigin, RedactedToken, RedirectPolicy, SecretString, is_strict_loopback_host,
};
pub use dto::{
    ActiveRunDto, ActivityBadgeCounts, ActivityItemDto, ActivityResponseDto,
    ApprovalDecisionRequest, ApprovalDecisionResponse, AttachmentChunkAckDto,
    AttachmentUploadCompleteResponse, AttachmentUploadInitRequest, AttachmentUploadInitResponse,
    AuthSessionDto, ChannelDto, ChannelEnvelope, CreateChannelRequest, CreateNoteRequest,
    CreatePersonalChatRequest, CreateSpaceRequest, CreateSpaceResponse, CreateThreadRequest,
    CreateWatchRequest, DownloadedArtifact, ItemsEnvelope, LoginRequestDto,
    MAX_ATTACHMENT_CHUNK_BYTES, MessageDto, MessagePageDto, MessagePageInfoDto, MessagePageQuery,
    NoteDto, NoteEnvelope, PersonalChatDto, PersonalChatEnvelope, SendMessageRequest,
    SendMessageResponse, SpaceDto, SpaceEnvelope, StudioGenerateRequest, StudioGenerateResponse,
    StudioLifecycleRequest, StudioPolicyDto, StudioPreviewRequest, StudioPreviewResponse,
    StudioQuarantineEventDto, StudioReleaseActionResponse, StudioReleaseDto,
    StudioRollbackRequest, StudioStateDto, TaskControlRequest, ThreadDto, ThreadEnvelope,
    UpdateChannelRequest, UpdateNoteRequest, UpdatePersonalChatRequest, UpdateSpaceRequest,
    WatchDto,
};
pub use error::{TransportError, redact_secret_text};
pub use http::{HttpResponse, ReadOnlyUiClient, SseStreamReader};
pub use observe_ws::{
    DEFAULT_MAX_OBSERVE_FRAME_BYTES, MAX_OBSERVE_META_BYTES, OBSERVE_TICKET_SUBPROTOCOL_PREFIX,
    OBSERVE_WS_SUBPROTOCOL, ObserveBinaryFrame, ObserveClientCommand, ObserveFrameDecoder,
    ObserveFrameMeta, ObserveStatusMessage, ObserveWsSubprotocolHeader,
};
#[cfg(not(target_arch = "wasm32"))]
pub use product_http::{ProductClient, validate_product_endpoint_path};
pub use secret_store::{
    AndroidKeystoreAdapter, AndroidKeystorePolicy, IosKeychainAdapter, IosKeychainPolicy,
    MemorySecretStore, PlatformSecretBridge, SECRET_KEY_BEARER_TOKEN, SECRET_KEY_CSRF_TOKEN,
    SECRET_KEY_SESSION_COOKIE, SecretStore, SecretStoreBackend, WindowsCredentialStoreAdapter,
    WindowsCredentialStorePolicy,
};
pub use sha256::{sha256_bytes, sha256_hex};
pub use sse::{
    MAX_SSE_EVENT_BYTES, MAX_SSE_LINE_BYTES, MAX_SSE_QUEUE_LEN, OverflowPolicy, QueuePushOutcome,
    QueuedSseItem, SseCoalescingQueue, SseFrame, SseParser, SseQueueMetrics,
};
pub use sse_client::{ChatSseEvent, DurableSseState, SseDisconnectReason, SseReconnectPolicy};
#[cfg(not(target_arch = "wasm32"))]
pub use sse_client::ProductSseStream;
