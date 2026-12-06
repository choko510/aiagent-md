pub mod auth;
pub mod dto;
pub mod error;
pub mod http;
pub mod sse;

pub use auth::{AuthCredentials, ClientConfig, OriginConfig, SecretString};
pub use dto::{
    ActivityBadgeCounts, ActivityItemDto, ActivityResponseDto, AuthSessionDto, ChannelDto,
    ItemsEnvelope, MessageDto, PersonalChatDto, SpaceDto, StudioPolicyDto,
    StudioQuarantineEventDto, StudioReleaseDto, StudioStateDto,
};
pub use error::{TransportError, redact_secret_text};
pub use http::{HttpResponse, ReadOnlyUiClient, SseStreamReader};
pub use sse::{
    MAX_SSE_EVENT_BYTES, MAX_SSE_LINE_BYTES, MAX_SSE_QUEUE_LEN, OverflowPolicy, QueuePushOutcome,
    QueuedSseItem, SseCoalescingQueue, SseFrame, SseParser, SseQueueMetrics,
};
