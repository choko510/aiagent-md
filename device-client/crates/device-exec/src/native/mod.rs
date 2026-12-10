//! Typed read-only native workspace operations (Phase 2).
//!
//! All requests use `#[serde(deny_unknown_fields)]` so unsupported options fail explicitly
//! rather than silently falling back to external shells.

use crate::config::{CancelToken, NativeExecConfig};
use crate::security::{ExecSecurityError, WorkspacePathFence};
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::sync::Arc;
use std::time::Instant;

/// Structured error returned by native built-in operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NativeError {
    Disabled,
    Security(ExecSecurityError),
    UnsupportedOption(String),
    InvalidInput(String),
    BinaryFile(String),
    Cancelled,
    Timeout,
    Io(String),
}

impl std::fmt::Display for NativeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Disabled => write!(f, "NATIVE_EXEC_DISABLED"),
            Self::Security(e) => write!(f, "{e}"),
            Self::UnsupportedOption(m) => write!(f, "UNSUPPORTED_OPTION: {m}"),
            Self::InvalidInput(m) => write!(f, "INVALID_INPUT: {m}"),
            Self::BinaryFile(p) => write!(f, "BINARY_FILE_REJECTED: {p}"),
            Self::Cancelled => write!(f, "EXECUTION_CANCELLED"),
            Self::Timeout => write!(f, "EXECUTION_TIMEOUT"),
            Self::Io(m) => write!(f, "NATIVE_IO_ERROR: {m}"),
        }
    }
}

impl std::error::Error for NativeError {}

impl From<ExecSecurityError> for NativeError {
    fn from(err: ExecSecurityError) -> Self {
        Self::Security(err)
    }
}

/// Pluggable file-byte provider (direct FS in Phase 2; `ScopedWorkspaceCache` in Phase 3).
pub trait FileContentProvider: Send + Sync {
    /// Reads up to `max_bytes + 1` bytes from a regular file strictly anchored to `fence`.
    /// Returns `(bytes, truncated_on_read)`.
    fn read_file_bounded(
        &self,
        fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError>;

    /// Cancellable variant of [`Self::read_file_bounded`] so coalesced single-flight waiters
    /// respect [`CancelToken`] cancellation promptly.
    fn read_file_bounded_cancellable(
        &self,
        fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
        cancel: Option<&CancelToken>,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        if let Some(c) = cancel {
            if c.is_cancelled() {
                return Err(NativeError::Cancelled);
            }
        }
        self.read_file_bounded(fence, verified_path, max_bytes)
    }

    /// Raw-byte cancellable variant that never substitutes a synthetic binary negative-cache
    /// sentinel (used when callers explicitly request BOM-less UTF-16LE/UTF-16BE decoding).
    fn read_file_bounded_raw_cancellable(
        &self,
        fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
        cancel: Option<&CancelToken>,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        self.read_file_bounded_cancellable(fence, verified_path, max_bytes, cancel)
    }
}

/// Direct filesystem reader without caching (directory-handle-anchored via `WorkspacePathFence`).
#[derive(Default, Debug, Clone, Copy)]
pub struct DirectFsProvider;

impl FileContentProvider for DirectFsProvider {
    fn read_file_bounded(
        &self,
        fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        use std::io::Read;
        let (_checked, file) = fence.open_file_in_workspace(verified_path)?;
        let meta = file
            .metadata()
            .map_err(|e| NativeError::Io(format!("metadata {}: {e}", verified_path.display())))?;
        if !meta.is_file() {
            return Err(NativeError::InvalidInput("TARGET_NOT_REGULAR_FILE".into()));
        }
        let mut buf = Vec::with_capacity((meta.len() as usize).min(max_bytes));
        let mut handle = file.take((max_bytes as u64).saturating_add(1));
        handle
            .read_to_end(&mut buf)
            .map_err(|e| NativeError::Io(format!("read {}: {e}", verified_path.display())))?;
        let truncated = buf.len() > max_bytes;
        if truncated {
            buf.truncate(max_bytes);
        }
        Ok((Arc::new(buf), truncated))
    }
}

/// Execution context passed into every native built-in operation.
pub struct NativeExecContext<'a> {
    pub config: &'a NativeExecConfig,
    pub fence: &'a WorkspacePathFence,
    pub provider: &'a dyn FileContentProvider,
    pub cancel: Option<&'a CancelToken>,
    pub deadline: Instant,
}

impl<'a> NativeExecContext<'a> {
    pub fn check_abort(&self) -> Result<(), NativeError> {
        if self.cancel.is_some_and(CancelToken::is_cancelled) {
            return Err(NativeError::Cancelled);
        }
        if Instant::now() >= self.deadline {
            return Err(NativeError::Timeout);
        }
        Ok(())
    }
}

