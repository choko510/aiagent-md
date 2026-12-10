//! `aiagent-device-exec`: Selective fastsh-derived native process execution engine,
//! typed read-only workspace builtins, scoped workspace cache, and parallel batch executor.
//!
//! This crate contains zero authentication, authorization, network I/O, or LLM dependencies.
//! All authorization (`CloudGrant`, `StartPermit`, `AuthorityGate`, `LocalJournal`) remains
//! enforced by `aiagent-device-core` and `aiagent-device-drivers`.

pub mod batch;
pub mod builtins;
pub mod cache;
pub mod config;
pub mod encoding;
pub mod native;
pub mod security;
pub mod windows;

pub use batch::{
    execute_batch, execute_batch_blocking, validate_batch_dag, BatchItem, BatchItemOutcome,
    BatchItemResult, BatchRequest, BatchResponse, BatchStatus, HARD_MAX_BATCH_OUTPUT_BYTES,
    MAX_BATCH_ITEMS,
};
pub use builtins::{execute_native_direct, execute_native_operation};
pub use cache::{CacheScopeKey, CacheStats, ScopedCacheProvider, ScopedWorkspaceCache};
pub use config::{CancelToken, NativeExecConfig};
pub use encoding::{
    decode_bytes, decode_bytes_truncated, is_binary_sample_for_mode, resolve_encoding_mode,
    DecodedText, EncodingMode,
};
pub use native::{
    CompareFilesRequest, CompareFilesResponse, CountLinesRequest, CountLinesResponse, DiffLine,
    DirectFsProvider, DirectoryEntry, DiskUsageEntry, DiskUsageRequest, DiskUsageResponse,
    FileContentProvider, FileMetadataRequest, FileMetadataResponse, FindFilesRequest,
    FindFilesResponse, FoundEntry, ListDirectoryRequest, ListDirectoryResponse, NativeError,
    NativeExecContext, NativeOperation, NativeResult, RangeMode, ReadFileRangeRequest,
    ReadFileRangeResponse, ReadFileRequest, ReadFileResponse, SearchMatch, SearchTextRequest,
    SearchTextResponse, SortLinesRequest, TextLinesResponse, UniqueLinesRequest,
};
pub use security::{
    file_identity_from_file, is_reparse_or_symlink, is_sensitive_component, sha256_file_bounded,
    verify_no_reparse_ancestors, ExecSecurityError, FileIdentity, PinnedExecutable,
    VerifiedExecutableHandle, WorkspacePathFence,
};
pub use windows::{ProcessError, ProcessOutput, ProcessRunner, ProcessSpec};
