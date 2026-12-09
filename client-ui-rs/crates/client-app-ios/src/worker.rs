//! Production iOS transport queue (`AppleUrlSessionTransportQueue`) and non-iOS loopback worker.
//!
//! Architecture (see `docs/08-interfaces/rust-mobile-progress/adr-ios-transport.md`):
//! - On `target_os = "ios"` (and for all `https://` sessions on host targets), Rust owns 100% of
//!   request construction, credential/CSRF header assembly, HTTP status handling (401/403/410/429/5xx),
//!   stale generation/epoch fencing, exponential backoff retries, and Durable SSE frame parsing via
//!   [`AppleUrlSessionTransportQueue`].
//! - Swift (`IosTransportAdapter.swift`) is a thin OS/ATS/TLS `URLSession` executor that polls
//!   pending [`IosTransportRequest`] items and submits raw [`IosTransportResponse`] / [`IosSseChunk`]
//!   payloads back across C-FFI without holding any business state.
//! - On non-iOS hosts with `allow-loopback-http` enabled for `http://127.0.0.1` integration tests,
//!   a background `client_transport::ProductClient` worker thread is also available.

use crate::routes::{
    ROUTE_AUTH_SESSION, ROUTE_MODELS, ROUTE_MULTIMODAL_UPLOADS, ROUTE_UI_CHATS, ROUTE_UI_SPACES,
    ROUTE_UI_STUDIO_ROLLBACK, ROUTE_UI_STUDIO_STATE, SessionInstanceId, TransportIdentityEnvelope,
    TransportInstanceId, route_approval_decision, route_artifact_download,
    route_multimodal_upload_chunk, route_multimodal_upload_complete, route_task_action,
    route_ui_activity, route_ui_channel_messages, route_ui_channel_stream, route_ui_space_channels,
};
use client_core::{
    ActivityBadgeCounts, ActivityItem, ActivityItemKind, ApprovalSettleResult, AuthMode,
    Capabilities, ChannelSummary, ChatMessage, DeliveryStatus, KeysetPageInfo, MessageRole,
    PersonalChatSummary, SpaceSummary, SseEventKind, SseIncomingEvent,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

/// Maximum automatic retry attempts for transient 429 / 5xx responses on retryable requests.
pub const MAX_RETRY_ATTEMPTS: u32 = 3;

/// Maximum supported attachment upload size on iOS (25 MiB).
pub const MAX_ATTACHMENT_BYTES: u64 = 25 * 1024 * 1024;

/// Default per-chunk upload size (1 MiB) so no single FFI or HTTP chunk approaches the 4 MiB cap.
pub const DEFAULT_ATTACHMENT_CHUNK_BYTES: usize = 1024 * 1024;

/// Hard upper bound per chunk upload (2 MiB).
pub const MAX_ATTACHMENT_CHUNK_BYTES: usize = 2 * 1024 * 1024;

/// Streaming read buffer size (64 KiB) for TOCTOU verification and staging.
pub const ATTACHMENT_STREAM_BUFFER_BYTES: usize = 64 * 1024;

static NEXT_ATTACHMENT_OPERATION_ID: AtomicU64 = AtomicU64::new(1);

/// Allocates a strictly monotonic, never-reused attachment operation identifier.
#[must_use]
pub fn next_attachment_operation_id() -> u64 {
    NEXT_ATTACHMENT_OPERATION_ID.fetch_add(1, Ordering::Relaxed)
}

/// Immutable session & scope identity snapshot captured at iOS file-picker selection time
/// and verified across every async boundary (staging, hashing, FFI dispatch, upload init,
/// chunk upload, upload complete, delayed retry, completion/error callback).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AttachmentOperationSnapshot {
    pub session_instance_id: u64,
    pub transport_instance_id: u64,
    pub session_epoch: u64,
    pub revocation_epoch: u64,
    pub backend_origin: String,
    #[serde(default)]
    pub principal_identity: Option<String>,
    pub workspace_scope: String,
    pub draft_identity: String,
    pub attachment_operation_id: u64,
}

/// Exact reason an attachment operation snapshot failed identity/scope fencing.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttachmentScopeMismatch {
    SessionInstanceMismatch {
        expected: u64,
        actual: u64,
    },
    TransportInstanceMismatch {
        expected: u64,
        actual: u64,
    },
    SessionEpochMismatch {
        expected: u64,
        actual: u64,
    },
    RevocationEpochMismatch {
        expected: u64,
        actual: u64,
    },
    BackendOriginMismatch {
        expected: String,
        actual: String,
    },
    PrincipalIdentityMismatch {
        expected: Option<String>,
        actual: Option<String>,
    },
    WorkspaceScopeMismatch {
        expected: String,
        actual: String,
    },
    DraftIdentityMismatch {
        expected: String,
        actual: String,
    },
}

impl AttachmentOperationSnapshot {
    /// Verifies that every identity and scope dimension of `self` (captured at selection time)
    /// matches `live` (current session state). Fails closed on ANY mismatch.
    pub fn verify_matches(&self, live: &Self) -> Result<(), AttachmentScopeMismatch> {
        if self.session_instance_id != live.session_instance_id {
            return Err(AttachmentScopeMismatch::SessionInstanceMismatch {
                expected: live.session_instance_id,
                actual: self.session_instance_id,
            });
        }
        if self.transport_instance_id != live.transport_instance_id {
            return Err(AttachmentScopeMismatch::TransportInstanceMismatch {
                expected: live.transport_instance_id,
                actual: self.transport_instance_id,
            });
        }
        if self.session_epoch != live.session_epoch {
            return Err(AttachmentScopeMismatch::SessionEpochMismatch {
                expected: live.session_epoch,
                actual: self.session_epoch,
            });
        }
        if self.revocation_epoch != live.revocation_epoch {
            return Err(AttachmentScopeMismatch::RevocationEpochMismatch {
                expected: live.revocation_epoch,
                actual: self.revocation_epoch,
            });
        }
        if self.backend_origin != live.backend_origin {
            return Err(AttachmentScopeMismatch::BackendOriginMismatch {
                expected: live.backend_origin.clone(),
                actual: self.backend_origin.clone(),
            });
        }
        if self.principal_identity != live.principal_identity {
            return Err(AttachmentScopeMismatch::PrincipalIdentityMismatch {
                expected: live.principal_identity.clone(),
                actual: self.principal_identity.clone(),
            });
        }
        if self.workspace_scope != live.workspace_scope {
            return Err(AttachmentScopeMismatch::WorkspaceScopeMismatch {
                expected: live.workspace_scope.clone(),
                actual: self.workspace_scope.clone(),
            });
        }
        if self.draft_identity != live.draft_identity {
            return Err(AttachmentScopeMismatch::DraftIdentityMismatch {
                expected: live.draft_identity.clone(),
                actual: self.draft_identity.clone(),
            });
        }
        Ok(())
    }
}

/// Live attachment scope fence tracked by [`AppleUrlSessionTransportQueue`].
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct AttachmentScopeFence {
    pub revocation_epoch: u64,
    pub principal_identity: Option<String>,
    pub workspace_scope: String,
    pub draft_identity: String,
}

/// Pure-Rust incremental SHA-256 hasher (works on both host targets and `aarch64-apple-ios`).
#[derive(Debug, Clone)]
pub struct StreamingSha256 {
    state: [u32; 8],
    buffer: [u8; 64],
    buffer_len: usize,
    total_len: u64,
}

impl Default for StreamingSha256 {
    fn default() -> Self {
        Self::new()
    }
}

impl StreamingSha256 {
    const K: [u32; 64] = [
        0x428a_2f98,
        0x7137_4491,
        0xb5c0_fbcf,
        0xe9b5_dba5,
        0x3956_c25b,
        0x59f1_11f1,
        0x923f_82a4,
        0xab1c_5ed5,
        0xd807_aa98,
        0x1283_5b01,
        0x2431_85be,
        0x550c_7dc3,
        0x72be_5d74,
        0x80de_b1fe,
        0x9bdc_06a7,
        0xc19b_f174,
        0xe49b_69c1,
        0xefbe_4786,
        0x0fc1_9dc6,
        0x240c_a1cc,
        0x2de9_2c6f,
        0x4a74_84aa,
        0x5cb0_a9dc,
        0x76f9_88da,
        0x983e_5152,
        0xa831_c66d,
        0xb003_27c8,
        0xbf59_7fc7,
        0xc6e0_0bf3,
        0xd5a7_9147,
        0x06ca_6351,
        0x1429_2967,
        0x27b7_0a85,
        0x2e1b_2138,
        0x4d2c_6dfc,
        0x5338_0d13,
        0x650a_7354,
        0x766a_0abb,
        0x81c2_c92e,
        0x9272_2c85,
        0xa2bf_e8a1,
        0xa81a_664b,
        0xc24b_8b70,
        0xc76c_51a3,
        0xd192_e819,
        0xd699_0624,
        0xf40e_3585,
        0x106a_a070,
        0x19a4_c116,
        0x1e37_6c08,
        0x2748_774c,
        0x34b0_bcb5,
        0x391c_0cb3,
        0x4ed8_aa4a,
        0x5b9c_ca4f,
        0x682e_6ff3,
        0x748f_82ee,
        0x78a5_636f,
        0x84c8_7814,
        0x8cc7_0208,
        0x90be_fffa,
        0xa450_6ceb,
        0xbef9_a3f7,
        0xc671_78f2,
    ];

    #[must_use]
    pub const fn new() -> Self {
        Self {
            state: [
                0x6a09_e667,
                0xbb67_ae85,
                0x3c6e_f372,
                0xa54f_f53a,
                0x510e_527f,
                0x9b05_688c,
                0x1f83_d9ab,
                0x5be0_cd19,
            ],
            buffer: [0u8; 64],
            buffer_len: 0,
            total_len: 0,
        }
    }

    pub fn update(&mut self, mut input: &[u8]) {
        self.total_len = self.total_len.wrapping_add(input.len() as u64);
        if self.buffer_len > 0 {
            let take = (64 - self.buffer_len).min(input.len());
            self.buffer[self.buffer_len..self.buffer_len + take].copy_from_slice(&input[..take]);
            self.buffer_len += take;
            input = &input[take..];
            if self.buffer_len == 64 {
                let block = self.buffer;
                self.compress(&block);
                self.buffer_len = 0;
            }
        }
        while input.len() >= 64 {
            let mut block = [0u8; 64];
            block.copy_from_slice(&input[..64]);
            self.compress(&block);
            input = &input[64..];
        }
        if !input.is_empty() {
            self.buffer[..input.len()].copy_from_slice(input);
            self.buffer_len = input.len();
        }
    }

    #[must_use]
    pub fn finalize_hex(mut self) -> String {
        let bit_len = self.total_len.wrapping_mul(8);
        self.update(&[0x80]);
        if self.buffer_len > 56 {
            let pad = [0u8; 64];
            self.update(&pad[..64 - self.buffer_len]);
        }
        let pad_len = 56 - self.buffer_len;
        if pad_len > 0 {
            let pad = [0u8; 56];
            self.update(&pad[..pad_len]);
        }
        self.update(&bit_len.to_be_bytes());
        let mut out = String::with_capacity(64);
        for word in self.state {
            use std::fmt::Write;
            let _ = write!(&mut out, "{word:08x}");
        }
        out
    }