/// Typed read-only native operations (zero arbitrary shell strings).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum NativeOperation {
    SearchText(SearchTextRequest),
    FindFiles(FindFilesRequest),
    ListDirectory(ListDirectoryRequest),
    ReadFile(ReadFileRequest),
    ReadFileRange(ReadFileRangeRequest),
    FileMetadata(FileMetadataRequest),
    CountLines(CountLinesRequest),
    DiskUsage(DiskUsageRequest),
    SortLines(SortLinesRequest),
    UniqueLines(UniqueLinesRequest),
    CompareFiles(CompareFilesRequest),
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct SearchTextRequest {
    pub pattern: String,
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub fixed_strings: bool,
    #[serde(default)]
    pub case_insensitive: bool,
    #[serde(default)]
    pub glob: Option<String>,
    #[serde(default)]
    pub include_hidden: bool,
    #[serde(default)]
    pub no_ignore: bool,
    #[serde(default)]
    pub max_matches: Option<usize>,
    #[serde(default)]
    pub encoding: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct FindFilesRequest {
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub glob: Option<String>,
    #[serde(default)]
    pub extension: Option<String>,
    #[serde(default)]
    pub files_only: bool,
    #[serde(default)]
    pub dirs_only: bool,
    #[serde(default)]
    pub include_hidden: bool,
    #[serde(default)]
    pub no_ignore: bool,
    #[serde(default)]
    pub max_depth: Option<usize>,
    #[serde(default)]
    pub max_results: Option<usize>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ListDirectoryRequest {
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub include_hidden: bool,
    #[serde(default)]
    pub max_entries: Option<usize>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ReadFileRequest {
    pub path: String,
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub encoding: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "mode", rename_all = "snake_case")]
pub enum RangeMode {
    Head { lines: usize },
    Tail { lines: usize },
    Lines { start_line: usize, end_line: usize },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ReadFileRangeRequest {
    pub path: String,
    pub range: RangeMode,
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub encoding: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct FileMetadataRequest {
    pub path: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct CountLinesRequest {
    pub path: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DiskUsageRequest {
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub max_depth: Option<usize>,
    #[serde(default)]
    pub max_entries: Option<usize>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct SortLinesRequest {
    pub path: String,
    #[serde(default)]
    pub reverse: bool,
    #[serde(default)]
    pub numeric: bool,
    #[serde(default)]
    pub case_insensitive: bool,
    #[serde(default)]
    pub unique: bool,
    #[serde(default)]
    pub encoding: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct UniqueLinesRequest {
    pub path: String,
    #[serde(default)]
    pub count: bool,
    #[serde(default)]
    pub only_duplicates: bool,
    #[serde(default)]
    pub only_unique: bool,
    #[serde(default)]
    pub case_insensitive: bool,
    #[serde(default)]
    pub encoding: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct CompareFilesRequest {
    pub left_path: String,
    pub right_path: String,
    #[serde(default)]
    pub ignore_case: bool,
    #[serde(default)]
    pub ignore_whitespace: bool,
    #[serde(default)]
    pub encoding: Option<String>,
}

/// Typed result returned by native built-in operations.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum NativeResult {
    SearchText(SearchTextResponse),
    FindFiles(FindFilesResponse),
    ListDirectory(ListDirectoryResponse),
    ReadFile(ReadFileResponse),
    ReadFileRange(ReadFileRangeResponse),
    FileMetadata(FileMetadataResponse),
    CountLines(CountLinesResponse),
    DiskUsage(DiskUsageResponse),
    SortLines(TextLinesResponse),
    UniqueLines(TextLinesResponse),
    CompareFiles(CompareFilesResponse),
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchMatch {
    pub path: String,
    pub line_number: u64,
    pub line: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchTextResponse {
    pub matches: Vec<SearchMatch>,
    pub files_searched: usize,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FoundEntry {
    pub path: String,
    pub is_dir: bool,
    pub size_bytes: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FindFilesResponse {
    pub entries: Vec<FoundEntry>,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DirectoryEntry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub is_file: bool,
    pub size_bytes: u64,
    pub modified_epoch_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ListDirectoryResponse {
    pub directory: String,
    pub entries: Vec<DirectoryEntry>,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReadFileResponse {
    pub path: String,
    pub content: String,
    pub encoding_used: String,
    pub invalid_sequences: usize,
    pub truncated: bool,
    pub bytes_returned: usize,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReadFileRangeResponse {
    pub path: String,
    pub start_line: usize,
    pub end_line: usize,
    pub total_lines: usize,
    pub content: String,
    pub encoding_used: String,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FileMetadataResponse {
    pub path: String,
    pub is_file: bool,
    pub is_dir: bool,
    pub size_bytes: u64,
    pub readonly: bool,
    pub modified_epoch_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CountLinesResponse {
    pub path: String,
    pub lines: u64,
    pub words: u64,
    pub bytes: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DiskUsageEntry {
    pub path: String,
    pub bytes: u64,
    pub is_dir: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DiskUsageResponse {
    pub root: String,
    pub total_bytes: u64,
    pub file_count: u64,
    pub entries: Vec<DiskUsageEntry>,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TextLinesResponse {
    pub path: String,
    pub lines: Vec<String>,
    pub truncated: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum DiffLine {
    Equal { line: String },
    Delete { line: String },
    Insert { line: String },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CompareFilesResponse {
    pub left_path: String,
    pub right_path: String,
    pub identical: bool,
    pub additions: usize,
    pub deletions: usize,
    pub changes: Vec<DiffLine>,
    pub truncated: bool,
}
