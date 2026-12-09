//! `aiagent-device-exec`: Selective fastsh-derived native process execution engine,
//! typed read-only workspace builtins, scoped workspace cache, and parallel batch executor.
//!
//! This crate contains zero authentication, authorization, network I/O, or LLM dependencies.
//! All authorization (`CloudGrant`, `StartPermit`, `AuthorityGate`, `LocalJournal`) remains
//! enforced by `aiagent-device-core` and `aiagent-device-drivers`.

pub mod config;
pub mod encoding;
pub mod security;
pub mod windows;

pub use config::{CancelToken, NativeExecConfig};
pub use encoding::{decode_bytes, resolve_encoding_mode, DecodedText, EncodingMode};
pub use security::{
    is_reparse_or_symlink, is_sensitive_component, sha256_file_bounded,
    verify_no_reparse_ancestors, ExecSecurityError, PinnedExecutable, WorkspacePathFence,
};
pub use windows::{ProcessError, ProcessOutput, ProcessRunner, ProcessSpec};