    fn compress(&mut self, block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for (i, slot) in w.iter_mut().enumerate().take(16) {
            let j = i * 4;
            *slot = u32::from_be_bytes([block[j], block[j + 1], block[j + 2], block[j + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = self.state;
        for (&k_i, &w_i) in Self::K.iter().zip(w.iter()) {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(k_i)
                .wrapping_add(w_i);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        self.state[0] = self.state[0].wrapping_add(a);
        self.state[1] = self.state[1].wrapping_add(b);
        self.state[2] = self.state[2].wrapping_add(c);
        self.state[3] = self.state[3].wrapping_add(d);
        self.state[4] = self.state[4].wrapping_add(e);
        self.state[5] = self.state[5].wrapping_add(f);
        self.state[6] = self.state[6].wrapping_add(g);
        self.state[7] = self.state[7].wrapping_add(h);
    }
}

/// Deterministically removes a staged temporary attachment file if it exists.
/// Returns `true` if the file existed and was deleted.
pub fn cleanup_staged_attachment_file(file_path: &str) -> bool {
    if file_path.trim().is_empty() {
        return false;
    }
    let path = Path::new(file_path);
    if path
        .components()
        .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        return false;
    }
    if let Some(parent) = path.parent() {
        let Ok(parent_meta) = fs::symlink_metadata(parent) else {
            return false;
        };
        if !parent_meta.file_type().is_dir() || parent_meta.file_type().is_symlink() {
            return false;
        }
    }
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    if !meta.file_type().is_file() || meta.file_type().is_symlink() {
        return false;
    }
    fs::remove_file(path).is_ok()
}

/// Guards against TOCTOU on a staged attachment file by rejecting symlinks, verifying exact total
/// byte length (<= 25 MiB), streaming the requested slice in 64 KiB chunks, and verifying SHA-256.
pub fn verify_staged_attachment_slice(
    file_path: &str,
    offset: u64,
    length: u64,
    expected_total_bytes: u64,
    expected_chunk_sha256: &str,
) -> Result<Vec<u8>, String> {
    if length == 0 || length > MAX_ATTACHMENT_CHUNK_BYTES as u64 {
        return Err("invalid_upload_chunk_length".to_owned());
    }
    if expected_total_bytes == 0 || expected_total_bytes > MAX_ATTACHMENT_BYTES {
        return Err("attachment_exceeds_25mib_cap".to_owned());
    }
    let path = Path::new(file_path);
    let sym_meta =
        fs::symlink_metadata(path).map_err(|e| format!("staged_file_stat_failed: {e}"))?;
    if !sym_meta.file_type().is_file() {
        return Err("staged_file_must_be_regular_file".to_owned());
    }
    if sym_meta.len() != expected_total_bytes {
        return Err(format!(
            "toctou_size_mismatch: expected {expected_total_bytes}, actual {}",
            sym_meta.len()
        ));
    }
    let mut file = File::open(path).map_err(|e| format!("staged_file_open_failed: {e}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let open_meta = file
            .metadata()
            .map_err(|e| format!("staged_file_fstat_failed: {e}"))?;
        if open_meta.dev() != sym_meta.dev() || open_meta.ino() != sym_meta.ino() {
            return Err("toctou_inode_mismatch".to_owned());
        }
    }
    file.seek(SeekFrom::Start(offset))
        .map_err(|e| format!("staged_file_seek_failed: {e}"))?;

    let mut out = Vec::with_capacity(length as usize);
    let mut hasher = StreamingSha256::new();
    let mut buf = [0u8; ATTACHMENT_STREAM_BUFFER_BYTES];
    let mut remaining = length as usize;
    while remaining > 0 {
        let to_read = remaining.min(buf.len());
        let n = file
            .read(&mut buf[..to_read])
            .map_err(|e| format!("staged_file_read_failed: {e}"))?;
        if n == 0 {
            return Err("toctou_unexpected_eof".to_owned());
        }
        hasher.update(&buf[..n]);
        out.extend_from_slice(&buf[..n]);
        remaining -= n;
    }
    let actual_sha = hasher.finalize_hex();
    if !actual_sha.eq_ignore_ascii_case(expected_chunk_sha256.trim()) {
        return Err("toctou_chunk_sha256_mismatch".to_owned());
    }
    Ok(out)
}

/// Computes bounded exponential backoff delay in milliseconds (500ms * 2^attempt, capped at 30s),
/// honoring numeric `Retry-After` seconds when provided by the server.
#[must_use]
pub fn compute_backoff_ms(attempt: u32, retry_after_header: Option<&str>) -> u64 {
    if let Some(raw) = retry_after_header
        && let Ok(secs) = raw.trim().parse::<u64>()
    {
        return secs.saturating_mul(1000).clamp(250, 30_000);
    }
    let factor = 1u64.checked_shl(attempt.min(6)).unwrap_or(64);
    500u64.saturating_mul(factor).min(30_000)
}

fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn map_activity_kind(raw: &str) -> ActivityItemKind {
    match raw.to_ascii_lowercase().as_str() {
        "run" => ActivityItemKind::Run,
        "watch" => ActivityItemKind::Watch,
        "approval" => ActivityItemKind::Approval,
        "completed" => ActivityItemKind::Completed,
        _ => ActivityItemKind::System,
    }
}

fn map_message_role(raw: &str) -> MessageRole {
    match raw.to_ascii_lowercase().as_str() {
        "user" => MessageRole::User,
        "assistant" => MessageRole::Assistant,
        _ => MessageRole::System,
    }
}

/// Outbound HTTP or SSE request queued by Rust for execution by Swift `URLSession`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosTransportRequest {
    pub request_id: String,
    pub generation: u64,
    pub session_epoch: u64,
    pub identity: TransportIdentityEnvelope,
    pub method: String,
    pub url: String,
    pub headers: BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub body: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub body_base64: Option<String>,
    /// Optional local file path for streaming chunked attachment uploads without Base64 JSON blowup.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub upload_file_path: Option<String>,
    /// Byte offset inside `upload_file_path` for this chunk.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub upload_file_offset: Option<u64>,
    /// Exact byte length to read from `upload_file_path` for this chunk.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub upload_file_length: Option<u64>,
    pub is_sse: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_after_ms: Option<u64>,
}

/// Response envelope returned from `aiagent_ios_poll_transport_requests_json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosPollTransportRequestsResponse {
    pub ok: bool,
    pub generation: u64,
    pub session_epoch: u64,
    pub cancelled_before_generation: u64,
    pub identity: TransportIdentityEnvelope,
    pub requests: Vec<IosTransportRequest>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Raw HTTP response submitted from Swift `URLSession` back into Rust.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosTransportResponse {
    pub request_id: String,
    pub generation: u64,
    #[serde(default)]
    pub session_epoch: Option<u64>,
    #[serde(default)]
    pub identity: Option<TransportIdentityEnvelope>,
    pub status: u16,
    #[serde(default)]
    pub headers: BTreeMap<String, String>,
    #[serde(default)]
    pub body: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

/// Raw SSE chunk / lifecycle event submitted from Swift `URLSessionDataDelegate` back into Rust.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosSseChunk {
    pub request_id: String,
    pub generation: u64,
    #[serde(default)]
    pub session_epoch: Option<u64>,
    #[serde(default)]
    pub identity: Option<TransportIdentityEnvelope>,
    #[serde(default)]
    pub chunk: Option<String>,
    #[serde(default)]
    pub event_id: Option<String>,
    #[serde(default)]
    pub event_type: Option<String>,
    #[serde(default)]
    pub data: Option<String>,
    #[serde(default)]
    pub status: Option<u16>,
    #[serde(default)]
    pub connected: bool,
    #[serde(default)]
    pub disconnected: bool,
    #[serde(default)]
    pub error: Option<String>,
}

/// Result returned from `aiagent_ios_submit_transport_response_json` and `aiagent_ios_submit_sse_event_json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosTransportSubmitResult {
    pub ok: bool,
    pub ignored_stale: bool,
    pub retry_scheduled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_after_ms: Option<u64>,
    pub event_count: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Commands sent from the iOS session into the transport backend.
#[derive(Debug)]
pub enum IosWorkerCommand {
    LoginWithToken {
        token: String,
        session_epoch: u64,
    },
    VerifySession {
        bearer_token: Option<String>,
        session_cookie: Option<String>,
        csrf_token: Option<String>,
        session_epoch: u64,
    },
    LoadWorkspace {
        session_epoch: u64,
    },
    LoadSpaceChannels {
        session_epoch: u64,
        space_id: String,
    },
    FetchMessages {
        session_epoch: u64,
        channel_id: String,
        before: Option<String>,
        after: Option<String>,
    },
    SendMessage {
        session_epoch: u64,
        channel_id: String,
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    CreatePersonalChatAndSendMessage {
        session_epoch: u64,
        chat_id: String,
        channel_id: String,
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    UploadAttachment {
        session_epoch: u64,
        local_id: String,
        filename: String,
        mime_type: String,
        byte_length: u64,
        content_base64: String,
        sha256: String,
    },
    StartChunkedAttachmentUpload {
        session_epoch: u64,
        local_id: String,
        filename: String,
        mime_type: String,
        byte_length: u64,
        sha256: String,
        file_path: String,
        chunk_size: usize,
        chunk_sha256s: Vec<String>,
        idempotency_key: String,
        operation_snapshot: AttachmentOperationSnapshot,
    },
    CancelAttachmentUpload {
        local_id: Option<String>,
        attachment_operation_id: Option<u64>,
    },
    CancelTask {
        session_epoch: u64,
        task_id: String,
        idempotency_key: String,
        emergency: bool,
    },
    ReconcileTaskStatus {
        session_epoch: u64,
        task_id: String,
    },
    RollbackStudioToLkg {
        session_epoch: u64,
        release_id: Option<String>,
    },
    DownloadArtifact {
        session_epoch: u64,
        artifact_id: String,
    },
    SubmitApprovalDecision {
        session_epoch: u64,
        approval_id: String,
        decision: String,
        request_sha256: String,
        record_version: u64,
        goal_revision: u64,
        idempotency_key: String,
        logical_op_id: String,
        now_ms: u64,
    },
    ConnectSse {
        session_epoch: u64,
        channel_id: String,
        last_event_id: Option<String>,
        revocation_epoch: u64,
        cancel_flag: Arc<AtomicBool>,
    },
    ParityHttpRequest {
        session_epoch: u64,
        request: crate::parity::IosParityTransportRequest,
    },
    Logout {
        session_epoch: u64,
    },
    Shutdown,
}

/// Asynchronous results emitted by the transport backend and polled via `aiagent_ios_poll_events_json`.
#[derive(Debug)]
pub enum IosWorkerEvent {
    SessionVerified {
        session_epoch: u64,
        auth_mode: AuthMode,
        principal_label: Option<String>,
        account_id: String,
        tenant_id: Option<String>,
        workspace_id: String,
        revocation_epoch: u64,
        capabilities: Capabilities,
        csrf_token: Option<String>,
    },
    SessionVerificationFailed {
        session_epoch: u64,
        reason: String,
    },
    WorkspaceLoaded {
        session_epoch: u64,
        spaces: Vec<SpaceSummary>,
        channels_by_space: BTreeMap<String, Vec<ChannelSummary>>,
        chats: Vec<PersonalChatSummary>,
        activity_items: Vec<ActivityItem>,
        badge_counts: ActivityBadgeCounts,
    },
    SpacesLoaded {
        session_epoch: u64,
        spaces: Vec<SpaceSummary>,
    },
    SpaceChannelsLoaded {
        session_epoch: u64,
        space_id: String,
        channels: Vec<ChannelSummary>,
    },
    ChatsLoaded {
        session_epoch: u64,
        chats: Vec<PersonalChatSummary>,
    },
    ActivityLoaded {
        session_epoch: u64,
        items: Vec<ActivityItem>,
        badge_counts: ActivityBadgeCounts,
    },
    ModelsLoaded {
        session_epoch: u64,
        models: Vec<String>,
    },
    StudioStateLoaded {
        session_epoch: u64,
        active_release_id: Option<String>,
    },
    MessagesLoaded {
        session_epoch: u64,
        channel_id: String,
        items: Vec<ChatMessage>,
        page_info: KeysetPageInfo,
        preserve_older: bool,
    },
    MessageSent {
        session_epoch: u64,
        channel_id: String,
        logical_op_id: String,
        message: Box<ChatMessage>,
    },
    MessageSendFailed {
        session_epoch: u64,
        logical_op_id: String,
        reason: String,
        outcome_unknown: bool,
    },
    PersonalChatCreated {
        session_epoch: u64,
        chat: PersonalChatSummary,
    },
    AttachmentUploadProgress {
        session_epoch: u64,
        local_id: String,
        upload_id: String,
        uploaded_bytes: u64,
        total_bytes: u64,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    AttachmentUploaded {
        session_epoch: u64,
        local_id: String,
        upload_id: String,
        artifact_id: String,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    AttachmentUploadFailed {
        session_epoch: u64,
        local_id: String,
        reason: String,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    TaskControlConfirmed {
        session_epoch: u64,
        task_id: String,
        state: String,
    },
    TaskControlRejected {
        session_epoch: u64,
        task_id: String,
        status: u16,
        reason: String,
    },
    TaskControlOutcomeUnknown {
        session_epoch: u64,
        task_id: String,
        reason: String,
    },
    TaskControlReconciled {
        session_epoch: u64,
        task_id: String,
        state: String,
    },
    ParityHttpResponse {
        session_epoch: u64,
        identity: crate::routes::TransportIdentityEnvelope,
        request_kind: String,
        status: u16,
        body: String,
    },
    ArtifactDownloaded {
        session_epoch: u64,
        artifact_id: String,
        mime_type: String,
        bytes: Vec<u8>,
    },
    ApprovalSettled {
        session_epoch: u64,
        approval_id: String,
        logical_op_id: String,
        result: ApprovalSettleResult,
        now_ms: u64,
    },
    SseConnected {
        session_epoch: u64,
        channel_id: String,
    },
    SseEvent {
        session_epoch: u64,
        event: SseIncomingEvent,
    },
    SseHttpStatus {
        session_epoch: u64,
        status_code: u16,
    },
    SseDisconnected {
        session_epoch: u64,
        reason: String,
    },
    LoggedOut {
        session_epoch: u64,
    },
    RetryScheduled {
        session_epoch: u64,
        operation: String,
        status: u16,
        attempt: u32,
        delay_ms: u64,
    },
    TransportError {
        session_epoch: u64,
        operation: String,
        message: String,
    },
}

// ============================================================================
// Production iOS Transport Queue (Apple URLSession Adapter Backend)
// ============================================================================

#[derive(Debug, Clone)]
enum UploadPayloadSource {
    InlineBase64 {
        content_base64: String,
        sha256: String,
        byte_length: u64,
    },
    ChunkedFile {
        file_path: String,
        byte_length: u64,
        chunk_size: usize,
        chunk_sha256s: Vec<String>,
    },
}

#[derive(Debug, Clone)]
enum PendingOpKind {
    LoginWithToken,
    VerifySession,
    Logout,
    LoadSpaces,
    LoadSpaceChannels {
        space_id: String,
    },
    LoadChats,
    LoadActivity,
    LoadModels,
    LoadStudioState,
    RollbackStudioToLkg,
    FetchMessages {
        channel_id: String,
        preserve_older: bool,
    },
    CreatePersonalChatAndSendMessage {
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    SendMessage {
        channel_id: String,
        logical_op_id: String,
    },
    UploadAttachmentInit {
        local_id: String,
        source: UploadPayloadSource,
        idempotency_key: String,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    UploadAttachmentChunk {
        local_id: String,
        upload_id: String,
        chunk_index: usize,
        total_chunks: usize,
        uploaded_bytes_after_chunk: u64,
        total_bytes: u64,
        source: UploadPayloadSource,
        idempotency_key: String,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    UploadAttachmentComplete {
        local_id: String,
        upload_id: String,
        staged_file_path: Option<String>,
        operation_snapshot: Option<AttachmentOperationSnapshot>,
    },
    DownloadArtifact {
        artifact_id: String,
    },
    SubmitApprovalDecision {
        approval_id: String,
        decision: String,
        logical_op_id: String,
        now_ms: u64,
    },
    CancelTask {
        task_id: String,
    },
    ReconcileTaskStatus {
        task_id: String,
    },
    ParityHttp {
        identity: crate::routes::TransportIdentityEnvelope,
        request_kind: String,
    },
}

impl PendingOpKind {
    fn label(&self) -> &'static str {
        match self {
            Self::LoginWithToken => "login",
            Self::VerifySession => "verify_session",
            Self::Logout => "logout",
            Self::LoadSpaces => "load_spaces",
            Self::LoadSpaceChannels { .. } => "load_space_channels",
            Self::LoadChats => "load_chats",
            Self::LoadActivity => "load_activity",
            Self::LoadModels => "load_models",
            Self::LoadStudioState => "load_studio_state",
            Self::RollbackStudioToLkg => "rollback_studio_to_lkg",
            Self::FetchMessages { .. } => "fetch_messages",
            Self::CreatePersonalChatAndSendMessage { .. } => "create_personal_chat_and_send",
            Self::SendMessage { .. } => "send_message",
            Self::UploadAttachmentInit { .. } => "upload_init",
            Self::UploadAttachmentChunk { .. } => "upload_chunk",
            Self::UploadAttachmentComplete { .. } => "upload_complete",
            Self::DownloadArtifact { .. } => "download_artifact",
            Self::SubmitApprovalDecision { .. } => "submit_approval_decision",
            Self::CancelTask { .. } => "cancel_task",
            Self::ReconcileTaskStatus { .. } => "reconcile_task_status",
            Self::ParityHttp { .. } => "parity_http",
        }
    }

    fn is_retryable(&self) -> bool {
        matches!(
            self,
            Self::LoadSpaces
                | Self::LoadSpaceChannels { .. }
                | Self::LoadChats
                | Self::LoadActivity
                | Self::LoadModels
                | Self::LoadStudioState
                | Self::FetchMessages { .. }
                | Self::SendMessage { .. }
                | Self::UploadAttachmentChunk { .. }
                | Self::UploadAttachmentComplete { .. }
                | Self::DownloadArtifact { .. }
                | Self::SubmitApprovalDecision { .. }
                | Self::ReconcileTaskStatus { .. }
                | Self::ParityHttp { .. }
        )
    }

    fn attachment_snapshot(&self) -> Option<&AttachmentOperationSnapshot> {
        match self {
            Self::UploadAttachmentInit {
                operation_snapshot, ..
            }
            | Self::UploadAttachmentChunk {
                operation_snapshot, ..
            }
            | Self::UploadAttachmentComplete {
                operation_snapshot, ..
            } => operation_snapshot.as_ref(),
            _ => None,
        }
    }

    fn staged_file_path(&self) -> Option<&str> {
        match self {
            Self::UploadAttachmentInit {
                source: UploadPayloadSource::ChunkedFile { file_path, .. },
                ..
            }
            | Self::UploadAttachmentChunk {
                source: UploadPayloadSource::ChunkedFile { file_path, .. },
                ..
            } => Some(file_path.as_str()),
            Self::UploadAttachmentComplete {
                staged_file_path, ..
            } => staged_file_path.as_deref(),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
struct InFlightRequest {
    generation: u64,
    session_epoch: u64,
    identity: TransportIdentityEnvelope,
    attempt: u32,
    kind: PendingOpKind,
    method: String,
    endpoint: String,
    extra_headers: BTreeMap<String, String>,
    body: Option<String>,
    body_base64: Option<String>,
    upload_file_path: Option<String>,
    upload_file_offset: Option<u64>,
    upload_file_length: Option<u64>,
}

#[derive(Debug, Clone)]
struct ActiveSseStream {
    generation: u64,
    session_epoch: u64,
    identity: TransportIdentityEnvelope,
    channel_id: String,
    revocation_epoch: u64,
    last_event_id: Option<String>,
    line_buffer: String,
    cur_id: Option<String>,
    cur_event: Option<String>,
    cur_data_lines: Vec<String>,
}

impl ActiveSseStream {
    fn new(
        generation: u64,
        session_epoch: u64,
        identity: TransportIdentityEnvelope,
        channel_id: String,
        revocation_epoch: u64,
        last_event_id: Option<String>,
    ) -> Self {
        Self {
            generation,
            session_epoch,
            identity,
            channel_id,
            revocation_epoch,
            last_event_id,
            line_buffer: String::new(),
            cur_id: None,
            cur_event: None,
            cur_data_lines: Vec::new(),
        }
    }

    /// Feeds raw SSE text chunk and returns complete `(id, event, data)` frames.
    fn push_chunk(&mut self, chunk: &str) -> Vec<(Option<String>, Option<String>, String)> {
        let mut frames = Vec::new();
        self.line_buffer.push_str(chunk);

        while let Some(newline_idx) = self.line_buffer.find('\n') {
            let mut line = self.line_buffer[..newline_idx].to_owned();
            self.line_buffer.drain(..=newline_idx);
            if line.ends_with('\r') {
                line.pop();
            }

            if line.is_empty() {
                if !self.cur_data_lines.is_empty() || self.cur_event.is_some() {
                    let data = self.cur_data_lines.join("\n");
                    let id = self.cur_id.take();
                    if let Some(ref new_id) = id {
                        self.last_event_id = Some(new_id.clone());
                    }
                    let ev = self.cur_event.take();
                    self.cur_data_lines.clear();
                    frames.push((id, ev, data));
                }
                continue;
            }

            if line.starts_with(':') {
                continue;
            }

            let (field, value) = match line.split_once(':') {
                Some((k, v)) => (k, v.strip_prefix(' ').unwrap_or(v)),
                None => (line.as_str(), ""),
            };
            match field {
                "id" => self.cur_id = Some(value.to_owned()),
                "event" => self.cur_event = Some(value.to_owned()),
                "data" => self.cur_data_lines.push(value.to_owned()),
                "retry" => {
                    // Server reconnect hint; reconnect policy is governed by Rust backoff state.
                }
                other => {
                    let _ = other;
                }
            }
        }

        frames
    }
}

/// Pure-Rust DTOs for parsing backend JSON responses inside `AppleUrlSessionTransportQueue`
/// without depending on `client-transport` (enabling zero-stub `aarch64-apple-ios` builds).
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireAuthSessionDto {
    #[serde(default)]
    authenticated: bool,
    #[serde(default)]
    auth_mode: Option<String>,
    #[serde(default)]
    tenant_id: Option<String>,
    #[serde(default)]
    user_id: Option<String>,
    #[serde(default)]
    workspace_id: Option<String>,
    #[serde(default)]
    csrf_token: Option<String>,
    #[serde(default)]
    revocation_epoch: Option<u64>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireItemsEnvelope<T> {
    #[serde(default = "Vec::new")]
    items: Vec<T>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireSpaceDto {
    id: String,
    name: String,
    #[serde(default)]
    default_channel_id: Option<String>,
    #[serde(default)]
    pinned: bool,
    #[serde(default)]
    archived: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireChannelDto {
    id: String,
    space_id: String,
    name: String,
    #[serde(default)]
    description: String,
    #[serde(default)]
    pinned: bool,
    #[serde(default)]
    archived: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WirePersonalChatDto {
    id: String,
    #[serde(default)]
    default_channel_id: Option<String>,
    title: String,
    #[serde(default)]
    pinned: bool,
    #[serde(default)]
    archived: bool,
    #[serde(default)]
    updated_at: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireActivityBadgeCountsDto {
    #[serde(default)]
    pending_approvals: u32,
    #[serde(default)]
    running_runs: u32,
    #[serde(default)]
    active_watches: u32,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireActivityItemDto {
    id: String,
    kind: String,
    title: String,
    #[serde(default)]
    status: String,
    #[serde(default)]
    created_at: Option<String>,
    #[serde(default)]
    task_id: Option<String>,
    #[serde(default)]
    channel_id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireActivityResponseDto {
    #[serde(default)]
    badge_counts: Option<WireActivityBadgeCountsDto>,
    #[serde(default)]
    items: Vec<WireActivityItemDto>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireMessageDto {
    id: String,
    channel_id: String,
    #[serde(default)]
    thread_id: Option<String>,
    role: String,
    content: String,
    #[serde(default)]
    created_at: Option<String>,
    #[serde(default)]
    run_id: Option<String>,
    #[serde(default)]
    artifact_ids: Vec<String>,
}

impl WireMessageDto {
    fn into_chat_message(self) -> ChatMessage {
        ChatMessage {
            id: self.id,
            channel_id: self.channel_id,
            thread_id: self.thread_id,
            role: map_message_role(&self.role),
            content: self.content,
            created_at: self.created_at.unwrap_or_default(),
            updated_at: None,
            reply_to_message_id: None,
            run_id: self.run_id,
            delivery_status: DeliveryStatus::Sent,
            artifact_ids: self.artifact_ids,
            ui_surface: None,
            pinned: false,
        }
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WirePageInfoDto {
    #[serde(default = "default_page_limit")]
    limit: u32,
    #[serde(default)]
    has_more_older: bool,
    #[serde(default)]
    has_more_newer: bool,
    #[serde(default)]
    oldest_cursor: Option<String>,
    #[serde(default)]
    newest_cursor: Option<String>,
    #[serde(default)]
    next_before_cursor: Option<String>,
    #[serde(default)]
    next_after_cursor: Option<String>,
}

fn default_page_limit() -> u32 {
    50
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireMessagesPageDto {
    #[serde(default)]
    items: Vec<WireMessageDto>,
    #[serde(default)]
    page_info: Option<WirePageInfoDto>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireSendMessageResponseDto {
    message: WireMessageDto,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireApprovalDecisionResponseDto {
    #[serde(default)]
    status: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireUploadInitResponseDto {
    #[serde(alias = "upload_id")]
    upload_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireUploadCompleteResponseDto {
    #[serde(alias = "artifact_id")]
    artifact_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WirePersonalChatEnvelopeDto {
    chat: WirePersonalChatDto,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireModelEntryDto {
    #[serde(default)]
    id: Option<String>,
    #[serde(default)]
    model: Option<String>,
}

impl WireModelEntryDto {
    fn into_model_id(self) -> Option<String> {
        self.model
            .filter(|s| !s.trim().is_empty())
            .or_else(|| self.id.filter(|s| !s.trim().is_empty()))
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireModelsResponseDto {
    #[serde(default)]
    models: Vec<WireModelEntryDto>,
    #[serde(default)]
    items: Vec<WireModelEntryDto>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireStudioStateDto {
    #[serde(default)]
    active_release_id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireTaskCancelResponseDto {
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    status: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireTaskRunDto {
    #[serde(default)]
    state: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct WireTaskStatusResponseDto {
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    run: Option<WireTaskRunDto>,
}

/// Production iOS transport command/response queue driven by Swift `URLSession`.
#[derive(Debug)]
pub struct AppleUrlSessionTransportQueue {
    base_url: String,
    session_instance_id: SessionInstanceId,
    transport_instance_id: TransportInstanceId,
    next_request_seq: u64,
    generation: u64,
    cancelled_before_generation: u64,
    current_session_epoch: u64,
    logged_out: bool,
    bearer_token: Option<String>,
    session_cookie: Option<String>,
    csrf_token: Option<String>,
    attachment_fence: AttachmentScopeFence,
    staged_files_by_op: HashMap<u64, String>,
    outbound_queue: VecDeque<IosTransportRequest>,
    in_flight: HashMap<String, InFlightRequest>,
    sse_streams: HashMap<String, ActiveSseStream>,
    events: VecDeque<IosWorkerEvent>,
}

impl Drop for AppleUrlSessionTransportQueue {
    fn drop(&mut self) {
        self.cleanup_all_staged_files();
        self.clear_credentials();
    }
}

impl AppleUrlSessionTransportQueue {
    #[must_use]
    pub fn new(base_url: String) -> Self {
        Self::new_with_session_instance(base_url, SessionInstanceId::next())
    }

    #[must_use]
    pub fn new_with_session_instance(
        base_url: String,
        session_instance_id: SessionInstanceId,
    ) -> Self {
        Self {
            base_url: base_url.trim_end_matches('/').to_owned(),
            session_instance_id,
            transport_instance_id: TransportInstanceId::next(),
            next_request_seq: 1,
            generation: 1,
            cancelled_before_generation: 0,
            current_session_epoch: 0,
            logged_out: false,
            bearer_token: None,
            session_cookie: None,
            csrf_token: None,
            attachment_fence: AttachmentScopeFence::default(),
            staged_files_by_op: HashMap::new(),
            outbound_queue: VecDeque::new(),
            in_flight: HashMap::new(),
            sse_streams: HashMap::new(),
            events: VecDeque::new(),
        }
    }

    #[must_use]
    pub fn identity_envelope(&self) -> TransportIdentityEnvelope {
        TransportIdentityEnvelope::new(
            self.session_instance_id,
            self.transport_instance_id,
            self.generation,
            self.base_url.clone(),
        )
    }

    #[must_use]
    pub const fn session_instance_id(&self) -> SessionInstanceId {
        self.session_instance_id
    }

    #[must_use]
    pub const fn transport_instance_id(&self) -> TransportInstanceId {
        self.transport_instance_id
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn cancelled_before_generation(&self) -> u64 {
        self.cancelled_before_generation
    }

    pub fn sync_session_epoch(&mut self, epoch: u64) {
        self.current_session_epoch = epoch;
    }

    pub fn sync_attachment_fence(&mut self, fence: AttachmentScopeFence) {
        let changed = self.attachment_fence != fence;
        self.attachment_fence = fence;
        if changed {
            self.purge_mismatched_attachment_ops();
        }
    }

    #[must_use]
    pub fn live_attachment_snapshot(
        &self,
        attachment_operation_id: u64,
    ) -> AttachmentOperationSnapshot {
        AttachmentOperationSnapshot {
            session_instance_id: self.session_instance_id.as_u64(),
            transport_instance_id: self.transport_instance_id.as_u64(),
            session_epoch: self.current_session_epoch,
            revocation_epoch: self.attachment_fence.revocation_epoch,
            backend_origin: self.base_url.clone(),
            principal_identity: self.attachment_fence.principal_identity.clone(),
            workspace_scope: self.attachment_fence.workspace_scope.clone(),
            draft_identity: self.attachment_fence.draft_identity.clone(),
            attachment_operation_id,
        }
    }

    fn verify_attachment_snapshot(
        &self,
        snap: &AttachmentOperationSnapshot,
    ) -> Result<(), AttachmentScopeMismatch> {
        let live = self.live_attachment_snapshot(snap.attachment_operation_id);
        snap.verify_matches(&live)
    }

    fn cleanup_staged_for_op(&mut self, op_id: Option<u64>, fallback_path: Option<&str>) {
        if let Some(id) = op_id
            && let Some(path) = self.staged_files_by_op.remove(&id)
        {
            cleanup_staged_attachment_file(&path);
            return;
        }
        if let Some(path) = fallback_path {
            cleanup_staged_attachment_file(path);
        }
    }

    pub fn cleanup_all_staged_files(&mut self) {
        for (_, path) in self.staged_files_by_op.drain() {
            cleanup_staged_attachment_file(&path);
        }
    }

    fn purge_mismatched_attachment_ops(&mut self) {
        let mut stale_req_ids = Vec::new();
        let mut stale_ops: Vec<(Option<u64>, Option<String>)> = Vec::new();
        for (req_id, entry) in &self.in_flight {
            if let Some(snap) = entry.kind.attachment_snapshot()
                && self.verify_attachment_snapshot(snap).is_err()
            {
                stale_req_ids.push(req_id.clone());
                stale_ops.push((
                    Some(snap.attachment_operation_id),
                    entry.kind.staged_file_path().map(str::to_owned),
                ));
            }
        }
        for req_id in &stale_req_ids {
            self.in_flight.remove(req_id);
        }
        if !stale_req_ids.is_empty() {
            self.outbound_queue
                .retain(|r| !stale_req_ids.iter().any(|id| id == &r.request_id));
        }
        for (op_id, path) in stale_ops {
            self.cleanup_staged_for_op(op_id, path.as_deref());
        }
    }

    fn clear_credentials(&mut self) {
        if let Some(mut s) = self.bearer_token.take() {
            // SAFETY: overwrite credential bytes with zeroes before dropping.
            unsafe {
                for b in s.as_bytes_mut() {
                    std::ptr::write_volatile(b, 0);
                }
            }
        }
        if let Some(mut s) = self.session_cookie.take() {
            unsafe {
                for b in s.as_bytes_mut() {
                    std::ptr::write_volatile(b, 0);
                }
            }
        }
        if let Some(mut s) = self.csrf_token.take() {
            unsafe {
                for b in s.as_bytes_mut() {
                    std::ptr::write_volatile(b, 0);
                }
            }
        }
    }

    /// Cancels all pending/in-flight HTTP & SSE requests by advancing the generation fence.
    pub fn cancel_all_in_flight(&mut self) {
        self.generation = self.generation.saturating_add(1);
        self.cancelled_before_generation = self.generation;
        self.outbound_queue.clear();
        self.in_flight.clear();
        self.sse_streams.clear();
        self.cleanup_all_staged_files();
    }

    /// Cancels only active SSE streams while leaving non-SSE requests intact.
    pub fn cancel_sse_streams(&mut self) {
        self.outbound_queue.retain(|r| !r.is_sse);
        self.sse_streams.clear();
    }

    fn build_headers(
        &self,
        method: &str,
        extra: &BTreeMap<String, String>,
        has_json_body: bool,
    ) -> BTreeMap<String, String> {
        let mut headers = BTreeMap::new();
        headers.insert("Accept".to_owned(), "application/json".to_owned());
        if has_json_body {
            headers.insert("Content-Type".to_owned(), "application/json".to_owned());
        }
        if let Some(ref cookie) = self.session_cookie {
            headers.insert("Cookie".to_owned(), cookie.clone());
        } else if let Some(ref bearer) = self.bearer_token {
            headers.insert("Authorization".to_owned(), format!("Bearer {bearer}"));
        }
        let is_mutating = matches!(method, "POST" | "PUT" | "PATCH" | "DELETE");
        if is_mutating && let Some(ref csrf) = self.csrf_token {
            headers.insert("X-CSRF-Token".to_owned(), csrf.clone());
        }
        for (k, v) in extra {
            headers.insert(k.clone(), v.clone());
        }
        headers
    }

    #[allow(clippy::too_many_arguments)]
    fn enqueue_http(
        &mut self,
        session_epoch: u64,
        method: &str,
        endpoint: String,
        extra_headers: BTreeMap<String, String>,
        body: Option<String>,
        body_base64: Option<String>,
        kind: PendingOpKind,
        attempt: u32,
        retry_after_ms: Option<u64>,
    ) {
        self.enqueue_http_with_file_slice(
            session_epoch,
            method,
            endpoint,
            extra_headers,
            body,
            body_base64,
            None,
            None,
            None,
            kind,
            attempt,
            retry_after_ms,
        );
    }

    #[allow(clippy::too_many_arguments)]
    fn enqueue_http_with_file_slice(
        &mut self,
        session_epoch: u64,
        method: &str,
        endpoint: String,
        extra_headers: BTreeMap<String, String>,
        body: Option<String>,
        body_base64: Option<String>,
        upload_file_path: Option<String>,
        upload_file_offset: Option<u64>,
        upload_file_length: Option<u64>,
        kind: PendingOpKind,
        attempt: u32,
        retry_after_ms: Option<u64>,
    ) {
        let seq = self.next_request_seq;
        self.next_request_seq = self.next_request_seq.saturating_add(1);
        let request_id = format!("ios-req-{seq}");
        let url = format!("{}{}", self.base_url, endpoint);
        let headers = self.build_headers(method, &extra_headers, body.is_some());
        let generation = self.generation;
        let identity = self.identity_envelope();

        self.in_flight.insert(
            request_id.clone(),
            InFlightRequest {
                generation,
                session_epoch,
                identity: identity.clone(),
                attempt,
                kind,
                method: method.to_owned(),
                endpoint,
                extra_headers,
                body: body.clone(),
                body_base64: body_base64.clone(),
                upload_file_path: upload_file_path.clone(),
                upload_file_offset,
                upload_file_length,
            },
        );
        self.outbound_queue.push_back(IosTransportRequest {
            request_id,
            generation,
            session_epoch,
            identity,
            method: method.to_owned(),
            url,
            headers,
            body,
            body_base64,
            upload_file_path,
            upload_file_offset,
            upload_file_length,
            is_sse: false,
            retry_after_ms,
        });
    }

    pub fn enqueue_command(&mut self, cmd: IosWorkerCommand) {
        match cmd {
            IosWorkerCommand::Shutdown => {
                self.cancel_all_in_flight();
                self.clear_credentials();
            }
            IosWorkerCommand::LoginWithToken {
                token,
                session_epoch,
            } => {
                self.logged_out = false;
                self.current_session_epoch = session_epoch;
                let body = serde_json::json!({ "token": token }).to_string();
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    ROUTE_AUTH_SESSION.to_owned(),
                    BTreeMap::new(),
                    Some(body),
                    None,
                    PendingOpKind::LoginWithToken,
                    0,
                    None,
                );
            }
            IosWorkerCommand::VerifySession {
                bearer_token,
                session_cookie,
                csrf_token,
                session_epoch,
            } => {
                self.logged_out = false;
                self.current_session_epoch = session_epoch;
                self.clear_credentials();
                self.bearer_token = bearer_token.filter(|s| !s.trim().is_empty());
                self.session_cookie = session_cookie.filter(|s| !s.trim().is_empty());
                self.csrf_token = csrf_token.filter(|s| !s.trim().is_empty());
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    ROUTE_AUTH_SESSION.to_owned(),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::VerifySession,
                    0,
                    None,
                );
            }
            IosWorkerCommand::LoadWorkspace { session_epoch } => {
                if self.logged_out {
                    return;
                }
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    ROUTE_UI_SPACES.to_owned(),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadSpaces,
                    0,
                    None,
                );
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    ROUTE_UI_CHATS.to_owned(),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadChats,
                    0,
                    None,
                );
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    route_ui_activity("all", 100),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadActivity,
                    0,
                    None,
                );
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    ROUTE_MODELS.to_owned(),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadModels,
                    0,
                    None,
                );
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    ROUTE_UI_STUDIO_STATE.to_owned(),
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadStudioState,
                    0,
                    None,
                );
            }
            IosWorkerCommand::LoadSpaceChannels {
                session_epoch,
                space_id,
            } => {
                if self.logged_out {
                    return;
                }
                let endpoint = route_ui_space_channels(&space_id);
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    endpoint,
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::LoadSpaceChannels { space_id },
                    0,
                    None,
                );
            }
            IosWorkerCommand::FetchMessages {
                session_epoch,
                channel_id,
                before,
                after,
            } => {
                if self.logged_out {
                    return;
                }
                let preserve_older = before.is_some();
                let mut params = vec!["limit=50".to_owned()];
                if let Some(b) = before {
                    params.push(format!("before={b}"));
                }
                if let Some(a) = after {
                    params.push(format!("after={a}"));
                }
                let qs = params.join("&");
                let endpoint = route_ui_channel_messages(&channel_id, Some(&qs));
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    endpoint,
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::FetchMessages {
                        channel_id,
                        preserve_older,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::SendMessage {
                session_epoch,
                channel_id,
                content,
                model,
                artifact_ids,
                idempotency_key,
                logical_op_id,
            } => {
                if self.logged_out {
                    return;
                }
                let mut extra = BTreeMap::new();
                extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                let body = serde_json::json!({
                    "content": content,
                    "model": model,
                    "artifactIds": artifact_ids,
                    "idempotencyKey": idempotency_key,
                    "dispatchTask": true,
                })
                .to_string();
                let endpoint = route_ui_channel_messages(&channel_id, None);
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    endpoint,
                    extra,
                    Some(body),
                    None,
                    PendingOpKind::SendMessage {
                        channel_id,
                        logical_op_id,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::CreatePersonalChatAndSendMessage {
                session_epoch,
                chat_id: _,
                channel_id: _,
                content,
                model,
                artifact_ids,
                idempotency_key,
                logical_op_id,
            } => {
                if self.logged_out {
                    return;
                }
                let title: String = {
                    let trimmed = content.trim();
                    if trimmed.is_empty() {
                        "New Chat".to_owned()
                    } else {
                        trimmed.chars().take(48).collect()
                    }
                };
                let body = serde_json::json!({ "title": title }).to_string();
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    ROUTE_UI_CHATS.to_owned(),
                    BTreeMap::new(),
                    Some(body),
                    None,
                    PendingOpKind::CreatePersonalChatAndSendMessage {
                        content,
                        model,
                        artifact_ids,
                        idempotency_key,
                        logical_op_id,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::UploadAttachment {
                session_epoch,
                local_id,
                filename,
                mime_type,
                byte_length,
                content_base64,
                sha256,
            } => {
                if self.logged_out {
                    return;
                }
                let idempotency_key = format!("ios-upload-{local_id}");
                let mut extra = BTreeMap::new();
                extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                let body = serde_json::json!({
                    "fileName": filename,
                    "declaredMediaType": mime_type,
                    "mediaType": mime_type,
                    "byteLength": byte_length,
                    "sha256": sha256,
                    "idempotencyKey": idempotency_key,
                })
                .to_string();
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    ROUTE_MULTIMODAL_UPLOADS.to_owned(),
                    extra,
                    Some(body),
                    None,
                    PendingOpKind::UploadAttachmentInit {
                        local_id,
                        source: UploadPayloadSource::InlineBase64 {
                            content_base64,
                            sha256,
                            byte_length,
                        },
                        idempotency_key,
                        operation_snapshot: None,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::StartChunkedAttachmentUpload {
                session_epoch,
                local_id,
                filename,
                mime_type,
                byte_length,
                sha256,
                file_path,
                chunk_size,
                chunk_sha256s,
                idempotency_key,
                operation_snapshot,
            } => {
                if self.logged_out
                    || self
                        .verify_attachment_snapshot(&operation_snapshot)
                        .is_err()
                {
                    cleanup_staged_attachment_file(&file_path);
                    return;
                }
                self.staged_files_by_op.insert(
                    operation_snapshot.attachment_operation_id,
                    file_path.clone(),
                );
                let mut extra = BTreeMap::new();
                extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                let body = serde_json::json!({
                    "fileName": filename,
                    "declaredMediaType": mime_type,
                    "mediaType": mime_type,
                    "byteLength": byte_length,
                    "sha256": sha256,
                    "idempotencyKey": idempotency_key,
                })
                .to_string();
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    ROUTE_MULTIMODAL_UPLOADS.to_owned(),
                    extra,
                    Some(body),
                    None,
                    PendingOpKind::UploadAttachmentInit {
                        local_id,
                        source: UploadPayloadSource::ChunkedFile {
                            file_path,
                            byte_length,
                            chunk_size,
                            chunk_sha256s,
                        },
                        idempotency_key,
                        operation_snapshot: Some(operation_snapshot),
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::CancelAttachmentUpload {
                local_id,
                attachment_operation_id,
            } => {
                let mut matched_req_ids = Vec::new();
                let mut to_clean: Vec<(Option<u64>, Option<String>)> = Vec::new();
                for (req_id, entry) in &self.in_flight {
                    let op_match = attachment_operation_id.is_some_and(|id| {
                        entry
                            .kind
                            .attachment_snapshot()
                            .is_some_and(|s| s.attachment_operation_id == id)
                    });
                    let local_match = local_id.as_deref().is_some_and(|lid| match &entry.kind {
                        PendingOpKind::UploadAttachmentInit { local_id: l, .. }
                        | PendingOpKind::UploadAttachmentChunk { local_id: l, .. }
                        | PendingOpKind::UploadAttachmentComplete { local_id: l, .. } => l == lid,
                        _ => false,
                    });
                    if op_match || local_match {
                        matched_req_ids.push(req_id.clone());
                        to_clean.push((
                            entry
                                .kind
                                .attachment_snapshot()
                                .map(|s| s.attachment_operation_id),
                            entry.kind.staged_file_path().map(str::to_owned),
                        ));
                    }
                }
                for req_id in &matched_req_ids {
                    self.in_flight.remove(req_id);
                }
                if !matched_req_ids.is_empty() {
                    self.outbound_queue
                        .retain(|r| !matched_req_ids.iter().any(|id| id == &r.request_id));
                }
                if let Some(op_id) = attachment_operation_id {
                    self.cleanup_staged_for_op(Some(op_id), None);
                }
                for (op_id, path) in to_clean {
                    self.cleanup_staged_for_op(op_id, path.as_deref());
                }
            }
            IosWorkerCommand::CancelTask {
                session_epoch,
                task_id,
                idempotency_key,
                emergency: _,
            } => {
                if self.logged_out {
                    return;
                }
                let mut extra = BTreeMap::new();
                extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                let endpoint = route_task_action(&task_id, "cancel");
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    endpoint,
                    extra,
                    Some("{}".to_owned()),
                    None,
                    PendingOpKind::CancelTask { task_id },
                    0,
                    None,
                );
            }
            IosWorkerCommand::ReconcileTaskStatus {
                session_epoch,
                task_id,
            } => {
                if self.logged_out {
                    return;
                }
                let endpoint = format!("/v1/tasks/{task_id}");
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    endpoint,
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::ReconcileTaskStatus { task_id },
                    0,
                    None,
                );
            }
            IosWorkerCommand::ParityHttpRequest {
                session_epoch,
                request,
            } => {
                if self.logged_out {
                    return;
                }
                let mut extra = BTreeMap::new();
                if let Some(idem) = request
                    .idempotency_key
                    .as_ref()
                    .filter(|s| !s.trim().is_empty())
                {
                    extra.insert("Idempotency-Key".to_owned(), idem.clone());
                }
                self.enqueue_http(
                    session_epoch,
                    &request.method,
                    request.path,
                    extra,
                    request.body_json,
                    None,
                    PendingOpKind::ParityHttp {
                        identity: request.identity,
                        request_kind: request.request_kind,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::RollbackStudioToLkg {
                session_epoch,
                release_id,
            } => {
                if self.logged_out {
                    return;
                }
                let body = serde_json::json!({ "releaseId": release_id }).to_string();
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    ROUTE_UI_STUDIO_ROLLBACK.to_owned(),
                    BTreeMap::new(),
                    Some(body),
                    None,
                    PendingOpKind::RollbackStudioToLkg,
                    0,
                    None,
                );
            }
            IosWorkerCommand::DownloadArtifact {
                session_epoch,
                artifact_id,
            } => {
                if self.logged_out {
                    return;
                }
                let endpoint = route_artifact_download(&artifact_id);
                self.enqueue_http(
                    session_epoch,
                    "GET",
                    endpoint,
                    BTreeMap::new(),
                    None,
                    None,
                    PendingOpKind::DownloadArtifact { artifact_id },
                    0,
                    None,
                );
            }
            IosWorkerCommand::SubmitApprovalDecision {
                session_epoch,
                approval_id,
                decision,
                request_sha256,
                record_version,
                goal_revision,
                idempotency_key,
                logical_op_id,
                now_ms,
            } => {
                if self.logged_out {
                    return;
                }
                let mut extra = BTreeMap::new();
                extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                let body = serde_json::json!({
                    "schemaVersion": "1",
                    "decision": decision,
                    "requestSha256": request_sha256,
                    "recordVersion": record_version,
                    "goalRevision": goal_revision,
                    "idempotencyKey": idempotency_key,
                })
                .to_string();
                let endpoint = route_approval_decision(&approval_id);
                self.enqueue_http(
                    session_epoch,
                    "POST",
                    endpoint,
                    extra,
                    Some(body),
                    None,
                    PendingOpKind::SubmitApprovalDecision {
                        approval_id,
                        decision,
                        logical_op_id,
                        now_ms,
                    },
                    0,
                    None,
                );
            }
            IosWorkerCommand::ConnectSse {
                session_epoch,
                channel_id,
                last_event_id,
                revocation_epoch,
                ..
            } => {
                if self.logged_out {
                    return;
                }
                self.cancel_sse_streams();
                let seq = self.next_request_seq;
                self.next_request_seq = self.next_request_seq.saturating_add(1);
                let request_id = format!("ios-sse-{seq}");
                let mut extra = BTreeMap::new();
                extra.insert("Accept".to_owned(), "text/event-stream".to_owned());
                extra.insert("Cache-Control".to_owned(), "no-cache".to_owned());
                if let Some(ref cursor) = last_event_id {
                    extra.insert("Last-Event-ID".to_owned(), cursor.clone());
                }
                let headers = self.build_headers("GET", &extra, false);
                let endpoint = route_ui_channel_stream(&channel_id, None);
                let url = format!("{}{}", self.base_url, endpoint);
                let generation = self.generation;
                let identity = self.identity_envelope();
                self.sse_streams.insert(
                    request_id.clone(),
                    ActiveSseStream::new(
                        generation,
                        session_epoch,
                        identity.clone(),
                        channel_id,
                        revocation_epoch,
                        last_event_id,
                    ),
                );
                self.outbound_queue.push_back(IosTransportRequest {
                    request_id,
                    generation,
                    session_epoch,
                    identity,
                    method: "GET".to_owned(),
                    url,
                    headers,
                    body: None,
                    body_base64: None,
                    upload_file_path: None,
                    upload_file_offset: None,
                    upload_file_length: None,
                    is_sse: true,
                    retry_after_ms: None,
                });
            }
            IosWorkerCommand::Logout { session_epoch } => {
                self.logged_out = true;
                // Snapshot auth headers for the DELETE /v1/auth/session call, then cancel all
                // other in-flight tasks and clear local credentials immediately.
                let logout_headers = self.build_headers("DELETE", &BTreeMap::new(), false);
                self.cancel_all_in_flight();
                self.clear_credentials();

                let seq = self.next_request_seq;
                self.next_request_seq = self.next_request_seq.saturating_add(1);
                let request_id = format!("ios-req-{seq}");
                let generation = self.generation;
                let identity = self.identity_envelope();
                self.in_flight.insert(
                    request_id.clone(),
                    InFlightRequest {
                        generation,
                        session_epoch,
                        identity: identity.clone(),
                        attempt: 0,
                        kind: PendingOpKind::Logout,
                        method: "DELETE".to_owned(),
                        endpoint: ROUTE_AUTH_SESSION.to_owned(),
                        extra_headers: BTreeMap::new(),
                        body: None,
                        body_base64: None,
                        upload_file_path: None,
                        upload_file_offset: None,
                        upload_file_length: None,
                    },
                );
                self.outbound_queue.push_back(IosTransportRequest {
                    request_id,
                    generation,
                    session_epoch,
                    identity,
                    method: "DELETE".to_owned(),
                    url: format!("{}{}", self.base_url, ROUTE_AUTH_SESSION),
                    headers: logout_headers,
                    body: None,
                    body_base64: None,
                    upload_file_path: None,
                    upload_file_offset: None,
                    upload_file_length: None,
                    is_sse: false,
                    retry_after_ms: None,
                });
            }
        }
    }

    /// Drains all queued HTTP/SSE requests for Swift `URLSession` execution.
    pub fn poll_requests(&mut self) -> IosPollTransportRequestsResponse {
        let requests: Vec<IosTransportRequest> = self.outbound_queue.drain(..).collect();
        IosPollTransportRequestsResponse {
            ok: true,
            generation: self.generation,
            session_epoch: self.current_session_epoch,
            cancelled_before_generation: self.cancelled_before_generation,
            identity: self.identity_envelope(),
            requests,
            error: None,
        }
    }

    pub fn drain_events(&mut self) -> Vec<IosWorkerEvent> {
        self.events.drain(..).collect()
    }

    fn header_ci<'a>(headers: &'a BTreeMap<String, String>, name: &str) -> Option<&'a str> {
        headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }

    fn extract_session_cookie(headers: &BTreeMap<String, String>) -> Option<String> {
        let raw = Self::header_ci(headers, "set-cookie")?;
        let pair = raw.split(';').next()?.trim();
        if pair.is_empty() {
            None
        } else {
            Some(pair.to_owned())
        }
    }

    fn emit_auth_session(&mut self, session_epoch: u64, dto: WireAuthSessionDto) {
        if !dto.authenticated {
            self.events
                .push_back(IosWorkerEvent::SessionVerificationFailed {
                    session_epoch,
                    reason: "server_reported_unauthenticated".to_owned(),
                });
            return;
        }
        if let Some(ref csrf) = dto.csrf_token
            && !csrf.trim().is_empty()
        {
            self.csrf_token = Some(csrf.clone());
        }
        let auth_mode = match dto.auth_mode.as_deref() {
            Some(m)
                if m.eq_ignore_ascii_case("session_cookie") || m.eq_ignore_ascii_case("cookie") =>
            {
                AuthMode::SessionCookie
            }
            _ => AuthMode::BearerToken,
        };
        let account_id = dto
            .user_id
            .clone()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "verified-user".to_owned());
        let workspace_id = dto
            .workspace_id
            .clone()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "ws-default".to_owned());
        let capabilities = Capabilities::sanitized_from_server(Capabilities {
            can_send_messages: true,
            can_approve: true,
            ..Capabilities::default()
        });
        self.events.push_back(IosWorkerEvent::SessionVerified {
            session_epoch,
            auth_mode,
            principal_label: dto.user_id,
            account_id,
            tenant_id: dto.tenant_id,
            workspace_id,
            revocation_epoch: dto.revocation_epoch.unwrap_or(1),
            capabilities,
            csrf_token: dto.csrf_token,
        });
    }

    /// Processes a raw HTTP response delivered by Swift `URLSession`.
    pub fn submit_response(&mut self, resp: IosTransportResponse) -> IosTransportSubmitResult {
        let Some(ref incoming_identity) = resp.identity else {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        };
        if self
            .identity_envelope()
            .verify_match(incoming_identity)
            .is_err()
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if resp.generation < self.cancelled_before_generation {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        let Some(entry) = self.in_flight.remove(&resp.request_id) else {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        };

        if let Some(ref incoming_identity) = resp.identity
            && entry.identity.verify_match(incoming_identity).is_err()
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if entry.generation != resp.generation
            || entry.generation < self.cancelled_before_generation
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if let Some(ep) = resp.session_epoch
            && ep != entry.session_epoch
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        // Discard responses arriving for a stale epoch or stale session instance (including stale Logout).
        if entry.session_epoch != self.current_session_epoch
            || entry.identity.session_instance_id != self.session_instance_id
        {
            let op_id = entry
                .kind
                .attachment_snapshot()
                .map(|s| s.attachment_operation_id);
            let path = entry.kind.staged_file_path().map(str::to_owned);
            self.cleanup_staged_for_op(op_id, path.as_deref());
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        // Current-session Logout always completes locally regardless of network status.
        if matches!(entry.kind, PendingOpKind::Logout) {
            self.events.push_back(IosWorkerEvent::LoggedOut {
                session_epoch: entry.session_epoch,
            });
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 1,
                error: None,
            };
        }

        if self.logged_out {
            let op_id = entry
                .kind
                .attachment_snapshot()
                .map(|s| s.attachment_operation_id);
            let path = entry.kind.staged_file_path().map(str::to_owned);
            self.cleanup_staged_for_op(op_id, path.as_deref());
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        // Attachment operation scope/identity fencing (F1-01): fail closed if ANY snapshot
        // field changed since file-picker selection (principal, workspace/channel, draft,
        // revocation epoch, origin, session/transport instance).
        if let Some(snap) = entry.kind.attachment_snapshot()
            && self.verify_attachment_snapshot(snap).is_err()
        {
            let op_id = Some(snap.attachment_operation_id);
            let path = entry.kind.staged_file_path().map(str::to_owned);
            self.cleanup_staged_for_op(op_id, path.as_deref());
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        let before_events = self.events.len();

        // Transport-level error (status == 0 or error string present without HTTP status).
        if let Some(err_msg) = resp.error.filter(|e| !e.trim().is_empty())
            && resp.status == 0
        {
            match entry.kind {
                PendingOpKind::LoginWithToken | PendingOpKind::VerifySession => {
                    self.events
                        .push_back(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch: entry.session_epoch,
                            reason: err_msg,
                        });
                }
                PendingOpKind::SendMessage { logical_op_id, .. }
                | PendingOpKind::CreatePersonalChatAndSendMessage { logical_op_id, .. } => {
                    self.events.push_back(IosWorkerEvent::MessageSendFailed {
                        session_epoch: entry.session_epoch,
                        logical_op_id,
                        reason: err_msg,
                        outcome_unknown: true,
                    });
                }
                PendingOpKind::SubmitApprovalDecision {
                    approval_id,
                    logical_op_id,
                    now_ms,
                    ..
                } => {
                    self.events.push_back(IosWorkerEvent::ApprovalSettled {
                        session_epoch: entry.session_epoch,
                        approval_id,
                        logical_op_id,
                        result: ApprovalSettleResult::TransportUnknown { reason: err_msg },
                        now_ms,
                    });
                }
                PendingOpKind::UploadAttachmentInit {
                    local_id,
                    source,
                    operation_snapshot,
                    ..
                } => {
                    let op_id = operation_snapshot
                        .as_ref()
                        .map(|s| s.attachment_operation_id);
                    let path = match &source {
                        UploadPayloadSource::ChunkedFile { file_path, .. } => {
                            Some(file_path.as_str())
                        }
                        UploadPayloadSource::InlineBase64 { .. } => None,
                    };
                    self.cleanup_staged_for_op(op_id, path);
                    self.events
                        .push_back(IosWorkerEvent::AttachmentUploadFailed {
                            session_epoch: entry.session_epoch,
                            local_id,
                            reason: err_msg,
                            operation_snapshot,
                        });
                }
                PendingOpKind::UploadAttachmentChunk {
                    local_id,
                    source,
                    operation_snapshot,
                    ..
                } => {
                    let op_id = operation_snapshot
                        .as_ref()
                        .map(|s| s.attachment_operation_id);
                    let path = match &source {
                        UploadPayloadSource::ChunkedFile { file_path, .. } => {
                            Some(file_path.as_str())
                        }
                        UploadPayloadSource::InlineBase64 { .. } => None,
                    };
                    self.cleanup_staged_for_op(op_id, path);
                    self.events
                        .push_back(IosWorkerEvent::AttachmentUploadFailed {
                            session_epoch: entry.session_epoch,
                            local_id,
                            reason: err_msg,
                            operation_snapshot,
                        });
                }
                PendingOpKind::UploadAttachmentComplete {
                    local_id,
                    staged_file_path,
                    operation_snapshot,
                    ..
                } => {
                    let op_id = operation_snapshot
                        .as_ref()
                        .map(|s| s.attachment_operation_id);
                    self.cleanup_staged_for_op(op_id, staged_file_path.as_deref());
                    self.events
                        .push_back(IosWorkerEvent::AttachmentUploadFailed {
                            session_epoch: entry.session_epoch,
                            local_id,
                            reason: err_msg,
                            operation_snapshot,
                        });
                }
                PendingOpKind::CancelTask { task_id, .. }
                | PendingOpKind::ReconcileTaskStatus { task_id } => {
                    self.events
                        .push_back(IosWorkerEvent::TaskControlOutcomeUnknown {
                            session_epoch: entry.session_epoch,
                            task_id,
                            reason: err_msg,
                        });
                }
                PendingOpKind::ParityHttp {
                    identity,
                    request_kind,
                } => {
                    self.events.push_back(IosWorkerEvent::ParityHttpResponse {
                        session_epoch: entry.session_epoch,
                        identity,
                        request_kind,
                        status: 0,
                        body: err_msg,
                    });
                }
                other => {
                    self.events.push_back(IosWorkerEvent::TransportError {
                        session_epoch: entry.session_epoch,
                        operation: other.label().to_owned(),
                        message: err_msg,
                    });
                }
            }
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }

        // Handle 401 Unauthorized / 403 Forbidden.
        // For Task Control 403 (unauthorized task / policy denial), emit TaskControlRejected
        // without falsely marking stop success. For 401 or other endpoints, fail closed, cancel
        // SSE/staged uploads, and require server re-verification.
        if resp.status == 403
            && let PendingOpKind::ParityHttp {
                identity,
                request_kind,
            } = entry.kind
        {
            let body_str = resp.body.clone().unwrap_or_default();
            self.events.push_back(IosWorkerEvent::ParityHttpResponse {
                session_epoch: entry.session_epoch,
                identity,
                request_kind,
                status: 403,
                body: body_str,
            });
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }
        if resp.status == 403
            && let PendingOpKind::CancelTask { task_id, .. }
            | PendingOpKind::ReconcileTaskStatus { task_id } = entry.kind
        {
            self.events.push_back(IosWorkerEvent::TaskControlRejected {
                session_epoch: entry.session_epoch,
                task_id,
                status: 403,
                reason: "http_status_403".to_owned(),
            });
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }
        if resp.status == 401 || resp.status == 403 {
            if let PendingOpKind::CancelTask { task_id, .. }
            | PendingOpKind::ReconcileTaskStatus { task_id } = entry.kind
            {
                self.events.push_back(IosWorkerEvent::TaskControlRejected {
                    session_epoch: entry.session_epoch,
                    task_id,
                    status: resp.status,
                    reason: format!("http_status_{}", resp.status),
                });
            }
            self.cleanup_all_staged_files();
            self.cancel_sse_streams();
            self.events
                .push_back(IosWorkerEvent::SessionVerificationFailed {
                    session_epoch: entry.session_epoch,
                    reason: format!("http_status_{}", resp.status),
                });
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }

        // Handle 429 Too Many Requests / 5xx Server Error with bounded exponential backoff retry.
        if resp.status == 429 || (500..=599).contains(&resp.status) {
            if entry.kind.is_retryable() && entry.attempt < MAX_RETRY_ATTEMPTS {
                let retry_after = Self::header_ci(&resp.headers, "retry-after");
                let delay_ms = compute_backoff_ms(entry.attempt, retry_after);
                let next_attempt = entry.attempt.saturating_add(1);
                let op_label = entry.kind.label().to_owned();
                self.enqueue_http_with_file_slice(
                    entry.session_epoch,
                    &entry.method,
                    entry.endpoint,
                    entry.extra_headers,
                    entry.body,
                    entry.body_base64,
                    entry.upload_file_path,
                    entry.upload_file_offset,
                    entry.upload_file_length,
                    entry.kind,
                    next_attempt,
                    Some(delay_ms),
                );
                self.events.push_back(IosWorkerEvent::RetryScheduled {
                    session_epoch: entry.session_epoch,
                    operation: op_label,
                    status: resp.status,
                    attempt: next_attempt,
                    delay_ms,
                });
                return IosTransportSubmitResult {
                    ok: true,
                    ignored_stale: false,
                    retry_scheduled: true,
                    retry_after_ms: Some(delay_ms),
                    event_count: self.events.len().saturating_sub(before_events),
                    error: None,
                };
            }

            let reason = format!("http_status_{}", resp.status);
            self.emit_terminal_http_error(entry, resp.status, reason);
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }

        // Handle non-2xx statuses (e.g., 400, 404, 409, 410).
        if !(200..=299).contains(&resp.status) {
            let reason = format!("http_status_{}", resp.status);
            self.emit_terminal_http_error(entry, resp.status, reason);
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }

        // 2xx success path: dispatch by operation kind.
        let body_str = resp.body.as_deref().unwrap_or("");
        match entry.kind {
            PendingOpKind::LoginWithToken => {
                if let Some(cookie) = Self::extract_session_cookie(&resp.headers) {
                    self.session_cookie = Some(cookie);
                }
                match serde_json::from_str::<WireAuthSessionDto>(body_str) {
                    Ok(dto) => self.emit_auth_session(entry.session_epoch, dto),
                    Err(err) => {
                        self.events
                            .push_back(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch: entry.session_epoch,
                                reason: format!("invalid_auth_json: {err}"),
                            });
                    }
                }
            }
            PendingOpKind::VerifySession => {
                match serde_json::from_str::<WireAuthSessionDto>(body_str) {
                    Ok(dto) => self.emit_auth_session(entry.session_epoch, dto),
                    Err(err) => {
                        self.events
                            .push_back(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch: entry.session_epoch,
                                reason: format!("invalid_auth_json: {err}"),
                            });
                    }
                }
            }
            PendingOpKind::LoadSpaces => {
                match serde_json::from_str::<WireItemsEnvelope<WireSpaceDto>>(body_str) {
                    Ok(env) => {
                        let mut spaces = Vec::with_capacity(env.items.len());
                        let mut space_ids = Vec::with_capacity(env.items.len());
                        for s in env.items {
                            space_ids.push(s.id.clone());
                            spaces.push(SpaceSummary {
                                space_id: s.id,
                                name: s.name,
                                default_channel_id: s.default_channel_id,
                                pinned: s.pinned,
                                archived: s.archived,
                            });
                        }
                        self.events.push_back(IosWorkerEvent::SpacesLoaded {
                            session_epoch: entry.session_epoch,
                            spaces,
                        });
                        for space_id in space_ids {
                            let endpoint = route_ui_space_channels(&space_id);
                            self.enqueue_http(
                                entry.session_epoch,
                                "GET",
                                endpoint,
                                BTreeMap::new(),
                                None,
                                None,
                                PendingOpKind::LoadSpaceChannels { space_id },
                                0,
                                None,
                            );
                        }
                    }
                    Err(err) => {
                        self.events.push_back(IosWorkerEvent::TransportError {
                            session_epoch: entry.session_epoch,
                            operation: "load_spaces".to_owned(),
                            message: format!("invalid_spaces_json: {err}"),
                        });
                    }
                }
            }
            PendingOpKind::LoadSpaceChannels { space_id } => {
                match serde_json::from_str::<WireItemsEnvelope<WireChannelDto>>(body_str) {
                    Ok(env) => {
                        let channels = env
                            .items
                            .into_iter()
                            .map(|c| ChannelSummary {
                                channel_id: c.id,
                                space_id: c.space_id,
                                name: c.name,
                                topic: if c.description.is_empty() {
                                    None
                                } else {
                                    Some(c.description)
                                },
                                unread_count: 0,
                                pinned: c.pinned,
                                archived: c.archived,
                            })
                            .collect();
                        self.events.push_back(IosWorkerEvent::SpaceChannelsLoaded {
                            session_epoch: entry.session_epoch,
                            space_id,
                            channels,
                        });
                    }
                    Err(err) => {
                        self.events.push_back(IosWorkerEvent::TransportError {
                            session_epoch: entry.session_epoch,
                            operation: "load_space_channels".to_owned(),
                            message: format!("invalid_channels_json: {err}"),
                        });
                    }
                }
            }
            PendingOpKind::LoadChats => {
                if let Ok(env) =
                    serde_json::from_str::<WireItemsEnvelope<WirePersonalChatDto>>(body_str)
                {
                    let chats = env
                        .items
                        .into_iter()
                        .map(|c| PersonalChatSummary {
                            chat_id: c.id.clone(),
                            channel_id: c.default_channel_id.unwrap_or(c.id),
                            title: c.title,
                            pinned: c.pinned,
                            archived: c.archived,
                            updated_at: c.updated_at.unwrap_or_default(),
                        })
                        .collect();
                    self.events.push_back(IosWorkerEvent::ChatsLoaded {
                        session_epoch: entry.session_epoch,
                        chats,
                    });
                }
            }
            PendingOpKind::LoadActivity => {
                if let Ok(act) = serde_json::from_str::<WireActivityResponseDto>(body_str) {
                    let items = act
                        .items
                        .into_iter()
                        .map(|item| ActivityItem {
                            id: item.id,
                            kind: map_activity_kind(&item.kind),
                            title: item.title,
                            status: item.status,
                            created_at: item.created_at.unwrap_or_default(),
                            task_id: item.task_id,
                            channel_id: item.channel_id,
                        })
                        .collect();
                    let badge_counts =
                        act.badge_counts
                            .map_or_else(ActivityBadgeCounts::default, |b| ActivityBadgeCounts {
                                pending_approvals: b.pending_approvals,
                                running_runs: b.running_runs,
                                active_watches: b.active_watches,
                            });
                    self.events.push_back(IosWorkerEvent::ActivityLoaded {
                        session_epoch: entry.session_epoch,
                        items,
                        badge_counts,
                    });
                }
            }
            PendingOpKind::LoadModels => {
                if let Ok(env) = serde_json::from_str::<WireModelsResponseDto>(body_str) {
                    let raw_list = if !env.models.is_empty() {
                        env.models
                    } else {
                        env.items
                    };
                    let models: Vec<String> = raw_list
                        .into_iter()
                        .filter_map(WireModelEntryDto::into_model_id)
                        .collect();
                    self.events.push_back(IosWorkerEvent::ModelsLoaded {
                        session_epoch: entry.session_epoch,
                        models,
                    });
                }
            }
            PendingOpKind::LoadStudioState | PendingOpKind::RollbackStudioToLkg => {
                if let Ok(dto) = serde_json::from_str::<WireStudioStateDto>(body_str) {
                    self.events.push_back(IosWorkerEvent::StudioStateLoaded {
                        session_epoch: entry.session_epoch,
                        active_release_id: dto.active_release_id,
                    });
                }
            }
            PendingOpKind::FetchMessages {
                channel_id,
                preserve_older,
            } => match serde_json::from_str::<WireMessagesPageDto>(body_str) {
                Ok(page) => {
                    let items = page
                        .items
                        .into_iter()
                        .map(WireMessageDto::into_chat_message)
                        .collect();
                    let pi = page.page_info;
                    let page_info = KeysetPageInfo {
                        limit: pi.as_ref().map_or(50, |p| p.limit),
                        has_more_before: pi.as_ref().is_some_and(|p| p.has_more_older),
                        has_more_after: pi.as_ref().is_some_and(|p| p.has_more_newer),
                        oldest_cursor: pi.as_ref().and_then(|p| p.oldest_cursor.clone()),
                        newest_cursor: pi.as_ref().and_then(|p| p.newest_cursor.clone()),
                        next_before_cursor: pi.as_ref().and_then(|p| p.next_before_cursor.clone()),
                        next_after_cursor: pi.as_ref().and_then(|p| p.next_after_cursor.clone()),
                    };
                    self.events.push_back(IosWorkerEvent::MessagesLoaded {
                        session_epoch: entry.session_epoch,
                        channel_id,
                        items,
                        page_info,
                        preserve_older,
                    });
                }
                Err(err) => {
                    self.events.push_back(IosWorkerEvent::TransportError {
                        session_epoch: entry.session_epoch,
                        operation: "fetch_messages".to_owned(),
                        message: format!("invalid_messages_json: {err}"),
                    });
                }
            },
            PendingOpKind::CreatePersonalChatAndSendMessage {
                content,
                model,
                artifact_ids,
                idempotency_key,
                logical_op_id,
            } => {
                let parsed_chat = serde_json::from_str::<WirePersonalChatEnvelopeDto>(body_str)
                    .map(|env| env.chat)
                    .or_else(|_| serde_json::from_str::<WirePersonalChatDto>(body_str));
                match parsed_chat {
                    Ok(chat_dto) => {
                        let real_channel_id = chat_dto
                            .default_channel_id
                            .clone()
                            .unwrap_or_else(|| chat_dto.id.clone());
                        let summary = PersonalChatSummary {
                            chat_id: chat_dto.id,
                            channel_id: real_channel_id.clone(),
                            title: chat_dto.title,
                            pinned: chat_dto.pinned,
                            archived: chat_dto.archived,
                            updated_at: chat_dto.updated_at.unwrap_or_default(),
                        };
                        self.events.push_back(IosWorkerEvent::PersonalChatCreated {
                            session_epoch: entry.session_epoch,
                            chat: summary,
                        });
                        let mut extra = BTreeMap::new();
                        extra.insert("Idempotency-Key".to_owned(), idempotency_key.clone());
                        let body = serde_json::json!({
                            "content": content,
                            "model": model,
                            "artifactIds": artifact_ids,
                            "idempotencyKey": idempotency_key,
                            "dispatchTask": true,
                        })
                        .to_string();
                        let endpoint = route_ui_channel_messages(&real_channel_id, None);
                        self.enqueue_http(
                            entry.session_epoch,
                            "POST",
                            endpoint,
                            extra,
                            Some(body),
                            None,
                            PendingOpKind::SendMessage {
                                channel_id: real_channel_id,
                                logical_op_id,
                            },
                            0,
                            None,
                        );
                    }
                    Err(err) => {
                        self.events.push_back(IosWorkerEvent::MessageSendFailed {
                            session_epoch: entry.session_epoch,
                            logical_op_id,
                            reason: format!("invalid_create_chat_json: {err}"),
                            outcome_unknown: false,
                        });
                    }
                }
            }
            PendingOpKind::SendMessage {
                channel_id,
                logical_op_id,
            } => match serde_json::from_str::<WireSendMessageResponseDto>(body_str) {
                Ok(dto) => {
                    self.events.push_back(IosWorkerEvent::MessageSent {
                        session_epoch: entry.session_epoch,
                        channel_id,
                        logical_op_id,
                        message: Box::new(dto.message.into_chat_message()),
                    });
                }
                Err(err) => {
                    self.events.push_back(IosWorkerEvent::MessageSendFailed {
                        session_epoch: entry.session_epoch,
                        logical_op_id,
                        reason: format!("invalid_message_json: {err}"),
                        outcome_unknown: false,
                    });
                }
            },
            PendingOpKind::UploadAttachmentInit {
                local_id,
                source,
                idempotency_key,
                operation_snapshot,
            } => match serde_json::from_str::<WireUploadInitResponseDto>(body_str) {
                Ok(dto) => {
                    let upload_id = dto.upload_id;
                    match &source {
                        UploadPayloadSource::InlineBase64 {
                            content_base64,
                            sha256,
                            byte_length,
                        } => {
                            let mut extra = BTreeMap::new();
                            extra.insert("X-Chunk-Sha256".to_owned(), sha256.clone());
                            extra.insert(
                                "Content-Type".to_owned(),
                                "application/octet-stream".to_owned(),
                            );
                            let endpoint = route_multimodal_upload_chunk(&upload_id, 0);
                            let body_b64 = content_base64.clone();
                            let total_bytes = *byte_length;
                            self.enqueue_http(
                                entry.session_epoch,
                                "PUT",
                                endpoint,
                                extra,
                                None,
                                Some(body_b64),
                                PendingOpKind::UploadAttachmentChunk {
                                    local_id,
                                    upload_id,
                                    chunk_index: 0,
                                    total_chunks: 1,
                                    uploaded_bytes_after_chunk: total_bytes,
                                    total_bytes,
                                    source,
                                    idempotency_key,
                                    operation_snapshot,
                                },
                                0,
                                None,
                            );
                        }
                        UploadPayloadSource::ChunkedFile {
                            file_path,
                            byte_length,
                            chunk_size,
                            chunk_sha256s,
                        } => {
                            let total_chunks = chunk_sha256s.len();
                            let first_len = (*chunk_size as u64).min(*byte_length);
                            let mut extra = BTreeMap::new();
                            extra.insert("X-Chunk-Sha256".to_owned(), chunk_sha256s[0].clone());
                            extra.insert(
                                "Content-Type".to_owned(),
                                "application/octet-stream".to_owned(),
                            );
                            let endpoint = route_multimodal_upload_chunk(&upload_id, 0);
                            let path_clone = file_path.clone();
                            let total_bytes = *byte_length;
                            self.enqueue_http_with_file_slice(
                                entry.session_epoch,
                                "PUT",
                                endpoint,
                                extra,
                                None,
                                None,
                                Some(path_clone),
                                Some(0),
                                Some(first_len),
                                PendingOpKind::UploadAttachmentChunk {
                                    local_id,
                                    upload_id,
                                    chunk_index: 0,
                                    total_chunks,
                                    uploaded_bytes_after_chunk: first_len,
                                    total_bytes,
                                    source,
                                    idempotency_key,
                                    operation_snapshot,
                                },
                                0,
                                None,
                            );
                        }
                    }
                }
                Err(err) => {
                    let op_id = operation_snapshot
                        .as_ref()
                        .map(|s| s.attachment_operation_id);
                    let path = match &source {
                        UploadPayloadSource::ChunkedFile { file_path, .. } => {
                            Some(file_path.as_str())
                        }
                        UploadPayloadSource::InlineBase64 { .. } => None,
                    };
                    self.cleanup_staged_for_op(op_id, path);
                    self.events
                        .push_back(IosWorkerEvent::AttachmentUploadFailed {
                            session_epoch: entry.session_epoch,
                            local_id,
                            reason: format!("invalid_upload_init_json: {err}"),
                            operation_snapshot,
                        });
                }
            },
            PendingOpKind::UploadAttachmentChunk {
                local_id,
                upload_id,
                chunk_index,
                total_chunks,
                uploaded_bytes_after_chunk,
                total_bytes,
                source,
                idempotency_key,
                operation_snapshot,
            } => {
                self.events
                    .push_back(IosWorkerEvent::AttachmentUploadProgress {
                        session_epoch: entry.session_epoch,
                        local_id: local_id.clone(),
                        upload_id: upload_id.clone(),
                        uploaded_bytes: uploaded_bytes_after_chunk,
                        total_bytes,
                        operation_snapshot: operation_snapshot.clone(),
                    });
                let next_index = chunk_index + 1;
                if next_index < total_chunks
                    && let UploadPayloadSource::ChunkedFile {
                        ref file_path,
                        byte_length,
                        chunk_size,
                        ref chunk_sha256s,
                    } = source
                {
                    let offset = (next_index as u64).saturating_mul(chunk_size as u64);
                    let remaining = byte_length.saturating_sub(offset);
                    let next_len = (chunk_size as u64).min(remaining);
                    let mut extra = BTreeMap::new();
                    extra.insert(
                        "X-Chunk-Sha256".to_owned(),
                        chunk_sha256s[next_index].clone(),
                    );
                    extra.insert(
                        "Content-Type".to_owned(),
                        "application/octet-stream".to_owned(),
                    );
                    let endpoint = route_multimodal_upload_chunk(&upload_id, next_index);
                    let path_clone = file_path.clone();
                    self.enqueue_http_with_file_slice(
                        entry.session_epoch,
                        "PUT",
                        endpoint,
                        extra,
                        None,
                        None,
                        Some(path_clone),
                        Some(offset),
                        Some(next_len),
                        PendingOpKind::UploadAttachmentChunk {
                            local_id,
                            upload_id,
                            chunk_index: next_index,
                            total_chunks,
                            uploaded_bytes_after_chunk: offset.saturating_add(next_len),
                            total_bytes,
                            source,
                            idempotency_key,
                            operation_snapshot,
                        },
                        0,
                        None,
                    );
                } else {
                    let staged_file_path = match &source {
                        UploadPayloadSource::ChunkedFile { file_path, .. } => {
                            Some(file_path.clone())
                        }
                        UploadPayloadSource::InlineBase64 { .. } => None,
                    };
                    let endpoint = route_multimodal_upload_complete(&upload_id);
                    let mut extra = BTreeMap::new();
                    extra.insert("Idempotency-Key".to_owned(), idempotency_key);
                    self.enqueue_http(
                        entry.session_epoch,
                        "POST",
                        endpoint,
                        extra,
                        Some("{}".to_owned()),
                        None,
                        PendingOpKind::UploadAttachmentComplete {
                            local_id,
                            upload_id,
                            staged_file_path,
                            operation_snapshot,
                        },
                        0,
                        None,
                    );
                }
            }
            PendingOpKind::UploadAttachmentComplete {
                local_id,
                upload_id,
                staged_file_path,
                operation_snapshot,
            } => {
                let op_id = operation_snapshot
                    .as_ref()
                    .map(|s| s.attachment_operation_id);
                self.cleanup_staged_for_op(op_id, staged_file_path.as_deref());
                match serde_json::from_str::<WireUploadCompleteResponseDto>(body_str) {
                    Ok(dto) => {
                        self.events.push_back(IosWorkerEvent::AttachmentUploaded {
                            session_epoch: entry.session_epoch,
                            local_id,
                            upload_id,
                            artifact_id: dto.artifact_id,
                            operation_snapshot,
                        });
                    }
                    Err(err) => {
                        self.events
                            .push_back(IosWorkerEvent::AttachmentUploadFailed {
                                session_epoch: entry.session_epoch,
                                local_id,
                                reason: format!("invalid_upload_complete_json: {err}"),
                                operation_snapshot,
                            });
                    }
                }
            }
            PendingOpKind::DownloadArtifact { artifact_id } => {
                let mime_type = Self::header_ci(&resp.headers, "content-type")
                    .unwrap_or("application/octet-stream")
                    .to_owned();
                self.events.push_back(IosWorkerEvent::ArtifactDownloaded {
                    session_epoch: entry.session_epoch,
                    artifact_id,
                    mime_type,
                    bytes: body_str.as_bytes().to_vec(),
                });
            }
            PendingOpKind::SubmitApprovalDecision {
                approval_id,
                decision,
                logical_op_id,
                now_ms,
            } => {
                let result = match serde_json::from_str::<WireApprovalDecisionResponseDto>(body_str)
                {
                    Ok(dto) => {
                        let st = dto.status.to_ascii_lowercase();
                        if st.contains("approv") || decision.eq_ignore_ascii_case("approve") {
                            ApprovalSettleResult::ConfirmedApproved
                        } else if st.contains("expir") {
                            ApprovalSettleResult::Expired
                        } else {
                            ApprovalSettleResult::ConfirmedRejected
                        }
                    }
                    Err(_) => {
                        if decision.eq_ignore_ascii_case("approve") {
                            ApprovalSettleResult::ConfirmedApproved
                        } else {
                            ApprovalSettleResult::ConfirmedRejected
                        }
                    }
                };
                self.events.push_back(IosWorkerEvent::ApprovalSettled {
                    session_epoch: entry.session_epoch,
                    approval_id,
                    logical_op_id,
                    result,
                    now_ms,
                });
            }
            PendingOpKind::CancelTask { task_id, .. } => {
                match serde_json::from_str::<WireTaskCancelResponseDto>(body_str)
                    .ok()
                    .and_then(|dto| dto.state.or(dto.status))
                    .map(|s| s.trim().to_owned())
                    .filter(|s| !s.is_empty())
                {
                    Some(state) => {
                        let upper = state.to_ascii_uppercase();
                        if upper.contains("CANCEL") {
                            self.events.push_back(IosWorkerEvent::TaskControlConfirmed {
                                session_epoch: entry.session_epoch,
                                task_id,
                                state,
                            });
                        } else {
                            self.events
                                .push_back(IosWorkerEvent::TaskControlReconciled {
                                    session_epoch: entry.session_epoch,
                                    task_id,
                                    state,
                                });
                        }
                    }
                    None => {
                        self.events
                            .push_back(IosWorkerEvent::TaskControlOutcomeUnknown {
                                session_epoch: entry.session_epoch,
                                task_id,
                                reason: "malformed_cancel_response".to_owned(),
                            });
                    }
                }
            }
            PendingOpKind::ReconcileTaskStatus { task_id } => {
                match serde_json::from_str::<WireTaskStatusResponseDto>(body_str) {
                    Ok(dto) => {
                        let state = dto
                            .state
                            .or_else(|| dto.run.and_then(|r| r.state))
                            .filter(|s| !s.trim().is_empty())
                            .unwrap_or_else(|| "UNKNOWN".to_owned());
                        self.events
                            .push_back(IosWorkerEvent::TaskControlReconciled {
                                session_epoch: entry.session_epoch,
                                task_id,
                                state,
                            });
                    }
                    Err(err) => {
                        self.events
                            .push_back(IosWorkerEvent::TaskControlOutcomeUnknown {
                                session_epoch: entry.session_epoch,
                                task_id,
                                reason: format!("invalid_task_status_json: {err}"),
                            });
                    }
                }
            }
            PendingOpKind::ParityHttp {
                identity,
                request_kind,
            } => {
                self.events.push_back(IosWorkerEvent::ParityHttpResponse {
                    session_epoch: entry.session_epoch,
                    identity,
                    request_kind,
                    status: resp.status,
                    body: body_str.to_owned(),
                });
            }
            PendingOpKind::Logout => {}
        }

        IosTransportSubmitResult {
            ok: true,
            ignored_stale: false,
            retry_scheduled: false,
            retry_after_ms: None,
            event_count: self.events.len().saturating_sub(before_events),
            error: None,
        }
    }

    fn emit_terminal_http_error(&mut self, entry: InFlightRequest, status: u16, reason: String) {
        match entry.kind {
            PendingOpKind::LoginWithToken | PendingOpKind::VerifySession => {
                self.events
                    .push_back(IosWorkerEvent::SessionVerificationFailed {
                        session_epoch: entry.session_epoch,
                        reason,
                    });
            }
            PendingOpKind::SendMessage { logical_op_id, .. }
            | PendingOpKind::CreatePersonalChatAndSendMessage { logical_op_id, .. } => {
                self.events.push_back(IosWorkerEvent::MessageSendFailed {
                    session_epoch: entry.session_epoch,
                    logical_op_id,
                    reason,
                    outcome_unknown: false,
                });
            }
            PendingOpKind::SubmitApprovalDecision {
                approval_id,
                logical_op_id,
                now_ms,
                ..
            } => {
                let result = match status {
                    410 => ApprovalSettleResult::Expired,
                    409 => ApprovalSettleResult::TransportUnknown { reason },
                    _ => ApprovalSettleResult::TransportUnknown { reason },
                };
                self.events.push_back(IosWorkerEvent::ApprovalSettled {
                    session_epoch: entry.session_epoch,
                    approval_id,
                    logical_op_id,
                    result,
                    now_ms,
                });
            }
            PendingOpKind::UploadAttachmentInit {
                local_id,
                source,
                operation_snapshot,
                ..
            } => {
                let op_id = operation_snapshot
                    .as_ref()
                    .map(|s| s.attachment_operation_id);
                let path = match &source {
                    UploadPayloadSource::ChunkedFile { file_path, .. } => Some(file_path.as_str()),
                    UploadPayloadSource::InlineBase64 { .. } => None,
                };
                self.cleanup_staged_for_op(op_id, path);
                self.events
                    .push_back(IosWorkerEvent::AttachmentUploadFailed {
                        session_epoch: entry.session_epoch,
                        local_id,
                        reason,
                        operation_snapshot,
                    });
            }
            PendingOpKind::UploadAttachmentChunk {
                local_id,
                source,
                operation_snapshot,
                ..
            } => {
                let op_id = operation_snapshot
                    .as_ref()
                    .map(|s| s.attachment_operation_id);
                let path = match &source {
                    UploadPayloadSource::ChunkedFile { file_path, .. } => Some(file_path.as_str()),
                    UploadPayloadSource::InlineBase64 { .. } => None,
                };
                self.cleanup_staged_for_op(op_id, path);
                self.events
                    .push_back(IosWorkerEvent::AttachmentUploadFailed {
                        session_epoch: entry.session_epoch,
                        local_id,
                        reason,
                        operation_snapshot,
                    });
            }
            PendingOpKind::UploadAttachmentComplete {
                local_id,
                staged_file_path,
                operation_snapshot,
                ..
            } => {
                let op_id = operation_snapshot
                    .as_ref()
                    .map(|s| s.attachment_operation_id);
                self.cleanup_staged_for_op(op_id, staged_file_path.as_deref());
                self.events
                    .push_back(IosWorkerEvent::AttachmentUploadFailed {
                        session_epoch: entry.session_epoch,
                        local_id,
                        reason,
                        operation_snapshot,
                    });
            }
            PendingOpKind::CancelTask { task_id, .. } => {
                if (500..=599).contains(&status) {
                    self.events
                        .push_back(IosWorkerEvent::TaskControlOutcomeUnknown {
                            session_epoch: entry.session_epoch,
                            task_id,
                            reason,
                        });
                } else {
                    self.events.push_back(IosWorkerEvent::TaskControlRejected {
                        session_epoch: entry.session_epoch,
                        task_id,
                        status,
                        reason,
                    });
                }
            }
            PendingOpKind::ReconcileTaskStatus { task_id } => {
                if (500..=599).contains(&status) {
                    self.events
                        .push_back(IosWorkerEvent::TaskControlOutcomeUnknown {
                            session_epoch: entry.session_epoch,
                            task_id,
                            reason,
                        });
                } else {
                    self.events.push_back(IosWorkerEvent::TaskControlRejected {
                        session_epoch: entry.session_epoch,
                        task_id,
                        status,
                        reason,
                    });
                }
            }
            PendingOpKind::ParityHttp {
                identity,
                request_kind,
            } => {
                self.events.push_back(IosWorkerEvent::ParityHttpResponse {
                    session_epoch: entry.session_epoch,
                    identity,
                    request_kind,
                    status,
                    body: reason,
                });
            }
            other => {
                self.events.push_back(IosWorkerEvent::TransportError {
                    session_epoch: entry.session_epoch,
                    operation: other.label().to_owned(),
                    message: reason,
                });
            }
        }
    }

    /// Processes a raw SSE chunk or lifecycle update from Swift `URLSessionDataDelegate`.
    pub fn submit_sse_chunk(&mut self, sse: IosSseChunk) -> IosTransportSubmitResult {
        let Some(ref incoming_identity) = sse.identity else {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        };
        if self
            .identity_envelope()
            .verify_match(incoming_identity)
            .is_err()
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if self.logged_out || sse.generation < self.cancelled_before_generation {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        let Some(stream) = self.sse_streams.get_mut(&sse.request_id) else {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        };

        if let Some(ref incoming_identity) = sse.identity
            && stream.identity.verify_match(incoming_identity).is_err()
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if stream.generation != sse.generation || stream.session_epoch != self.current_session_epoch
        {
            self.sse_streams.remove(&sse.request_id);
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        if let Some(ep) = sse.session_epoch
            && ep != stream.session_epoch
        {
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: true,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: None,
            };
        }

        let session_epoch = stream.session_epoch;
        let channel_id = stream.channel_id.clone();
        let revocation_epoch = stream.revocation_epoch;
        let before_events = self.events.len();

        // Handle HTTP status on SSE handshake (401/403/410/429/5xx).
        if let Some(status) = sse.status
            && status != 200
        {
            self.sse_streams.remove(&sse.request_id);
            self.events.push_back(IosWorkerEvent::SseHttpStatus {
                session_epoch,
                status_code: status,
            });
            if status == 401 || status == 403 {
                self.events
                    .push_back(IosWorkerEvent::SessionVerificationFailed {
                        session_epoch,
                        reason: format!("sse_http_status_{status}"),
                    });
            }
            self.events.push_back(IosWorkerEvent::SseDisconnected {
                session_epoch,
                reason: if status == 410 {
                    "cursor_expired_410".to_owned()
                } else {
                    format!("http_status_{status}")
                },
            });
            return IosTransportSubmitResult {
                ok: true,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: self.events.len().saturating_sub(before_events),
                error: None,
            };
        }

        if sse.connected {
            self.events.push_back(IosWorkerEvent::SseConnected {
                session_epoch,
                channel_id,
            });
        }

        let mut parsed_frames = Vec::new();
        if let Some(ref raw_chunk) = sse.chunk
            && let Some(stream_mut) = self.sse_streams.get_mut(&sse.request_id)
        {
            parsed_frames.extend(stream_mut.push_chunk(raw_chunk));
        }
        if sse.data.is_some() || sse.event_type.is_some() {
            if let Some(ref id) = sse.event_id
                && let Some(stream_mut) = self.sse_streams.get_mut(&sse.request_id)
            {
                stream_mut.last_event_id = Some(id.clone());
            }
            parsed_frames.push((
                sse.event_id.clone(),
                sse.event_type.clone(),
                sse.data.clone().unwrap_or_default(),
            ));
        }

        let mut revoked = false;
        for (ev_id, ev_type, data) in parsed_frames {
            if let Some(incoming) = parse_wire_sse_frame(ev_id, ev_type.as_deref(), &data) {
                if let SseEventKind::RevocationEpoch {
                    revocation_epoch: observed,
                } = incoming.kind
                    && observed > revocation_epoch
                {
                    revoked = true;
                }
                self.events.push_back(IosWorkerEvent::SseEvent {
                    session_epoch,
                    event: incoming,
                });
            }
        }

        if revoked {
            self.sse_streams.remove(&sse.request_id);
            self.events.push_back(IosWorkerEvent::SseDisconnected {
                session_epoch,
                reason: "revocation_epoch_advanced".to_owned(),
            });
        } else if sse.disconnected {
            self.sse_streams.remove(&sse.request_id);
            let reason = sse.error.unwrap_or_else(|| "disconnected".to_owned());
            self.events.push_back(IosWorkerEvent::SseDisconnected {
                session_epoch,
                reason,
            });
        }

        IosTransportSubmitResult {
            ok: true,
            ignored_stale: false,
            retry_scheduled: false,
            retry_after_ms: None,
            event_count: self.events.len().saturating_sub(before_events),
            error: None,
        }
    }
}

fn parse_wire_sse_frame(
    event_id: Option<String>,
    event_type: Option<&str>,
    data: &str,
) -> Option<SseIncomingEvent> {
    let now = now_unix_ms();
    let ev = event_type.unwrap_or("").trim().to_ascii_lowercase();
    if ev == "heartbeat" || ev == "ping" {
        return Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind: SseEventKind::Heartbeat,
        });
    }

    let val: serde_json::Value = serde_json::from_str(data).ok()?;

    if (ev == "revocation_epoch" || val.get("revocationEpoch").is_some())
        && let Some(epoch) = val
            .get("revocationEpoch")
            .and_then(serde_json::Value::as_u64)
    {
        return Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind: SseEventKind::RevocationEpoch {
                revocation_epoch: epoch,
            },
        });
    }

    if (ev == "message.final" || val.get("message").is_some())
        && let Some(msg_val) = val.get("message")
        && let Ok(dto) = serde_json::from_value::<WireMessageDto>(msg_val.clone())
    {
        return Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind: SseEventKind::MessageFinal {
                message: Box::new(dto.into_chat_message()),
            },
        });
    }

    if ev == "message.delta" || val.get("delta").is_some() {
        let run_id = val
            .get("runId")
            .or_else(|| val.get("run_id"))
            .and_then(serde_json::Value::as_str)
            .unwrap_or("run-0")
            .to_owned();
        let task_id = val
            .get("taskId")
            .or_else(|| val.get("task_id"))
            .and_then(serde_json::Value::as_str)
            .map(str::to_owned);
        let reply_to_message_id = val
            .get("replyToMessageId")
            .or_else(|| val.get("reply_to_message_id"))
            .and_then(serde_json::Value::as_str)
            .map(str::to_owned);
        let seq = val
            .get("seq")
            .and_then(serde_json::Value::as_u64)
            .unwrap_or(0);
        let chunk_id = val
            .get("chunkId")
            .or_else(|| val.get("chunk_id"))
            .and_then(serde_json::Value::as_str)
            .map(str::to_owned)
            .unwrap_or_else(|| format!("chunk-{seq}"));
        let cursor = val
            .get("cursor")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .to_owned();
        let delta = val
            .get("delta")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .to_owned();
        return Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind: SseEventKind::MessageDelta {
                run_id,
                task_id,
                reply_to_message_id,
                chunk_id,
                cursor,
                seq,
                delta,
            },
        });
    }

    if ev == "run.state" || val.get("state").is_some() {
        let run_id = val
            .get("runId")
            .or_else(|| val.get("run_id"))
            .and_then(serde_json::Value::as_str)
            .unwrap_or("run-0")
            .to_owned();
        let task_id = val
            .get("taskId")
            .or_else(|| val.get("task_id"))
            .and_then(serde_json::Value::as_str)
            .map(str::to_owned);
        let state = val
            .get("state")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("running")
            .to_owned();
        return Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind: SseEventKind::RunState {
                run_id,
                task_id,
                state,
            },
        });
    }

    None
}

// ============================================================================
// Unified Transport Backend (Zero Stubs on target_os = "ios")
// ============================================================================

/// Transport backend owned by [`crate::IosSession`].
///
/// - On `target_os = "ios"`: unconditionally backed by [`AppleUrlSessionTransportQueue`].
/// - On non-iOS hosts: backed by [`AppleUrlSessionTransportQueue`] for all `https://` origins,
///   and optionally by `IosLoopbackWorker` when `allow-loopback-http` is enabled for `http://127.0.0.1`.
#[derive(Debug)]
pub enum IosTransportBackend {
    UrlSessionQueue(AppleUrlSessionTransportQueue),
    #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
    LoopbackWorker(loopback_worker::IosLoopbackWorker),
}

impl IosTransportBackend {
    #[must_use]
    pub fn new(base_url: String, session_instance_id: SessionInstanceId) -> Self {
        #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
        {
            if base_url.starts_with("http://") {
                return Self::LoopbackWorker(loopback_worker::IosLoopbackWorker::spawn(base_url));
            }
        }
        Self::UrlSessionQueue(AppleUrlSessionTransportQueue::new_with_session_instance(
            base_url,
            session_instance_id,
        ))
    }

    #[must_use]
    pub fn new_url_session_queue(base_url: String, session_instance_id: SessionInstanceId) -> Self {
        Self::UrlSessionQueue(AppleUrlSessionTransportQueue::new_with_session_instance(
            base_url,
            session_instance_id,
        ))
    }

    #[must_use]
    #[allow(unused_variables)]
    pub fn identity_envelope(
        &self,
        fallback_session_id: SessionInstanceId,
        fallback_origin: &str,
    ) -> TransportIdentityEnvelope {
        match self {
            Self::UrlSessionQueue(q) => q.identity_envelope(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => TransportIdentityEnvelope::new(
                fallback_session_id,
                TransportInstanceId::from_raw(0),
                1,
                fallback_origin.to_owned(),
            ),
        }
    }

    pub fn send(&mut self, cmd: IosWorkerCommand) -> Result<(), String> {
        match self {
            Self::UrlSessionQueue(q) => {
                q.enqueue_command(cmd);
                Ok(())
            }
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(w) => w.send(cmd),
        }
    }

    pub fn drain_events(&mut self) -> Vec<IosWorkerEvent> {
        match self {
            Self::UrlSessionQueue(q) => q.drain_events(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(w) => w.drain_events(),
        }
    }

    pub fn cancel_all_in_flight(&mut self) {
        match self {
            Self::UrlSessionQueue(q) => q.cancel_all_in_flight(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => {}
        }
    }

    pub fn cancel_sse_streams(&mut self) {
        match self {
            Self::UrlSessionQueue(q) => q.cancel_sse_streams(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => {}
        }
    }

    pub fn sync_session_epoch(&mut self, epoch: u64) {
        match self {
            Self::UrlSessionQueue(q) => q.sync_session_epoch(epoch),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => {}
        }
    }

    pub fn sync_attachment_fence(&mut self, fence: AttachmentScopeFence) {
        match self {
            Self::UrlSessionQueue(q) => q.sync_attachment_fence(fence),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => {}
        }
    }

    pub fn cleanup_all_staged_files(&mut self) {
        match self {
            Self::UrlSessionQueue(q) => q.cleanup_all_staged_files(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => {}
        }
    }

    pub fn poll_transport_requests(&mut self) -> IosPollTransportRequestsResponse {
        match self {
            Self::UrlSessionQueue(q) => q.poll_requests(),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => IosPollTransportRequestsResponse {
                ok: true,
                generation: 0,
                session_epoch: 0,
                cancelled_before_generation: 0,
                identity: TransportIdentityEnvelope::new(
                    SessionInstanceId::from_raw(0),
                    TransportInstanceId::from_raw(0),
                    0,
                    String::new(),
                ),
                requests: Vec::new(),
                error: None,
            },
        }
    }

    pub fn submit_transport_response(
        &mut self,
        resp: IosTransportResponse,
    ) -> IosTransportSubmitResult {
        match self {
            Self::UrlSessionQueue(q) => q.submit_response(resp),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => IosTransportSubmitResult {
                ok: false,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: Some(
                    "loopback worker does not accept external transport responses".to_owned(),
                ),
            },
        }
    }

    pub fn submit_sse_chunk(&mut self, sse: IosSseChunk) -> IosTransportSubmitResult {
        match self {
            Self::UrlSessionQueue(q) => q.submit_sse_chunk(sse),
            #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
            Self::LoopbackWorker(_) => IosTransportSubmitResult {
                ok: false,
                ignored_stale: false,
                retry_scheduled: false,
                retry_after_ms: None,
                event_count: 0,
                error: Some("loopback worker does not accept external SSE chunks".to_owned()),
            },
        }
    }
}

// ============================================================================
// Host-only Loopback Worker (strictly gated to non-iOS + allow-loopback-http)
// ============================================================================

#[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
mod loopback_worker {
    use super::*;
    use std::sync::mpsc::{self, Receiver, Sender};
    use std::thread::{self, JoinHandle};

    #[derive(Debug)]
    pub struct IosLoopbackWorker {
        cmd_tx: Sender<IosWorkerCommand>,
        evt_rx: Receiver<IosWorkerEvent>,
        join_handle: Option<JoinHandle<()>>,
    }

    impl IosLoopbackWorker {
        pub fn spawn(base_url: String) -> Self {
            let (cmd_tx, cmd_rx) = mpsc::channel::<IosWorkerCommand>();
            let (evt_tx, evt_rx) = mpsc::channel::<IosWorkerEvent>();
            let join_handle = thread::Builder::new()
                .name("ios-loopback-worker".to_owned())
                .spawn(move || run_loopback_worker(base_url, cmd_rx, evt_tx))
                .ok();
            Self {
                cmd_tx,
                evt_rx,
                join_handle,
            }
        }

        pub fn send(&self, cmd: IosWorkerCommand) -> Result<(), String> {
            self.cmd_tx
                .send(cmd)
                .map_err(|_| "ios loopback worker channel closed".to_owned())
        }

        pub fn drain_events(&self) -> Vec<IosWorkerEvent> {
            let mut events = Vec::new();
            while let Ok(evt) = self.evt_rx.try_recv() {
                events.push(evt);
            }
            events
        }
    }

    impl Drop for IosLoopbackWorker {
        fn drop(&mut self) {
            let _ = self.cmd_tx.send(IosWorkerCommand::Shutdown);
            if let Some(handle) = self.join_handle.take() {
                let _ = handle.join();
            }
        }
    }

    fn run_loopback_worker(
        base_url: String,
        cmd_rx: Receiver<IosWorkerCommand>,
        evt_tx: Sender<IosWorkerEvent>,
    ) {
        use client_transport::{
            ApprovalDecisionRequest, AuthCredentials, AuthSessionDto, ChatSseEvent,
            DurableSseState, LoginRequestDto, MessageDto, MessagePageQuery, ProductClient,
            ProductClientConfig, ProductOrigin, SendMessageRequest, SseDisconnectReason,
            SseReconnectPolicy, TransportError,
        };
        use std::sync::atomic::Ordering;

        fn map_message_dto(dto: MessageDto) -> ChatMessage {
            ChatMessage {
                id: dto.id,
                channel_id: dto.channel_id,
                thread_id: dto.thread_id,
                role: map_message_role(&dto.role),
                content: dto.content,
                created_at: dto.created_at.unwrap_or_default(),
                updated_at: None,
                reply_to_message_id: None,
                run_id: dto.run_id,
                delivery_status: DeliveryStatus::Sent,
                artifact_ids: dto.artifact_ids,
                ui_surface: None,
                pinned: false,
            }
        }

        fn map_sse_event(
            event_id: Option<String>,
            chat_evt: ChatSseEvent,
        ) -> Option<SseIncomingEvent> {
            let now = now_unix_ms();
            let kind = match chat_evt {
                ChatSseEvent::MessageDelta {
                    run_id,
                    task_id,
                    reply_to_message_id,
                    chunk_id,
                    cursor,
                    seq,
                    delta,
                } => SseEventKind::MessageDelta {
                    run_id,
                    task_id,
                    reply_to_message_id,
                    chunk_id: chunk_id.unwrap_or_else(|| format!("chunk-{}", seq.unwrap_or(0))),
                    cursor: cursor.unwrap_or_default(),
                    seq: seq.unwrap_or(0),
                    delta,
                },
                ChatSseEvent::RunState {
                    run_id,
                    task_id,
                    state,
                } => SseEventKind::RunState {
                    run_id,
                    task_id,
                    state,
                },
                ChatSseEvent::MessageFinal { message } => SseEventKind::MessageFinal {
                    message: Box::new(map_message_dto(message)),
                },
                ChatSseEvent::Unknown { event, .. } => {
                    if event.as_deref() == Some("heartbeat") || event.as_deref() == Some("ping") {
                        SseEventKind::Heartbeat
                    } else {
                        return None;
                    }
                }
            };
            Some(SseIncomingEvent {
                event_id,
                received_at_ms: now,
                kind,
            })
        }

        fn emit_auth_session_event(
            evt_tx: &Sender<IosWorkerEvent>,
            session_epoch: u64,
            dto: AuthSessionDto,
        ) {
            if !dto.authenticated {
                let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                    session_epoch,
                    reason: "server_reported_unauthenticated".to_owned(),
                });
                return;
            }
            let auth_mode = match dto.auth_mode.as_deref() {
                Some(m)
                    if m.eq_ignore_ascii_case("session_cookie")
                        || m.eq_ignore_ascii_case("cookie") =>
                {
                    AuthMode::SessionCookie
                }
                _ => AuthMode::BearerToken,
            };
            let account_id = dto
                .user_id
                .clone()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| "verified-user".to_owned());
            let workspace_id = dto
                .workspace_id
                .clone()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| "ws-default".to_owned());
            let capabilities = Capabilities::sanitized_from_server(Capabilities {
                can_send_messages: true,
                can_approve: true,
                ..Capabilities::default()
            });
            let _ = evt_tx.send(IosWorkerEvent::SessionVerified {
                session_epoch,
                auth_mode,
                principal_label: dto.user_id,
                account_id,
                tenant_id: dto.tenant_id,
                workspace_id,
                revocation_epoch: 1,
                capabilities,
                csrf_token: dto.csrf_token,
            });
        }

        let client: Option<Arc<ProductClient>> =
            ProductOrigin::parse_allowing_loopback_http(&base_url)
                .ok()
                .and_then(|origin| {
                    ProductClient::new(ProductClientConfig::new(origin, AuthCredentials::None)).ok()
                })
                .map(Arc::new);

        while let Ok(cmd) = cmd_rx.recv() {
            match cmd {
                IosWorkerCommand::Shutdown => break,
                IosWorkerCommand::LoginWithToken {
                    token,
                    session_epoch,
                } => {
                    let Some(ref prod) = client else {
                        let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch,
                            reason: "transport_client_unavailable".to_owned(),
                        });
                        continue;
                    };
                    let req = LoginRequestDto {
                        token,
                        ttl_seconds: None,
                    };
                    match prod.create_session(&req) {
                        Ok(dto) => emit_auth_session_event(&evt_tx, session_epoch, dto),
                        Err(err) => {
                            let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch,
                                reason: err.to_string(),
                            });
                        }
                    }
                }
                IosWorkerCommand::VerifySession {
                    bearer_token,
                    session_cookie,
                    csrf_token,
                    session_epoch,
                } => {
                    let Some(ref prod) = client else {
                        let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch,
                            reason: "transport_client_unavailable".to_owned(),
                        });
                        continue;
                    };
                    let cred_result =
                        if let Some(cookie) = session_cookie.filter(|s| !s.trim().is_empty()) {
                            AuthCredentials::session_cookie(cookie, csrf_token)
                        } else if let Some(token) = bearer_token.filter(|s| !s.trim().is_empty()) {
                            AuthCredentials::bearer(token)
                        } else {
                            Err(TransportError::Protocol(
                                "missing credentials for server session verification".to_owned(),
                            ))
                        };
                    match cred_result {
                        Ok(creds) => {
                            if let Err(err) = prod.set_credentials(creds) {
                                let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                                    session_epoch,
                                    reason: err.to_string(),
                                });
                                continue;
                            }
                        }
                        Err(err) => {
                            let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch,
                                reason: err.to_string(),
                            });
                            continue;
                        }
                    }
                    match prod.get_auth_session() {
                        Ok(dto) => emit_auth_session_event(&evt_tx, session_epoch, dto),
                        Err(err) => {
                            let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch,
                                reason: err.to_string(),
                            });
                        }
                    }
                }
                IosWorkerCommand::LoadWorkspace { session_epoch } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    match prod.list_spaces() {
                        Ok(space_dtos) => {
                            let mut spaces = Vec::with_capacity(space_dtos.len());
                            let mut channels_by_space = BTreeMap::new();
                            for s in space_dtos {
                                let space_id = s.id.clone();
                                spaces.push(SpaceSummary {
                                    space_id: s.id,
                                    name: s.name,
                                    default_channel_id: s.default_channel_id,
                                    pinned: s.pinned,
                                    archived: s.archived,
                                });
                                if let Ok(ch_dtos) = prod.list_space_channels(&space_id) {
                                    let mapped = ch_dtos
                                        .into_iter()
                                        .map(|c| ChannelSummary {
                                            channel_id: c.id,
                                            space_id: c.space_id,
                                            name: c.name,
                                            topic: if c.description.is_empty() {
                                                None
                                            } else {
                                                Some(c.description)
                                            },
                                            unread_count: 0,
                                            pinned: c.pinned,
                                            archived: c.archived,
                                        })
                                        .collect();
                                    channels_by_space.insert(space_id, mapped);
                                }
                            }
                            let chats = prod
                                .list_chats()
                                .unwrap_or_default()
                                .into_iter()
                                .map(|c| PersonalChatSummary {
                                    chat_id: c.id.clone(),
                                    channel_id: c.default_channel_id.unwrap_or(c.id),
                                    title: c.title,
                                    pinned: c.pinned,
                                    archived: c.archived,
                                    updated_at: c.updated_at.unwrap_or_default(),
                                })
                                .collect();
                            let (activity_items, badge_counts) =
                                match prod.get_activity(Some("all"), Some(100)) {
                                    Ok(act) => (
                                        act.items
                                            .into_iter()
                                            .map(|item| ActivityItem {
                                                id: item.id,
                                                kind: map_activity_kind(&item.kind),
                                                title: item.title,
                                                status: item.status,
                                                created_at: item.created_at.unwrap_or_default(),
                                                task_id: item.task_id,
                                                channel_id: item.channel_id,
                                            })
                                            .collect(),
                                        ActivityBadgeCounts {
                                            pending_approvals: act.badge_counts.pending_approvals
                                                as u32,
                                            running_runs: act.badge_counts.running_runs as u32,
                                            active_watches: act.badge_counts.active_watches as u32,
                                        },
                                    ),
                                    Err(_) => (Vec::new(), ActivityBadgeCounts::default()),
                                };
                            let _ = evt_tx.send(IosWorkerEvent::WorkspaceLoaded {
                                session_epoch,
                                spaces,
                                channels_by_space,
                                chats,
                                activity_items,
                                badge_counts,
                            });
                        }
                        Err(err) => {
                            let _ = evt_tx.send(IosWorkerEvent::TransportError {
                                session_epoch,
                                operation: "load_workspace".to_owned(),
                                message: err.to_string(),
                            });
                        }
                    }
                }
                IosWorkerCommand::LoadSpaceChannels {
                    session_epoch,
                    space_id,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    if let Ok(ch_dtos) = prod.list_space_channels(&space_id) {
                        let channels = ch_dtos
                            .into_iter()
                            .map(|c| ChannelSummary {
                                channel_id: c.id,
                                space_id: c.space_id,
                                name: c.name,
                                topic: if c.description.is_empty() {
                                    None
                                } else {
                                    Some(c.description)
                                },
                                unread_count: 0,
                                pinned: c.pinned,
                                archived: c.archived,
                            })
                            .collect();
                        let _ = evt_tx.send(IosWorkerEvent::SpaceChannelsLoaded {
                            session_epoch,
                            space_id,
                            channels,
                        });
                    }
                }
                IosWorkerCommand::FetchMessages {
                    session_epoch,
                    channel_id,
                    before,
                    after,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    let preserve_older = before.is_some();
                    let query = MessagePageQuery {
                        before,
                        after,
                        limit: Some(50),
                    };
                    if let Ok(page) = prod.list_channel_messages_page(&channel_id, &query) {
                        let items = page.items.into_iter().map(map_message_dto).collect();
                        let page_info = KeysetPageInfo {
                            limit: page.page_info.limit as u32,
                            has_more_before: page.page_info.has_more_older,
                            has_more_after: page.page_info.has_more_newer,
                            oldest_cursor: page.page_info.oldest_cursor,
                            newest_cursor: page.page_info.newest_cursor,
                            next_before_cursor: page.page_info.next_before_cursor,
                            next_after_cursor: page.page_info.next_after_cursor,
                        };
                        let _ = evt_tx.send(IosWorkerEvent::MessagesLoaded {
                            session_epoch,
                            channel_id,
                            items,
                            page_info,
                            preserve_older,
                        });
                    }
                }
                IosWorkerCommand::SendMessage {
                    session_epoch,
                    channel_id,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    let req = SendMessageRequest {
                        content,
                        model,
                        artifact_ids,
                        idempotency_key: Some(idempotency_key),
                        dispatch_task: Some(true),
                        reply_to_message_id: None,
                    };
                    match prod.send_channel_message(&channel_id, &req) {
                        Ok(resp) => {
                            let _ = evt_tx.send(IosWorkerEvent::MessageSent {
                                session_epoch,
                                channel_id,
                                logical_op_id,
                                message: Box::new(map_message_dto(resp.message)),
                            });
                        }
                        Err(err) => {
                            let outcome_unknown =
                                matches!(err, TransportError::OutcomeUnknown { .. });
                            let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                                session_epoch,
                                logical_op_id,
                                reason: err.to_string(),
                                outcome_unknown,
                            });
                        }
                    }
                }
                IosWorkerCommand::CreatePersonalChatAndSendMessage {
                    session_epoch,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                    ..
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    let title: String = {
                        let trimmed = content.trim();
                        if trimmed.is_empty() {
                            "New Chat".to_owned()
                        } else {
                            trimmed.chars().take(48).collect()
                        }
                    };
                    let create_req = client_transport::CreatePersonalChatRequest {
                        title,
                        icon: None,
                        accent: None,
                        description: None,
                    };
                    match prod.create_chat(&create_req) {
                        Ok(chat_dto) => {
                            let real_channel_id = chat_dto
                                .default_channel_id
                                .clone()
                                .unwrap_or_else(|| chat_dto.id.clone());
                            let _ = evt_tx.send(IosWorkerEvent::PersonalChatCreated {
                                session_epoch,
                                chat: PersonalChatSummary {
                                    chat_id: chat_dto.id,
                                    channel_id: real_channel_id.clone(),
                                    title: chat_dto.title,
                                    pinned: chat_dto.pinned,
                                    archived: chat_dto.archived,
                                    updated_at: chat_dto.updated_at.unwrap_or_default(),
                                },
                            });
                            let req = SendMessageRequest {
                                content,
                                model,
                                artifact_ids,
                                idempotency_key: Some(idempotency_key),
                                dispatch_task: Some(true),
                                reply_to_message_id: None,
                            };
                            match prod.send_channel_message(&real_channel_id, &req) {
                                Ok(resp) => {
                                    let _ = evt_tx.send(IosWorkerEvent::MessageSent {
                                        session_epoch,
                                        channel_id: real_channel_id,
                                        logical_op_id,
                                        message: Box::new(map_message_dto(resp.message)),
                                    });
                                }
                                Err(err) => {
                                    let outcome_unknown =
                                        matches!(err, TransportError::OutcomeUnknown { .. });
                                    let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                                        session_epoch,
                                        logical_op_id,
                                        reason: err.to_string(),
                                        outcome_unknown,
                                    });
                                }
                            }
                        }
                        Err(err) => {
                            let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                                session_epoch,
                                logical_op_id,
                                reason: err.to_string(),
                                outcome_unknown: false,
                            });
                        }
                    }
                }
                IosWorkerCommand::UploadAttachment {
                    session_epoch,
                    local_id,
                    ..
                }
                | IosWorkerCommand::StartChunkedAttachmentUpload {
                    session_epoch,
                    local_id,
                    ..
                } => {
                    let _ = evt_tx.send(IosWorkerEvent::AttachmentUploadFailed {
                        session_epoch,
                        local_id,
                        reason: "use URLSession transport queue for attachment uploads".to_owned(),
                        operation_snapshot: None,
                    });
                }
                IosWorkerCommand::CancelAttachmentUpload { .. } => {}
                IosWorkerCommand::CancelTask {
                    session_epoch,
                    task_id,
                    ..
                }
                | IosWorkerCommand::ReconcileTaskStatus {
                    session_epoch,
                    task_id,
                } => {
                    let _ = evt_tx.send(IosWorkerEvent::TaskControlOutcomeUnknown {
                        session_epoch,
                        task_id,
                        reason: "use URLSession transport queue for task control".to_owned(),
                    });
                }
                IosWorkerCommand::ParityHttpRequest {
                    session_epoch,
                    request,
                } => {
                    let _ = evt_tx.send(IosWorkerEvent::ParityHttpResponse {
                        session_epoch,
                        identity: request.identity,
                        request_kind: request.request_kind,
                        status: 0,
                        body: "use URLSession transport queue for parity requests".to_owned(),
                    });
                }
                IosWorkerCommand::RollbackStudioToLkg { session_epoch, .. } => {
                    let _ = evt_tx.send(IosWorkerEvent::TransportError {
                        session_epoch,
                        operation: "rollback_studio_to_lkg".to_owned(),
                        message: "use URLSession transport queue for studio rollback".to_owned(),
                    });
                }
                IosWorkerCommand::DownloadArtifact {
                    session_epoch,
                    artifact_id,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    if let Ok(dl) = prod.download_artifact(&artifact_id) {
                        let _ = evt_tx.send(IosWorkerEvent::ArtifactDownloaded {
                            session_epoch,
                            artifact_id,
                            mime_type: dl
                                .content_type
                                .unwrap_or_else(|| "application/octet-stream".to_owned()),
                            bytes: dl.bytes,
                        });
                    }
                }
                IosWorkerCommand::SubmitApprovalDecision {
                    session_epoch,
                    approval_id,
                    decision,
                    request_sha256,
                    record_version,
                    goal_revision,
                    idempotency_key,
                    logical_op_id,
                    now_ms,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    let req = ApprovalDecisionRequest {
                        schema_version: "1".to_owned(),
                        decision: decision.clone(),
                        request_sha256,
                        record_version: record_version as i64,
                        goal_revision: goal_revision as i64,
                        idempotency_key,
                        reason: None,
                    };
                    let result = match prod.submit_approval_decision(&approval_id, &req) {
                        Ok(resp) => {
                            let st = resp.status.to_ascii_lowercase();
                            if st.contains("approv") || decision.eq_ignore_ascii_case("approve") {
                                ApprovalSettleResult::ConfirmedApproved
                            } else if st.contains("expir") {
                                ApprovalSettleResult::Expired
                            } else {
                                ApprovalSettleResult::ConfirmedRejected
                            }
                        }
                        Err(TransportError::OutcomeUnknown { message, .. }) => {
                            ApprovalSettleResult::TransportUnknown { reason: message }
                        }
                        Err(err) => ApprovalSettleResult::TransportUnknown {
                            reason: err.to_string(),
                        },
                    };
                    let _ = evt_tx.send(IosWorkerEvent::ApprovalSettled {
                        session_epoch,
                        approval_id,
                        logical_op_id,
                        result,
                        now_ms,
                    });
                }
                IosWorkerCommand::ConnectSse {
                    session_epoch,
                    channel_id,
                    last_event_id,
                    revocation_epoch,
                    cancel_flag,
                } => {
                    let Some(ref prod) = client else {
                        continue;
                    };
                    let prod_clone = Arc::clone(prod);
                    let tx_clone = evt_tx.clone();
                    let _ = thread::Builder::new()
                        .name("ios-loopback-sse-reader".to_owned())
                        .spawn(move || {
                            if cancel_flag.load(Ordering::SeqCst) {
                                return;
                            }
                            let mut sse_state = DurableSseState::new(
                                revocation_epoch,
                                SseReconnectPolicy::default(),
                            );
                            if let Some(id) = last_event_id {
                                sse_state = sse_state.with_cursor(id);
                            }
                            match prod_clone.open_channel_sse(&channel_id, None, None, sse_state) {
                                Ok(mut stream) => {
                                    let _ = tx_clone.send(IosWorkerEvent::SseConnected {
                                        session_epoch,
                                        channel_id,
                                    });
                                    loop {
                                        if cancel_flag.load(Ordering::SeqCst) {
                                            stream.cancel();
                                            let _ =
                                                tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                    session_epoch,
                                                    reason: "cancelled".to_owned(),
                                                });
                                            break;
                                        }
                                        match stream.next_frame() {
                                            Ok(Some(frame)) => {
                                                if let Ok(chat_evt) =
                                                    ChatSseEvent::from_frame(&frame)
                                                    && let Some(incoming) =
                                                        map_sse_event(frame.id, chat_evt)
                                                {
                                                    let _ =
                                                        tx_clone.send(IosWorkerEvent::SseEvent {
                                                            session_epoch,
                                                            event: incoming,
                                                        });
                                                }
                                            }
                                            Ok(None) => {
                                                let _ = tx_clone.send(
                                                    IosWorkerEvent::SseDisconnected {
                                                        session_epoch,
                                                        reason: "end_of_stream".to_owned(),
                                                    },
                                                );
                                                break;
                                            }
                                            Err(SseDisconnectReason::CursorExpired410) => {
                                                let _ =
                                                    tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                                        session_epoch,
                                                        status_code: 410,
                                                    });
                                                let _ = tx_clone.send(
                                                    IosWorkerEvent::SseDisconnected {
                                                        session_epoch,
                                                        reason: "cursor_expired_410".to_owned(),
                                                    },
                                                );
                                                break;
                                            }
                                            Err(SseDisconnectReason::Unauthorized) => {
                                                let _ =
                                                    tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                                        session_epoch,
                                                        status_code: 401,
                                                    });
                                                let _ = tx_clone.send(
                                                    IosWorkerEvent::SseDisconnected {
                                                        session_epoch,
                                                        reason: "unauthorized".to_owned(),
                                                    },
                                                );
                                                break;
                                            }
                                            Err(other) => {
                                                let _ = tx_clone.send(
                                                    IosWorkerEvent::SseDisconnected {
                                                        session_epoch,
                                                        reason: format!("{other:?}"),
                                                    },
                                                );
                                                break;
                                            }
                                        }
                                    }
                                }
                                Err(TransportError::HttpStatus { status, .. }) => {
                                    let _ = tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                        session_epoch,
                                        status_code: status,
                                    });
                                    let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                        session_epoch,
                                        reason: format!("http_status_{status}"),
                                    });
                                }
                                Err(err) => {
                                    let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                        session_epoch,
                                        reason: err.to_string(),
                                    });
                                }
                            }
                        });
                }
                IosWorkerCommand::Logout { session_epoch } => {
                    if let Some(ref prod) = client {
                        let _ = prod.logout();
                    }
                    let _ = evt_tx.send(IosWorkerEvent::LoggedOut { session_epoch });
                }
            }
        }
    }
}
