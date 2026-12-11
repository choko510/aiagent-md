//! Dedicated Secure Named Pipe IPC protocol, session fencing, controller leasing,
//! and transport abstraction for the AI Agent local device service.
//!
//! No loopback HTTP, WebSocket, or listening TCP sockets are used anywhere in this crate.

pub mod cli;
pub mod error;
pub mod protocol;
pub mod security;
pub mod session;
pub mod transport;

#[cfg(target_os = "windows")]
pub mod windows_pipe;

#[cfg(target_os = "windows")]
pub use windows_pipe::{
    current_user_sid_string, estop_pipe_name_for_sid, WindowsEstopPipeClient,
    WindowsEstopPipeListener, WindowsShutdownEvent,
};

#[cfg(not(target_os = "windows"))]
pub use security::estop_pipe_name_for_sid;

pub use cli::{
    canonical_launch_args, parse_agent_cli_args, CliError, AGENT_CLI_USAGE,
    CANONICAL_HEADLESS_ARGS, CANONICAL_UNIFIED_ARGS,
};
pub use error::IpcError;
pub use protocol::{
    decode_estop_frame, decode_frame, encode_estop_frame, encode_frame, read_frame,
    validate_estop_ack, validate_estop_request, write_frame, AuditLogEntry, CommandAck,
    CommandErrorPayload, CommandRequest, CommandResponse, CommandResult, DeviceConnectionState,
    DeviceStatusSnapshot, EmergencyStopAck, EmergencyStopRequest, EventGapNotification,
    HandshakeAck, HandshakeHello, IpcCommand, IpcEvent, IpcEventEnvelope, IpcIdentityBinding,
    IpcWireMessage, LeaseSummary, LifecycleMode, LocalPolicyConfig, NativeExecConfig, PairingState,
    PendingUnknownOp, ReconcileAction, RuntimeLifecycleState, FRAME_HEADER_BYTES,
    IPC_PROTOCOL_VERSION, MAX_ESTOP_FRAME_BYTES, MAX_FRAME_BYTES,
};
pub use security::{
    compute_handshake_digest, derive_estop_pipe_name, derive_scoped_pipe_name, generate_random_id,
    generate_random_id_with, RedactedString, SecretNonce, NONCE_BYTES,
};
pub use session::{
    accept_handshake, validate_handshake_hello, verify_handshake_ack, ControllerLease,
    LeaseManager, SessionFence, DEFAULT_LEASE_TTL_MS,
};
pub use transport::{
    BoundedEventBuffer, CancelToken, InMemoryEndpoint, IpcClientSession, IpcTransport,
    NamedPipeClient, NamedPipeServer,
};
