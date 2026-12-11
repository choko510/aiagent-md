use thiserror::Error;

/// Errors produced by the device IPC protocol, security layer, session fencing, or transport.
#[derive(Debug, Error)]
pub enum IpcError {
    #[error("IPC protocol version mismatch: client={client}, server={server}")]
    VersionMismatch { client: u32, server: u32 },

    #[error("IPC frame size {len} exceeds maximum allowed {max} bytes")]
    FrameTooLarge { len: usize, max: usize },

    #[error("IPC frame length must be greater than zero")]
    ZeroLengthFrame,

    #[error("IPC frame truncated: expected {expected} bytes, got {actual}")]
    TruncatedFrame { expected: usize, actual: usize },

    #[error("IPC frame payload is not valid UTF-8: {0}")]
    InvalidUtf8(#[from] std::str::Utf8Error),

    #[error("IPC frame payload is malformed JSON: {0}")]
    MalformedJson(String),

    #[error("CSPRNG failure (fail-closed): {0}")]
    RngFailure(String),

    #[error("IPC handshake failed: {0}")]
    HandshakeFailed(String),

    #[error("IPC session mismatch: expected {expected}, got {actual}")]
    SessionMismatch { expected: String, actual: String },

    #[error("IPC stale generation: expected >= {expected_min}, got {actual}")]
    StaleGeneration { expected_min: u64, actual: u64 },

    #[error("IPC replay detected for generation {generation}")]
    ReplayDetected { generation: u64 },

    #[error("controller lease held by pid {current_owner_pid}, rejected pid {requester_pid}")]
    LeaseContention {
        current_owner_pid: u32,
        requester_pid: u32,
    },

    #[error("controller lease expired or missing: {lease_id}")]
    LeaseExpired { lease_id: String },

    #[error("controller lease owner mismatch: expected pid {expected_pid}, got pid {actual_pid}")]
    LeaseOwnerMismatch { expected_pid: u32, actual_pid: u32 },

    #[error("unauthorized IPC peer: {reason}")]
    UnauthorizedPeer { reason: String },

    #[error("invalid IPC scope parameter: {0}")]
    InvalidScope(String),

    #[error("named pipe instance already exists (anti-squatting): {0}")]
    PipeAlreadyExists(String),

    #[error("IPC transport backpressure limit exceeded (capacity={capacity})")]
    BackpressureExceeded { capacity: usize },

    #[error("IPC operation cancelled")]
    Cancelled,

    #[error("IPC transport closed")]
    Closed,

    #[error("IPC operation timed out")]
    Timeout,

    #[error("unsupported platform: {0}")]
    UnsupportedPlatform(&'static str),

    #[error("IPC I/O error: {0}")]
    Io(#[from] std::io::Error),
}
