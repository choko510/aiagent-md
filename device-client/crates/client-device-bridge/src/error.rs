use aiagent_device_ipc::IpcError;
use thiserror::Error;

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
