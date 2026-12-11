use aiagent_device_ipc::IpcError;
use thiserror::Error;

/// Distinct startup readiness failure categories surfaced to the UI (R11-01).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StartupErrorKind {
    BinaryNotFound {
        path: String,
    },
    SpawnFailed {
        reason: String,
    },
    ProcessExited {
        exit_code: Option<i32>,
        stderr_tail: String,
    },
    IpcConnectFailed {
        reason: String,
    },
    StartupTimeout {
        waited_ms: u64,
        last_error: String,
    },
    ProtocolMismatch {
        client: u32,
        server: u32,
    },
    IdentityScopeMismatch {
        reason: String,
    },
    LifecycleMismatch {
        expected: String,
        actual: String,
    },
}

/// Errors returned by the thin client device bridge.
#[derive(Debug, Error)]
pub enum BridgeError {
    #[error("IPC connection is disabled in UiOnly launch mode")]
    UiOnlyMode,

    #[error("device IPC session is not connected")]
    NotConnected,

    #[error("IPC transport or protocol error: {0}")]
    Ipc(#[from] IpcError),

    #[error("device service rejected command [{code}]: {message}")]
    CommandRejected { code: String, message: String },

    #[error("unexpected acknowledgement payload from device service")]
    UnexpectedAck,

    #[error("untrusted payload attempted privileged action: {action}")]
    UntrustedCallerAttempt { action: String },
}
