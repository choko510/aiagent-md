//! Ultra-thin trusted-shell IPC bridge between the native UI shell and the local device service.
//!
//! Depends ONLY on `aiagent-device-ipc`, `serde`, `serde_json`, `thiserror`, and `std`.

pub mod bridge;
pub mod error;
pub mod event_queue;
pub mod lifecycle;
pub mod trusted_shell;
#[cfg(target_os = "windows")]
pub mod windows_worker;

pub use aiagent_device_ipc::{
    AuditLogEntry, CommandAck, DeviceConnectionState, DeviceStatusSnapshot, EmergencyStopAck,
    EmergencyStopRequest, EventGapNotification, IpcEvent, IpcIdentityBinding, LifecycleMode,
    LocalPolicyConfig, NativeExecConfig, PairingState, PendingUnknownOp, ReconcileAction,
    RedactedString, RuntimeLifecycleState,
};
pub use bridge::{DeviceBridge, StopOutcome, DEFAULT_UI_EVENT_QUEUE_CAPACITY};
pub use error::{BridgeError, StartupErrorKind};
pub use event_queue::UiEventQueue;
pub use lifecycle::{is_lifecycle_mode_compatible, AgentLaunchMode};
pub use trusted_shell::{
    parse_untrusted_query, PrivilegedCommand, TrustedShellAuthority, TrustedShellToken,
    UntrustedReadOnlyQuery,
};
#[cfg(target_os = "windows")]
pub use windows_worker::{
    ProbeUiOnlyShutdownOutcome, WindowsDeviceBridgeWorker, WindowsWorkerEvent,
};
