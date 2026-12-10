//! Ultra-thin trusted-shell IPC bridge between the native UI shell and the local device service.
//!
//! Depends ONLY on `aiagent-device-ipc`, `serde`, `serde_json`, `thiserror`, and `std`.

pub mod bridge;
pub mod error;
pub mod event_queue;
pub mod lifecycle;
pub mod trusted_shell;

pub use bridge::{DeviceBridge, StopOutcome, DEFAULT_UI_EVENT_QUEUE_CAPACITY};
pub use error::BridgeError;
pub use event_queue::UiEventQueue;
pub use lifecycle::AgentLaunchMode;
pub use trusted_shell::{
    parse_untrusted_query, PrivilegedCommand, TrustedShellAuthority, TrustedShellToken,
    UntrustedReadOnlyQuery,
};
