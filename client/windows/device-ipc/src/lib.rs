//! Dedicated Secure Named Pipe IPC protocol, session fencing, controller leasing,
//! and transport abstraction for the AI Agent local device service.
//!
//! No loopback HTTP, WebSocket, or listening TCP sockets are used anywhere in this crate.

pub mod error;
pub mod protocol;
pub mod security;
pub mod session;
pub mod transport;

#[cfg(target_os = "windows")]
pub mod windows_pipe;

#[cfg(target_os = "windows")]
pub use windows_pipe::current_user_sid_string;

pub use error::IpcError;
pub use protocol::{
    decode_frame, encode_frame, read_frame, write_frame, AuditLogEntry, CommandAck,
    CommandErrorPayload, CommandRequest, CommandResponse, CommandResult, DeviceConnectionState,
    DeviceStatusSnapshot, EventGapNotification, HandshakeAck, HandshakeHello, IpcCommand, IpcEvent,
    IpcEventEnvelope, IpcWireMessage, LeaseSummary, LifecycleMode, LocalPolicyConfig,
    NativeExecConfig, PairingState, PendingUnknownOp, ReconcileAction, FRAME_HEADER_BYTES,
    IPC_PROTOCOL_VERSION, MAX_FRAME_BYTES,
};
pub use security::{
    compute_handshake_digest, derive_scoped_pipe_name, generate_random_id, generate_random_id_with,
    RedactedString, SecretNonce, NONCE_BYTES,
};
pub use session::{
    accept_handshake, validate_handshake_hello, verify_handshake_ack, ControllerLease,
    LeaseManager, SessionFence, DEFAULT_LEASE_TTL_MS,
};
pub use transport::{
    BoundedEventBuffer, CancelToken, InMemoryEndpoint, IpcClientSession, IpcTransport,
    NamedPipeClient, NamedPipeServer,
};
