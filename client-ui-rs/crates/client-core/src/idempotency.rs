use client_ui_model::sha256::sha256_hex;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

/// Logical mutation category tracked by [`IdempotencyTracker`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationKind {
    SendMessage,
    ApprovalDecision,
    TaskControl,
    UploadInit,
    StudioLifecycle,
    TaskCreate,
    SkillLifecycle,
    McpLifecycle,
    DeviceControl,
    MemoryControl,
    CampaignControl,
    NotificationControl,
    EventControl,
    ArtifactControl,
    ConnectorControl,
    IntelligenceControl,
    DevelopmentControl,
    BrowserTakeover,
    MultimodalControl,
    CustomizationV2Capability,
    Custom(String),
}

/// Policy governing how an operation in [`OperationOutcome::UnknownNeedsReconciliation`]
/// may be recovered.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UnknownRecoveryPolicy {
    /// Operation supports either read-only server reconciliation or explicit
    /// controlled replay using the exact same `idempotency_key`.
    ReconcileOrSameKeyReplay,
    /// Operation must ONLY be resolved via read-only server reconciliation;
    /// automatic or explicit same-key replay is forbidden while outcome is unknown.
    ReconcileReadOnlyOnly,
}

impl OperationKind {
    #[must_use]
    pub fn tag(&self) -> &str {
        match self {
            Self::SendMessage => "msg",
            Self::ApprovalDecision => "apr",
            Self::TaskControl => "tsk",
            Self::UploadInit => "upl",
            Self::StudioLifecycle => "stu",
            Self::TaskCreate => "tcr",
            Self::SkillLifecycle => "skl",
            Self::McpLifecycle => "mcp",
            Self::DeviceControl => "dev",
            Self::MemoryControl => "mem",
            Self::CampaignControl => "cmp",
            Self::NotificationControl => "ntf",
            Self::EventControl => "evt",
            Self::ArtifactControl => "art",
            Self::ConnectorControl => "con",
            Self::IntelligenceControl => "int",
            Self::DevelopmentControl => "dvl",
            Self::BrowserTakeover => "brw",
            Self::MultimodalControl => "mml",
            Self::CustomizationV2Capability => "v2c",
            Self::Custom(s) => s.as_str(),
        }
    }

    #[must_use]
    pub const fn unknown_recovery_policy(&self) -> UnknownRecoveryPolicy {
        match self {
            Self::SendMessage | Self::UploadInit | Self::TaskCreate => {
                UnknownRecoveryPolicy::ReconcileOrSameKeyReplay
            }
            Self::ApprovalDecision
            | Self::TaskControl
            | Self::StudioLifecycle
            | Self::SkillLifecycle
            | Self::McpLifecycle
            | Self::DeviceControl
            | Self::MemoryControl
            | Self::CampaignControl
            | Self::NotificationControl
            | Self::EventControl
            | Self::ArtifactControl
            | Self::ConnectorControl
            | Self::IntelligenceControl
            | Self::DevelopmentControl
            | Self::BrowserTakeover
            | Self::MultimodalControl
            | Self::CustomizationV2Capability
            | Self::Custom(_) => UnknownRecoveryPolicy::ReconcileReadOnlyOnly,
        }
    }

    #[must_use]
    const fn is_chat(&self) -> bool {
        matches!(self, Self::SendMessage)
    }
}

/// Multi-tenant session isolation scope bound to every logical operation.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionScopeKey {
    pub tenant_id: String,
    pub account_id: String,
    pub workspace_id: String,
    pub session_epoch: u64,
    pub revocation_epoch: u64,
}

impl SessionScopeKey {
    /// Creates a backward-compatible scope populated only with `session_epoch`.
    #[must_use]
    pub fn legacy_epoch(session_epoch: u64) -> Self {
        Self {
            tenant_id: String::new(),
            account_id: String::new(),
            workspace_id: String::new(),
            session_epoch,
            revocation_epoch: 0,
        }
    }

    /// Deterministic SHA-256 hex fingerprint over all scope fields (length-prefixed
    /// to prevent delimiter-boundary collisions).
    #[must_use]
    pub fn fingerprint(&self) -> String {
        let material = format!(
            "scope-v1:{}:{}:{}:{}:{}:{}:{}:{}",
            self.tenant_id.len(),
            self.tenant_id,
            self.account_id.len(),
            self.account_id,
            self.workspace_id.len(),
            self.workspace_id,
            self.session_epoch,
            self.revocation_epoch,
        );
        sha256_hex(material.as_bytes())
    }
}

/// Execution state of an idempotent logical operation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationOutcome {
    Pending,
    Succeeded {
        receipt_ref: Option<String>,
    },
    FailedDefinitive {
        http_status: Option<u16>,
        error_code: Option<String>,
        reason: String,
    },
    FailedRetryable {
        http_status: Option<u16>,
        reason: String,
    },
    /// Outcome is unknown (e.g. network drop / timeout after dispatch).
    /// Blind re-execution is blocked until server reconciliation completes.
    UnknownNeedsReconciliation {
        reason: String,
        dispatched_at_ms: u64,
    },
    Cancelled {
        reason: String,
    },
    /// Server returned a 2xx (or possible-commit) status but response decoding or
    /// protocol validation failed; blind retry is strictly locked until read-only
    /// server reconciliation confirms whether the mutation committed.
    ProtocolErrorAfterPossibleCommit {
        http_status: u16,
        reason: String,
    },
}

impl OperationOutcome {
    /// Convenience constructor for `Succeeded` without a receipt reference.
    #[must_use]
    pub const fn succeeded() -> Self {
        Self::Succeeded { receipt_ref: None }
    }

    /// Returns `true` when the operation outcome is still unresolved and must NEVER
    /// be evicted by TTL or bounded-retention sweeps.
    #[must_use]
    pub const fn is_unresolved(&self) -> bool {
        matches!(
            self,
            Self::Pending
                | Self::UnknownNeedsReconciliation { .. }
                | Self::ProtocolErrorAfterPossibleCommit { .. }
        )
    }

    #[must_use]
    const fn state_name(&self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Succeeded { .. } => "succeeded",
            Self::FailedDefinitive { .. } => "failed_definitive",
            Self::FailedRetryable { .. } => "failed_retryable",
            Self::UnknownNeedsReconciliation { .. } => "unknown_needs_reconciliation",
            Self::Cancelled { .. } => "cancelled",
            Self::ProtocolErrorAfterPossibleCommit { .. } => "protocol_error_after_possible_commit",
        }
    }
}

/// Authoritative server reconciliation outcome supplied to [`IdempotencyTracker::reconcile_outcome`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReconciliationResult {
    ConfirmedSucceeded {
        receipt_ref: Option<String>,
    },
    ConfirmedNotApplied {
        reason: String,
    },
    ConfirmedFailedDefinitive {
        http_status: Option<u16>,
        error_code: Option<String>,
        reason: String,
    },
    ConfirmedCancelled {
        reason: String,
    },
    StillUnknown {
        reason: String,
    },
}

/// Expected approval decision intent captured at dispatch time so server reconciliation
/// strictly verifies decision, actor, payload digest, and record version before marking
/// an approval operation as our own success.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalDecisionExpectation {
    pub approval_id: String,
    pub requested_decision: String,
    #[serde(default)]
    pub expected_record_version: u64,
    #[serde(default)]
    pub request_sha256: String,
    #[serde(default)]
    pub actor_user_id: String,
}

/// Expected Customization V2 capability intent captured at dispatch time so server
/// reconciliation strictly verifies extension, capability, operation, payload/artifact
/// digests, release digest, and revocation epoch before settling an unresolved operation.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct V2CapabilityExpectation {
    pub extension_id: String,
    pub capability_id: String,
    #[serde(default)]
    pub operation_id: String,
    #[serde(default)]
    pub payload_sha256: String,
    #[serde(default)]
    pub artifact_sha256: String,
    #[serde(default)]
    pub release_sha256: String,
    #[serde(default)]
    pub revocation_epoch: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TrackedOperation {
    pub logical_op_id: String,
    pub kind: OperationKind,
    pub idempotency_key: String,
    pub payload_sha256: String,
    pub scope_fingerprint: String,
    pub outcome: OperationOutcome,
    pub created_at_ms: u64,
    pub updated_at_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_expectation: Option<ApprovalDecisionExpectation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v2_capability_expectation: Option<V2CapabilityExpectation>,
}

/// Secret-free snapshot of an unresolved operation for safe reload reconciliation.
///
/// Contains only cryptographic hashes, scope fingerprints, and state metadata—never
/// raw request payloads, auth tokens, or credentials.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UnresolvedOperationSnapshot {
    pub logical_op_id: String,
    pub kind: OperationKind,
    pub idempotency_key: String,
    pub payload_sha256: String,
    pub scope_fingerprint: String,
    pub outcome: OperationOutcome,
    pub created_at_ms: u64,
    pub updated_at_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_expectation: Option<ApprovalDecisionExpectation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v2_capability_expectation: Option<V2CapabilityExpectation>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IdempotencyError {
    AlreadyInFlight {
        logical_op_id: String,
        idempotency_key: String,
    },
    AlreadySucceeded {
        logical_op_id: String,
    },
    FailedDefinitive {
        logical_op_id: String,
        reason: String,
    },
    LockedUnknown {
        logical_op_id: String,
        idempotency_key: String,
    },
    ProtocolErrorLocked {
        logical_op_id: String,
        idempotency_key: String,
        http_status: u16,
    },
    Cancelled {
        logical_op_id: String,
        reason: String,
    },
    PayloadMismatch {
        logical_op_id: String,
    },
    ScopeMismatch {
        logical_op_id: String,
    },
    InvalidTransition {
        logical_op_id: String,
        from: String,
        to: String,
    },
    StorageFault {
        reason: String,
    },
    UnresolvedCapacityExceeded {
        count: usize,
        limit: usize,
    },
    NotFound(String),
}

impl fmt::Display for IdempotencyError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::AlreadyInFlight {
                logical_op_id,
                idempotency_key,
            } => write!(
                f,
                "operation '{logical_op_id}' (key '{idempotency_key}') is already in flight"
            ),
            Self::AlreadySucceeded { logical_op_id } => {
                write!(f, "operation '{logical_op_id}' already succeeded")
            }
            Self::FailedDefinitive {
                logical_op_id,
                reason,
            } => write!(
                f,
                "operation '{logical_op_id}' failed definitively and cannot be retried: {reason}"
            ),
            Self::LockedUnknown {
                logical_op_id,
                idempotency_key,
            } => write!(
                f,
                "operation '{logical_op_id}' (key '{idempotency_key}') is in UNKNOWN state; reconciliation required before retry"
            ),
            Self::ProtocolErrorLocked {
                logical_op_id,
                idempotency_key,
                http_status,
            } => write!(
                f,
                "operation '{logical_op_id}' (key '{idempotency_key}') hit protocol error after HTTP {http_status}; read-only reconciliation required"
            ),
            Self::Cancelled {
                logical_op_id,
                reason,
            } => write!(
                f,
                "operation '{logical_op_id}' was cancelled and cannot be retried: {reason}"
            ),
            Self::PayloadMismatch { logical_op_id } => write!(
                f,
                "operation '{logical_op_id}' payload hash does not match previously registered payload"
            ),
            Self::ScopeMismatch { logical_op_id } => write!(
                f,
                "operation '{logical_op_id}' session scope does not match previously registered scope"
            ),
            Self::InvalidTransition {
                logical_op_id,
                from,
                to,
            } => write!(
                f,
                "invalid state transition for operation '{logical_op_id}': {from} -> {to}"
            ),
            Self::StorageFault { reason } => write!(
                f,
                "idempotency storage fault (fail-closed, mutations blocked): {reason}"
            ),
            Self::UnresolvedCapacityExceeded { count, limit } => write!(
                f,
                "unresolved operation capacity reached ({count}/{limit}); reconcile existing operations before starting new mutations"
            ),
            Self::NotFound(id) => write!(f, "operation '{id}' not found"),
        }
    }
}

impl std::error::Error for IdempotencyError {}

/// Maximum total number of settled operations retained in memory.
pub const MAX_SETTLED_ENTRIES: usize = 2_048;
/// Reserved settled capacity for `SendMessage` (30-day chat idempotency keys) so
/// non-chat floods cannot evict chat keys.
pub const MAX_SETTLED_CHAT_ENTRIES: usize = 1_024;
/// Reserved settled capacity for all non-chat operations.
pub const MAX_SETTLED_NON_CHAT_ENTRIES: usize = 1_024;
/// Maximum number of generation counters retained in `completed_gen`.
pub const MAX_COMPLETED_GEN_ENTRIES: usize = 512;
/// Maximum number of unresolved operations permitted before fail-closed blocking of new mutations.
/// Unresolved operations are NEVER evicted; reaching this cap blocks new mutations until reconciled.
pub const MAX_UNRESOLVED_OPERATIONS: usize = 256;

/// Retention window (1 hour) for terminal failed / cancelled / retryable settled records.
pub const TERMINAL_FAILED_RETENTION_MS: u64 = 3_600_000;
/// Default retention window (24 hours) for `Succeeded` non-chat idempotency records.
pub const DEFAULT_SUCCEEDED_RETENTION_MS: u64 = 86_400_000;
/// Backend `ui_spaces_routes.py` retains `ui_channel_message` idempotency keys for 30 days.
pub const CHAT_MESSAGE_SUCCEEDED_RETENTION_MS: u64 = 2_592_000_000;

/// Minimum interval between opportunistic TTL sweeps (5 minutes) to avoid per-op scans.
const TTL_SWEEP_INTERVAL_MS: u64 = 5 * 60 * 1000;

#[derive(Debug, Clone, PartialEq, Eq)]
struct GenerationEntry {
    generation: u64,
    last_used_ms: u64,
    seq: u64,
}

/// Issues and retains a deterministic `idempotency_key` per logical operation, enforces
/// strict fail-closed transitions across all 7 outcomes, isolates chat vs. non-chat
/// settled retention within strict memory bounds, and NEVER evicts unresolved operations.
#[derive(Debug, Clone, Default)]
pub struct IdempotencyTracker {
    operations: BTreeMap<String, TrackedOperation>,
    /// FIFO/LRU index for settled `SendMessage` operations: `(updated_at_ms, seq, logical_op_id)`.
    settled_chat_index: BTreeSet<(u64, u64, String)>,
    /// FIFO/LRU index for settled non-chat operations: `(updated_at_ms, seq, logical_op_id)`.
    settled_non_chat_index: BTreeSet<(u64, u64, String)>,
    /// Reverse lookup `logical_op_id -> (updated_at_ms, seq, is_chat)` for O(log N) index updates.
    settled_index_keys: BTreeMap<String, (u64, u64, bool)>,
    /// Bounded generation allocator per base logical ID.
    completed_gen: BTreeMap<String, GenerationEntry>,
    /// FIFO/LRU index for `completed_gen`: `(last_used_ms, seq, base_id)`.
    completed_gen_lru: BTreeSet<(u64, u64, String)>,
    /// Per-scope monotonic generation floor raised whenever a non-expired `completed_gen`
    /// entry is evicted due to capacity bounds, guaranteeing ZERO rollback or key reuse.
    generation_floor: u64,
    generation_floor_updated_at_ms: u64,
    seq_counter: u64,
    last_ttl_sweep_ms: u64,
    /// Fail-closed storage fault reason (corrupt JSON or storage read/write error).
    /// When `Some`, all new mutations are blocked until explicitly cleared on logout/401 or recovery.
    storage_fault: Option<String>,
}

impl IdempotencyTracker {
    fn next_seq(&mut self) -> u64 {
        self.seq_counter = self.seq_counter.saturating_add(1);
        self.seq_counter
    }

    fn derive_idempotency_key(
        kind: &OperationKind,
        scope_fingerprint: &str,
        logical_op_id: &str,
        payload_sha256: &str,
    ) -> String {
        let key_material = format!(
            "v2:{}:{}:{}:{}:{}",
            kind.tag(),
            scope_fingerprint,
            logical_op_id.len(),
            logical_op_id,
            payload_sha256,
        );
        let key_hash = sha256_hex(key_material.as_bytes());
        format!("idem-{}-{}", kind.tag(), &key_hash[..32])
    }

    fn remove_from_settled_index(&mut self, logical_op_id: &str) {
        if let Some((ts, seq, is_chat)) = self.settled_index_keys.remove(logical_op_id) {
            let key = (ts, seq, logical_op_id.to_owned());
            if is_chat {
                self.settled_chat_index.remove(&key);
            } else {
                self.settled_non_chat_index.remove(&key);
            }
        }
    }

    fn record_settled(&mut self, logical_op_id: &str, updated_at_ms: u64, is_chat: bool) {
        self.remove_from_settled_index(logical_op_id);
        let seq = self.next_seq();
        let key = (updated_at_ms, seq, logical_op_id.to_owned());
        if is_chat {
            self.settled_chat_index.insert(key);
        } else {
            self.settled_non_chat_index.insert(key);
        }
        self.settled_index_keys
            .insert(logical_op_id.to_owned(), (updated_at_ms, seq, is_chat));
        self.enforce_settled_bounds();
    }

    fn enforce_settled_bounds(&mut self) {
        while self.settled_chat_index.len() > MAX_SETTLED_CHAT_ENTRIES {
            let Some((_, _, evicted_id)) = self.settled_chat_index.pop_first() else {
                break;
            };
            self.settled_index_keys.remove(&evicted_id);
            self.operations.remove(&evicted_id);
        }

        while self.settled_non_chat_index.len() > MAX_SETTLED_NON_CHAT_ENTRIES {
            let Some((_, _, evicted_id)) = self.settled_non_chat_index.pop_first() else {
                break;
            };
            self.settled_index_keys.remove(&evicted_id);
            self.operations.remove(&evicted_id);
        }

        // Defense-in-depth cap against MAX_SETTLED_ENTRIES if partition constants ever diverge.
        while self.settled_index_keys.len() > MAX_SETTLED_ENTRIES {
            let evicted = self
                .settled_non_chat_index
                .pop_first()
                .or_else(|| self.settled_chat_index.pop_first());
            let Some((_, _, evicted_id)) = evicted else {
                break;
            };
            self.settled_index_keys.remove(&evicted_id);
            self.operations.remove(&evicted_id);
        }
    }

    fn has_unresolved_op_for_base(&self, base_id: &str) -> bool {
        if let Some(op) = self.operations.get(base_id)
            && op.outcome.is_unresolved()
        {
            return true;
        }
        let prefix = format!("{base_id}:");
        for (op_id, op) in self.operations.range(prefix.clone()..) {
            if !op_id.starts_with(&prefix) {
                break;
            }
            if op.outcome.is_unresolved() {
                return true;
            }
        }
        false
    }

    /// Registers a new logical operation bound to an explicit [`SessionScopeKey`], or
    /// reuses the exact same `idempotency_key` if the prior attempt ended in `FailedRetryable`.
    ///
    /// Fails closed on scope mismatch, payload/kind mismatch, in-flight double-click,
    /// already-succeeded, definitive failure, cancellation, unknown outcome, or protocol
    /// error after possible commit.
    pub fn begin_scoped(
        &mut self,
        logical_op_id: &str,
        kind: OperationKind,
        payload_bytes: &[u8],
        scope: &SessionScopeKey,
        now_ms: u64,
    ) -> Result<String, IdempotencyError> {
        if let Some(ref reason) = self.storage_fault {
            return Err(IdempotencyError::StorageFault {
                reason: reason.clone(),
            });
        }
        let payload_sha256 = sha256_hex(payload_bytes);
        let scope_fingerprint = scope.fingerprint();

        if let Some(existing) = self.operations.get(logical_op_id) {
            if existing.scope_fingerprint != scope_fingerprint {
                return Err(IdempotencyError::ScopeMismatch {
                    logical_op_id: logical_op_id.to_owned(),
                });
            }
            if existing.kind != kind || existing.payload_sha256 != payload_sha256 {
                return Err(IdempotencyError::PayloadMismatch {
                    logical_op_id: logical_op_id.to_owned(),
                });
            }
            match &existing.outcome {
                OperationOutcome::Pending => {
                    return Err(IdempotencyError::AlreadyInFlight {
                        logical_op_id: logical_op_id.to_owned(),
                        idempotency_key: existing.idempotency_key.clone(),
                    });
                }
                OperationOutcome::Succeeded { .. } => {
                    return Err(IdempotencyError::AlreadySucceeded {
                        logical_op_id: logical_op_id.to_owned(),
                    });
                }
                OperationOutcome::FailedDefinitive { reason, .. } => {
                    return Err(IdempotencyError::FailedDefinitive {
                        logical_op_id: logical_op_id.to_owned(),
                        reason: reason.clone(),
                    });
                }
                OperationOutcome::UnknownNeedsReconciliation { .. } => {
                    return Err(IdempotencyError::LockedUnknown {
                        logical_op_id: logical_op_id.to_owned(),
                        idempotency_key: existing.idempotency_key.clone(),
                    });
                }
                OperationOutcome::ProtocolErrorAfterPossibleCommit { http_status, .. } => {
                    return Err(IdempotencyError::ProtocolErrorLocked {
                        logical_op_id: logical_op_id.to_owned(),
                        idempotency_key: existing.idempotency_key.clone(),
                        http_status: *http_status,
                    });
                }
                OperationOutcome::Cancelled { reason } => {
                    return Err(IdempotencyError::Cancelled {
                        logical_op_id: logical_op_id.to_owned(),
                        reason: reason.clone(),
                    });
                }
                OperationOutcome::FailedRetryable { .. } => {
                    let key = existing.idempotency_key.clone();
                    self.remove_from_settled_index(logical_op_id);
                    if let Some(op) = self.operations.get_mut(logical_op_id) {
                        op.outcome = OperationOutcome::Pending;
                        op.updated_at_ms = now_ms;
                    }
                    return Ok(key);
                }
            }
        }

        let current_unresolved = self.unresolved_count();
        if current_unresolved >= MAX_UNRESOLVED_OPERATIONS {
            return Err(IdempotencyError::UnresolvedCapacityExceeded {
                count: current_unresolved,
                limit: MAX_UNRESOLVED_OPERATIONS,
            });
        }

        let idempotency_key =
            Self::derive_idempotency_key(&kind, &scope_fingerprint, logical_op_id, &payload_sha256);

        let op = TrackedOperation {
            logical_op_id: logical_op_id.to_owned(),
            kind,
            idempotency_key: idempotency_key.clone(),
            payload_sha256,
            scope_fingerprint,
            outcome: OperationOutcome::Pending,
            created_at_ms: now_ms,
            updated_at_ms: now_ms,
            approval_expectation: None,
            v2_capability_expectation: None,
        };
        self.operations.insert(logical_op_id.to_owned(), op);
        self.maybe_sweep_expired_settled(now_ms);
        Ok(idempotency_key)
    }

    /// Backward-compatible wrapper around [`Self::begin_scoped`] using `session_epoch` only.
    pub fn begin_or_reuse(
        &mut self,
        logical_op_id: &str,
        kind: OperationKind,
        payload_bytes: &[u8],
        session_epoch: u64,
        now_ms: u64,
    ) -> Result<String, IdempotencyError> {
        let scope = SessionScopeKey::legacy_epoch(session_epoch);
        match self.begin_scoped(logical_op_id, kind, payload_bytes, &scope, now_ms) {
            Err(IdempotencyError::AlreadyInFlight {
                idempotency_key, ..
            }) => Ok(idempotency_key),
            other => other,
        }
    }

    /// Explicitly replays an operation using its exact existing `idempotency_key` when
    /// permitted by [`OperationKind::unknown_recovery_policy`].
    ///
    /// - For `UnknownNeedsReconciliation`: permitted ONLY when
    ///   `kind.unknown_recovery_policy() == UnknownRecoveryPolicy::ReconcileOrSameKeyReplay`;
    ///   otherwise fails closed with [`IdempotencyError::LockedUnknown`].
    /// - For `ProtocolErrorAfterPossibleCommit`: ALWAYS fails closed with
    ///   [`IdempotencyError::ProtocolErrorLocked`] (read-only reconciliation required).
    /// - For `FailedRetryable`: transitions back to `Pending` and returns the same key.
    pub fn begin_idempotent_replay(
        &mut self,
        logical_op_id: &str,
        kind: OperationKind,
        payload_bytes: &[u8],
        scope: &SessionScopeKey,
        now_ms: u64,
    ) -> Result<String, IdempotencyError> {
        let payload_sha256 = sha256_hex(payload_bytes);
        let scope_fingerprint = scope.fingerprint();

        let existing = self
            .operations
            .get(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;

        if existing.scope_fingerprint != scope_fingerprint {
            return Err(IdempotencyError::ScopeMismatch {
                logical_op_id: logical_op_id.to_owned(),
            });
        }
        if existing.kind != kind || existing.payload_sha256 != payload_sha256 {
            return Err(IdempotencyError::PayloadMismatch {
                logical_op_id: logical_op_id.to_owned(),
            });
        }

        match &existing.outcome {
            OperationOutcome::UnknownNeedsReconciliation { .. } => {
                if existing.kind.unknown_recovery_policy()
                    != UnknownRecoveryPolicy::ReconcileOrSameKeyReplay
                {
                    return Err(IdempotencyError::LockedUnknown {
                        logical_op_id: logical_op_id.to_owned(),
                        idempotency_key: existing.idempotency_key.clone(),
                    });
                }
                let key = existing.idempotency_key.clone();
                if let Some(op) = self.operations.get_mut(logical_op_id) {
                    op.outcome = OperationOutcome::Pending;
                    op.updated_at_ms = now_ms;
                }
                Ok(key)
            }
            OperationOutcome::FailedRetryable { .. } => {
                let key = existing.idempotency_key.clone();
                self.remove_from_settled_index(logical_op_id);
                if let Some(op) = self.operations.get_mut(logical_op_id) {
                    op.outcome = OperationOutcome::Pending;
                    op.updated_at_ms = now_ms;
                }
                Ok(key)
            }
            OperationOutcome::ProtocolErrorAfterPossibleCommit { http_status, .. } => {
                Err(IdempotencyError::ProtocolErrorLocked {
                    logical_op_id: logical_op_id.to_owned(),
                    idempotency_key: existing.idempotency_key.clone(),
                    http_status: *http_status,
                })
            }
            OperationOutcome::Pending => Err(IdempotencyError::AlreadyInFlight {
                logical_op_id: logical_op_id.to_owned(),
                idempotency_key: existing.idempotency_key.clone(),
            }),
            OperationOutcome::Succeeded { .. } => Err(IdempotencyError::AlreadySucceeded {
                logical_op_id: logical_op_id.to_owned(),
            }),
            OperationOutcome::FailedDefinitive { reason, .. } => {
                Err(IdempotencyError::FailedDefinitive {
                    logical_op_id: logical_op_id.to_owned(),
                    reason: reason.clone(),
                })
            }
            OperationOutcome::Cancelled { reason } => Err(IdempotencyError::Cancelled {
                logical_op_id: logical_op_id.to_owned(),
                reason: reason.clone(),
            }),
        }
    }

    /// Marks an in-flight operation as `Succeeded` without a receipt reference.
    pub fn mark_succeeded(
        &mut self,
        logical_op_id: &str,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        self.mark_succeeded_with_receipt(logical_op_id, None, now_ms)
    }

    /// Marks an in-flight operation as `Succeeded` with an optional server receipt reference.
    pub fn mark_succeeded_with_receipt(
        &mut self,
        logical_op_id: &str,
        receipt_ref: Option<String>,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let is_chat = {
            let op = self
                .operations
                .get_mut(logical_op_id)
                .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
            if !matches!(op.outcome, OperationOutcome::Pending) {
                return Err(IdempotencyError::InvalidTransition {
                    logical_op_id: logical_op_id.to_owned(),
                    from: op.outcome.state_name().to_owned(),
                    to: "succeeded".to_owned(),
                });
            }
            op.outcome = OperationOutcome::Succeeded { receipt_ref };
            op.updated_at_ms = now_ms;
            op.kind.is_chat()
        };
        self.record_settled(logical_op_id, now_ms, is_chat);
        self.maybe_sweep_expired_settled(now_ms);
        Ok(())
    }

    /// Marks an in-flight operation as `FailedRetryable` without an HTTP status code.
    pub fn mark_failed_retryable(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        self.mark_failed_retryable_with_status(logical_op_id, None, reason, now_ms)
    }

    /// Marks an in-flight operation as `FailedRetryable` with an optional HTTP status code.
    pub fn mark_failed_retryable_with_status(
        &mut self,
        logical_op_id: &str,
        http_status: Option<u16>,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let is_chat = {
            let op = self
                .operations
                .get_mut(logical_op_id)
                .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
            if !matches!(op.outcome, OperationOutcome::Pending) {
                return Err(IdempotencyError::InvalidTransition {
                    logical_op_id: logical_op_id.to_owned(),
                    from: op.outcome.state_name().to_owned(),
                    to: "failed_retryable".to_owned(),
                });
            }
            op.outcome = OperationOutcome::FailedRetryable {
                http_status,
                reason,
            };
            op.updated_at_ms = now_ms;
            op.kind.is_chat()
        };
        self.record_settled(logical_op_id, now_ms, is_chat);
        self.maybe_sweep_expired_settled(now_ms);
        Ok(())
    }

    /// Marks an in-flight operation as `FailedDefinitive` (e.g. HTTP 400/401/403/404/409/422),
    /// permanently blocking retries for this logical operation ID.
    pub fn mark_failed_definitive(
        &mut self,
        logical_op_id: &str,
        http_status: Option<u16>,
        error_code: Option<String>,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let is_chat = {
            let op = self
                .operations
                .get_mut(logical_op_id)
                .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
            if !matches!(op.outcome, OperationOutcome::Pending) {
                return Err(IdempotencyError::InvalidTransition {
                    logical_op_id: logical_op_id.to_owned(),
                    from: op.outcome.state_name().to_owned(),
                    to: "failed_definitive".to_owned(),
                });
            }
            op.outcome = OperationOutcome::FailedDefinitive {
                http_status,
                error_code,
                reason,
            };
            op.updated_at_ms = now_ms;
            op.kind.is_chat()
        };
        self.record_settled(logical_op_id, now_ms, is_chat);
        self.maybe_sweep_expired_settled(now_ms);
        Ok(())
    }

    /// Backward-compatible alias for [`Self::mark_unknown_needs_reconciliation`].
    pub fn mark_unknown(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        self.mark_unknown_needs_reconciliation(logical_op_id, reason, now_ms)
    }

    /// Marks an in-flight operation as `UnknownNeedsReconciliation` (e.g. transport
    /// timeout or disconnect), locking out blind retries until reconciliation completes.
    pub fn mark_unknown_needs_reconciliation(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        if !matches!(op.outcome, OperationOutcome::Pending) {
            return Err(IdempotencyError::InvalidTransition {
                logical_op_id: logical_op_id.to_owned(),
                from: op.outcome.state_name().to_owned(),
                to: "unknown_needs_reconciliation".to_owned(),
            });
        }
        let dispatched_at_ms = op.updated_at_ms;
        op.outcome = OperationOutcome::UnknownNeedsReconciliation {
            reason,
            dispatched_at_ms,
        };
        op.updated_at_ms = now_ms;
        Ok(())
    }

    /// Marks an in-flight operation as `ProtocolErrorAfterPossibleCommit` (e.g. HTTP 2xx
    /// with malformed/truncated JSON body), strictly locking out retries until read-only
    /// server reconciliation confirms the outcome.
    pub fn mark_protocol_error_after_possible_commit(
        &mut self,
        logical_op_id: &str,
        http_status: u16,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        if !matches!(op.outcome, OperationOutcome::Pending) {
            return Err(IdempotencyError::InvalidTransition {
                logical_op_id: logical_op_id.to_owned(),
                from: op.outcome.state_name().to_owned(),
                to: "protocol_error_after_possible_commit".to_owned(),
            });
        }
        op.outcome = OperationOutcome::ProtocolErrorAfterPossibleCommit {
            http_status,
            reason,
        };
        op.updated_at_ms = now_ms;
        Ok(())
    }

    /// Marks a `Pending` or `FailedRetryable` operation as `Cancelled`.
    pub fn mark_cancelled(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let is_chat = {
            let op = self
                .operations
                .get_mut(logical_op_id)
                .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
            if !matches!(
                op.outcome,
                OperationOutcome::Pending | OperationOutcome::FailedRetryable { .. }
            ) {
                return Err(IdempotencyError::InvalidTransition {
                    logical_op_id: logical_op_id.to_owned(),
                    from: op.outcome.state_name().to_owned(),
                    to: "cancelled".to_owned(),
                });
            }
            op.outcome = OperationOutcome::Cancelled { reason };
            op.updated_at_ms = now_ms;
            op.kind.is_chat()
        };
        self.record_settled(logical_op_id, now_ms, is_chat);
        self.maybe_sweep_expired_settled(now_ms);
        Ok(())
    }

    /// Backward-compatible wrapper around [`Self::reconcile_outcome`].
    pub fn reconcile(
        &mut self,
        logical_op_id: &str,
        server_confirmed: bool,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let result = if server_confirmed {
            ReconciliationResult::ConfirmedSucceeded { receipt_ref: None }
        } else {
            ReconciliationResult::ConfirmedNotApplied {
                reason: "reconciled as not applied on server".to_owned(),
            }
        };
        self.reconcile_outcome(logical_op_id, result, now_ms)
    }

    /// Resolves an unresolved (`UnknownNeedsReconciliation`, `ProtocolErrorAfterPossibleCommit`,
    /// or `Pending`) operation using authoritative server reconciliation results.
    pub fn reconcile_outcome(
        &mut self,
        logical_op_id: &str,
        result: ReconciliationResult,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let settled_chat = {
            let op = self
                .operations
                .get_mut(logical_op_id)
                .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
            if !op.outcome.is_unresolved() {
                return Err(IdempotencyError::InvalidTransition {
                    logical_op_id: logical_op_id.to_owned(),
                    from: op.outcome.state_name().to_owned(),
                    to: "reconciled".to_owned(),
                });
            }
            match result {
                ReconciliationResult::ConfirmedSucceeded { receipt_ref } => {
                    op.outcome = OperationOutcome::Succeeded { receipt_ref };
                    op.updated_at_ms = now_ms;
                    Some(op.kind.is_chat())
                }
                ReconciliationResult::ConfirmedNotApplied { reason } => {
                    op.outcome = OperationOutcome::FailedRetryable {
                        http_status: None,
                        reason,
                    };
                    op.updated_at_ms = now_ms;
                    Some(op.kind.is_chat())
                }
                ReconciliationResult::ConfirmedFailedDefinitive {
                    http_status,
                    error_code,
                    reason,
                } => {
                    op.outcome = OperationOutcome::FailedDefinitive {
                        http_status,
                        error_code,
                        reason,
                    };
                    op.updated_at_ms = now_ms;
                    Some(op.kind.is_chat())
                }
                ReconciliationResult::ConfirmedCancelled { reason } => {
                    op.outcome = OperationOutcome::Cancelled { reason };
                    op.updated_at_ms = now_ms;
                    Some(op.kind.is_chat())
                }
                ReconciliationResult::StillUnknown { reason } => {
                    match &op.outcome {
                        OperationOutcome::ProtocolErrorAfterPossibleCommit {
                            http_status, ..
                        } => {
                            op.outcome = OperationOutcome::ProtocolErrorAfterPossibleCommit {
                                http_status: *http_status,
                                reason,
                            };
                        }
                        OperationOutcome::UnknownNeedsReconciliation {
                            dispatched_at_ms, ..
                        } => {
                            op.outcome = OperationOutcome::UnknownNeedsReconciliation {
                                reason,
                                dispatched_at_ms: *dispatched_at_ms,
                            };
                        }
                        OperationOutcome::Pending => {
                            let dispatched_at_ms = op.updated_at_ms;
                            op.outcome = OperationOutcome::UnknownNeedsReconciliation {
                                reason,
                                dispatched_at_ms,
                            };
                        }
                        _ => {}
                    }
                    op.updated_at_ms = now_ms;
                    None
                }
            }
        };

        if let Some(is_chat) = settled_chat {
            self.record_settled(logical_op_id, now_ms, is_chat);
            self.maybe_sweep_expired_settled(now_ms);
        }
        Ok(())
    }

    fn evict_excess_completed_gen(&mut self, now_ms: u64) {
        if self.completed_gen.len() <= MAX_COMPLETED_GEN_ENTRIES {
            return;
        }
        let mut to_evict = Vec::new();
        let mut excess = self.completed_gen.len() - MAX_COMPLETED_GEN_ENTRIES;
        for entry in &self.completed_gen_lru {
            if excess == 0 {
                break;
            }
            if !self.has_unresolved_op_for_base(&entry.2) {
                to_evict.push(entry.clone());
                excess -= 1;
            }
        }
        for evicted in to_evict {
            self.completed_gen_lru.remove(&evicted);
            if let Some(removed) = self.completed_gen.remove(&evicted.2) {
                let ttl = Self::completed_gen_retention_ms(&evicted.2);
                let still_within_ttl =
                    now_ms == 0 || now_ms.saturating_sub(removed.last_used_ms) < ttl;
                if still_within_ttl {
                    self.generation_floor = self.generation_floor.max(removed.generation);
                    self.generation_floor_updated_at_ms = self
                        .generation_floor_updated_at_ms
                        .max(removed.last_used_ms);
                }
            }
        }
    }

    /// Allocates and records the next monotonic generation counter for `base_id`.
    ///
    /// Bounded to [`MAX_COMPLETED_GEN_ENTRIES`] with a monotonic `generation_floor` raised
    /// whenever a non-expired entry is evicted so generations NEVER roll back, and NEVER
    /// evicts an entry while any unresolved operation exists for that `base_id`.
    pub fn allocate_generation(&mut self, base_id: &str, now_ms: u64) -> u64 {
        let next_gen = self.current_generation(base_id).saturating_add(1);
        if let Some(prev) = self.completed_gen.get(base_id) {
            let old_key = (prev.last_used_ms, prev.seq, base_id.to_owned());
            self.completed_gen_lru.remove(&old_key);
        }

        let seq = self.next_seq();
        self.completed_gen.insert(
            base_id.to_owned(),
            GenerationEntry {
                generation: next_gen,
                last_used_ms: now_ms,
                seq,
            },
        );
        self.completed_gen_lru
            .insert((now_ms, seq, base_id.to_owned()));

        self.evict_excess_completed_gen(now_ms);
        next_gen
    }

    /// Returns the current generation counter for `base_id`, clamped below by `generation_floor`.
    #[must_use]
    pub fn current_generation(&self, base_id: &str) -> u64 {
        self.completed_gen
            .get(base_id)
            .map_or(0, |entry| entry.generation)
            .max(self.generation_floor)
    }

    /// Returns `(generation_floor, generation_floor_updated_at_ms)` for this scope.
    #[must_use]
    pub const fn generation_floor(&self) -> (u64, u64) {
        (self.generation_floor, self.generation_floor_updated_at_ms)
    }

    /// Monotonically merges a persisted or cross-tab `generation_floor`.
    pub fn restore_generation_floor(&mut self, floor: u64, updated_at_ms: u64) {
        if floor > self.generation_floor {
            self.generation_floor = floor;
            self.generation_floor_updated_at_ms =
                self.generation_floor_updated_at_ms.max(updated_at_ms);
        } else if floor == self.generation_floor && floor > 0 {
            self.generation_floor_updated_at_ms =
                self.generation_floor_updated_at_ms.max(updated_at_ms);
        }
    }

    /// Attaches an [`ApprovalDecisionExpectation`] to an existing tracked operation for
    /// strict server reconciliation.
    pub fn set_approval_expectation(
        &mut self,
        logical_op_id: &str,
        expectation: ApprovalDecisionExpectation,
    ) -> bool {
        if let Some(op) = self.operations.get_mut(logical_op_id) {
            op.approval_expectation = Some(expectation);
            true
        } else {
            false
        }
    }

    /// Attaches a [`V2CapabilityExpectation`] to an existing tracked operation for
    /// strict server receipt reconciliation.
    pub fn set_v2_capability_expectation(
        &mut self,
        logical_op_id: &str,
        expectation: V2CapabilityExpectation,
    ) -> bool {
        if let Some(op) = self.operations.get_mut(logical_op_id) {
            op.v2_capability_expectation = Some(expectation);
            true
        } else {
            false
        }
    }

    #[must_use]
    pub fn get(&self, logical_op_id: &str) -> Option<&TrackedOperation> {
        self.operations.get(logical_op_id)
    }

    #[must_use]
    pub fn is_locked_unknown(&self, logical_op_id: &str) -> bool {
        matches!(
            self.operations.get(logical_op_id).map(|o| &o.outcome),
            Some(
                OperationOutcome::UnknownNeedsReconciliation { .. }
                    | OperationOutcome::ProtocolErrorAfterPossibleCommit { .. }
            )
        )
    }

    #[must_use]
    pub fn is_protocol_error_locked(&self, logical_op_id: &str) -> bool {
        matches!(
            self.operations.get(logical_op_id).map(|o| &o.outcome),
            Some(OperationOutcome::ProtocolErrorAfterPossibleCommit { .. })
        )
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.operations.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.operations.is_empty()
    }

    /// Number of currently unresolved operations (`Pending`, `UnknownNeedsReconciliation`,
    /// `ProtocolErrorAfterPossibleCommit`).
    #[must_use]
    pub fn unresolved_count(&self) -> usize {
        self.operations
            .len()
            .saturating_sub(self.settled_index_keys.len())
    }

    /// Number of currently retained settled operations (bounded by [`MAX_SETTLED_ENTRIES`]).
    #[must_use]
    pub fn settled_count(&self) -> usize {
        self.settled_index_keys.len()
    }

    /// Number of generation counters retained in `completed_gen`.
    #[must_use]
    pub fn completed_gen_count(&self) -> usize {
        self.completed_gen.len()
    }

    /// Sets the fail-closed storage fault state, blocking all new mutations until cleared.
    pub fn set_storage_fault(&mut self, reason: impl Into<String>) {
        self.storage_fault = Some(reason.into());
    }

    /// Clears any active fail-closed storage fault state (e.g. on logout/401 or recovery).
    pub fn clear_storage_fault(&mut self) {
        self.storage_fault = None;
    }

    /// Returns the active fail-closed storage fault reason, if any.
    #[must_use]
    pub fn storage_fault(&self) -> Option<&str> {
        self.storage_fault.as_deref()
    }

    /// Finds any unresolved operation matching `base_logical_id` directly or any generation
    /// `{base_logical_id}:attempt=<N>`, preventing cross-generation lock bypass after reload.
    #[must_use]
    pub fn find_unresolved_for_base(&self, base_logical_id: &str) -> Option<&TrackedOperation> {
        let prefix = format!("{base_logical_id}:attempt=");
        self.operations.values().find(|op| {
            op.outcome.is_unresolved()
                && (op.logical_op_id == base_logical_id || op.logical_op_id.starts_with(&prefix))
        })
    }

    /// Ensures `completed_gen[base_id]` is at least `min_gen` (strictly monotonic).
    pub fn ensure_generation_at_least(&mut self, base_id: &str, min_gen: u64, now_ms: u64) -> bool {
        if base_id.trim().is_empty() || min_gen == 0 {
            return false;
        }
        if let Some(prev) = self.completed_gen.get(base_id) {
            if prev.generation >= min_gen {
                return false;
            }
            let old_key = (prev.last_used_ms, prev.seq, base_id.to_owned());
            self.completed_gen_lru.remove(&old_key);
        }
        let seq = self.next_seq();
        self.completed_gen.insert(
            base_id.to_owned(),
            GenerationEntry {
                generation: min_gen,
                last_used_ms: now_ms,
                seq,
            },
        );
        self.completed_gen_lru
            .insert((now_ms, seq, base_id.to_owned()));
        self.evict_excess_completed_gen(now_ms);
        true
    }

    /// Returns the backend-aligned retention window for a `completed_gen` base ID:
    /// 30 days for chat messages (`web-msg-*`), 24 hours for all other operations.
    #[must_use]
    pub fn completed_gen_retention_ms(base_id: &str) -> u64 {
        if base_id.starts_with("web-msg-") {
            CHAT_MESSAGE_SUCCEEDED_RETENTION_MS
        } else {
            DEFAULT_SUCCEEDED_RETENTION_MS
        }
    }

    /// Prunes expired `completed_gen` counters whose age meets or exceeds
    /// [`Self::completed_gen_retention_ms`], NEVER pruning any entry with an
    /// unresolved operation for that base ID.
    pub fn prune_expired_completed_generations(&mut self, now_ms: u64) -> usize {
        let expired: Vec<(u64, u64, String)> = self
            .completed_gen
            .iter()
            .filter_map(|(base_id, entry)| {
                let ttl = Self::completed_gen_retention_ms(base_id);
                if now_ms.saturating_sub(entry.last_used_ms) >= ttl
                    && !self.has_unresolved_op_for_base(base_id)
                {
                    Some((entry.last_used_ms, entry.seq, base_id.clone()))
                } else {
                    None
                }
            })
            .collect();
        for key in &expired {
            self.completed_gen_lru.remove(key);
            self.completed_gen.remove(&key.2);
        }
        expired.len()
    }

    /// Exports secret-free `completed_gen` counters for persistence across reloads.
    #[must_use]
    pub fn completed_generations_snapshot(&self) -> BTreeMap<String, u64> {
        self.completed_gen
            .iter()
            .map(|(k, v)| (k.clone(), v.generation))
            .collect()
    }

    /// Exports secret-free `completed_gen` counters with their `last_used_ms` timestamps.
    #[must_use]
    pub fn completed_generations_with_timestamps(&self) -> BTreeMap<String, (u64, u64)> {
        self.completed_gen
            .iter()
            .map(|(k, v)| (k.clone(), (v.generation, v.last_used_ms)))
            .collect()
    }

    /// Restores persisted `completed_gen` counters monotonically (`max(existing, restored)`).
    pub fn restore_completed_generations(
        &mut self,
        gens: BTreeMap<String, u64>,
        now_ms: u64,
    ) -> usize {
        let mut updated = 0usize;
        for (base_id, gen_num) in gens {
            if self.ensure_generation_at_least(&base_id, gen_num, now_ms) {
                updated += 1;
            }
        }
        updated
    }

    /// Restores persisted `completed_gen` counters while preserving each entry's original
    /// `last_used_ms` so reloads never reset the expiry clock, merging monotonically with
    /// `max(existing, restored)`.
    pub fn restore_completed_generations_with_timestamps(
        &mut self,
        entries: BTreeMap<String, (u64, u64)>,
        now_ms: u64,
    ) -> usize {
        let mut updated = 0usize;
        for (base_id, (gen_num, last_used_ms)) in entries {
            let effective_ts = if last_used_ms == 0 {
                now_ms
            } else {
                last_used_ms
            };
            if self.ensure_generation_at_least(&base_id, gen_num, effective_ts) {
                updated += 1;
            }
        }
        updated
    }

    /// Exports secret-free snapshots of all unresolved operations so they can be
    /// persisted across reloads and reconciled on next startup.
    #[must_use]
    pub fn unresolved_snapshots(&self) -> Vec<UnresolvedOperationSnapshot> {
        self.operations
            .values()
            .filter(|op| op.outcome.is_unresolved())
            .map(|op| UnresolvedOperationSnapshot {
                logical_op_id: op.logical_op_id.clone(),
                kind: op.kind.clone(),
                idempotency_key: op.idempotency_key.clone(),
                payload_sha256: op.payload_sha256.clone(),
                scope_fingerprint: op.scope_fingerprint.clone(),
                outcome: op.outcome.clone(),
                created_at_ms: op.created_at_ms,
                updated_at_ms: op.updated_at_ms,
                approval_expectation: op.approval_expectation.clone(),
                v2_capability_expectation: op.v2_capability_expectation.clone(),
            })
            .collect()
    }

    /// Restores unresolved operation snapshots after a reload for safe reconciliation.
    ///
    /// - Any snapshot that was `Pending` prior to reload is conservatively downgraded to
    ///   `UnknownNeedsReconciliation` because the server may have committed it before crash/reload.
    /// - Settled snapshots are ignored; already-tracked `logical_op_id` entries are preserved.
    /// - Returns the number of restored unresolved operations.
    pub fn restore_unresolved_snapshots(
        &mut self,
        snapshots: Vec<UnresolvedOperationSnapshot>,
        now_ms: u64,
    ) -> usize {
        self.restore_unresolved_snapshots_for_scope(snapshots, None, now_ms)
    }

    /// Restores unresolved operation snapshots optionally filtered to `expected_scope_fingerprint`
    /// so cross-account snapshots in shared storage never leak into another authenticated session.
    pub fn restore_unresolved_snapshots_for_scope(
        &mut self,
        snapshots: Vec<UnresolvedOperationSnapshot>,
        expected_scope_fingerprint: Option<&str>,
        now_ms: u64,
    ) -> usize {
        let mut restored = 0usize;
        for snap in snapshots {
            if !snap.outcome.is_unresolved() {
                continue;
            }
            if let Some(expected_fp) = expected_scope_fingerprint
                && snap.scope_fingerprint != expected_fp
            {
                continue;
            }
            if let Some((base_id, gen_str)) = snap.logical_op_id.rsplit_once(":attempt=")
                && !base_id.is_empty()
                && let Ok(gen_num) = gen_str.parse::<u64>()
                && gen_num > 0
            {
                self.ensure_generation_at_least(base_id, gen_num, now_ms);
            }
            if self.operations.contains_key(&snap.logical_op_id) {
                continue;
            }
            let (outcome, updated_at_ms) = match snap.outcome {
                OperationOutcome::Pending => (
                    OperationOutcome::UnknownNeedsReconciliation {
                        reason:
                            "restored in-flight operation after reload; reconciliation required"
                                .to_owned(),
                        dispatched_at_ms: snap.updated_at_ms,
                    },
                    now_ms,
                ),
                other => (other, snap.updated_at_ms),
            };
            self.operations.insert(
                snap.logical_op_id.clone(),
                TrackedOperation {
                    logical_op_id: snap.logical_op_id,
                    kind: snap.kind,
                    idempotency_key: snap.idempotency_key,
                    payload_sha256: snap.payload_sha256,
                    scope_fingerprint: snap.scope_fingerprint,
                    outcome,
                    created_at_ms: snap.created_at_ms,
                    updated_at_ms,
                    approval_expectation: snap.approval_expectation,
                    v2_capability_expectation: snap.v2_capability_expectation,
                },
            );
            restored += 1;
        }
        restored
    }

    /// Returns the backend-aligned retention window for a succeeded operation kind.
    ///
    /// - `OperationKind::SendMessage`: 30 days (matches `ui_spaces_routes.py` `ui_channel_message`).
    /// - All other operations: 24 hours (matches `commands.py` `_idem_begin`).
    #[must_use]
    pub const fn succeeded_retention_ms(kind: &OperationKind) -> u64 {
        match kind {
            OperationKind::SendMessage => CHAT_MESSAGE_SUCCEEDED_RETENTION_MS,
            _ => DEFAULT_SUCCEEDED_RETENTION_MS,
        }
    }

    /// Returns the TTL for a given operation kind and outcome, or `None` for unresolved
    /// outcomes (which are NEVER auto-evicted).
    #[must_use]
    pub const fn retention_ms(kind: &OperationKind, outcome: &OperationOutcome) -> Option<u64> {
        match outcome {
            OperationOutcome::Pending
            | OperationOutcome::UnknownNeedsReconciliation { .. }
            | OperationOutcome::ProtocolErrorAfterPossibleCommit { .. } => None,
            OperationOutcome::Succeeded { .. } => Some(Self::succeeded_retention_ms(kind)),
            OperationOutcome::FailedDefinitive { .. }
            | OperationOutcome::FailedRetryable { .. }
            | OperationOutcome::Cancelled { .. } => Some(TERMINAL_FAILED_RETENTION_MS),
        }
    }

    fn maybe_sweep_expired_settled(&mut self, now_ms: u64) {
        if now_ms < self.last_ttl_sweep_ms.saturating_add(TTL_SWEEP_INTERVAL_MS) {
            return;
        }
        self.last_ttl_sweep_ms = now_ms;
        self.prune_expired_settled_by_policy(now_ms);
    }

    /// Removes settled entries strictly older than their outcome/kind-specific TTL.
    /// Unresolved operations are NEVER evicted.
    pub fn prune_expired_settled_by_policy(&mut self, now_ms: u64) -> usize {
        let expired: Vec<String> = self
            .operations
            .iter()
            .filter_map(|(id, op)| {
                let ttl = Self::retention_ms(&op.kind, &op.outcome)?;
                if now_ms >= op.updated_at_ms.saturating_add(ttl) {
                    Some(id.clone())
                } else {
                    None
                }
            })
            .collect();

        for id in &expired {
            self.remove_from_settled_index(id);
            self.operations.remove(id);
        }
        expired.len()
    }

    /// Removes only `Succeeded` entries strictly older than their kind-specific backend TTL.
    pub fn prune_expired_succeeded_by_policy(&mut self, now_ms: u64) -> usize {
        let expired: Vec<String> = self
            .operations
            .iter()
            .filter_map(|(id, op)| {
                if !matches!(op.outcome, OperationOutcome::Succeeded { .. }) {
                    return None;
                }
                let max_age_ms = Self::succeeded_retention_ms(&op.kind);
                if now_ms >= op.updated_at_ms.saturating_add(max_age_ms) {
                    Some(id.clone())
                } else {
                    None
                }
            })
            .collect();

        for id in &expired {
            self.remove_from_settled_index(id);
            self.operations.remove(id);
        }
        expired.len()
    }

    /// Removes only `Succeeded` entries strictly older than `max_age_ms` relative to `now_ms`.
    ///
    /// Unresolved entries (`Pending`, `UnknownNeedsReconciliation`,
    /// `ProtocolErrorAfterPossibleCommit`) are NEVER evicted.
    pub fn prune_expired_succeeded(&mut self, now_ms: u64, max_age_ms: u64) -> usize {
        let expired: Vec<String> = self
            .operations
            .iter()
            .filter_map(|(id, op)| {
                if !matches!(op.outcome, OperationOutcome::Succeeded { .. }) {
                    return None;
                }
                if now_ms >= op.updated_at_ms.saturating_add(max_age_ms) {
                    Some(id.clone())
                } else {
                    None
                }
            })
            .collect();

        for id in &expired {
            self.remove_from_settled_index(id);
            self.operations.remove(id);
        }
        expired.len()
    }

    /// Purges all tracked operations, settled indexes, and generation counters (e.g. on logout).
    pub fn purge(&mut self) {
        self.operations.clear();
        self.settled_chat_index.clear();
        self.settled_non_chat_index.clear();
        self.settled_index_keys.clear();
        self.completed_gen.clear();
        self.completed_gen_lru.clear();
        self.generation_floor = 0;
        self.generation_floor_updated_at_ms = 0;
        self.seq_counter = 0;
        self.last_ttl_sweep_ms = 0;
        self.storage_fault = None;
    }
}

#[cfg(test)]
mod r11_ttl_tests {
    use super::*;

    fn test_scope(epoch: u64) -> SessionScopeKey {
        SessionScopeKey {
            tenant_id: "tenant-a".to_owned(),
            account_id: "acct-1".to_owned(),
            workspace_id: "ws-main".to_owned(),
            session_epoch: epoch,
            revocation_epoch: 1,
        }
    }

    #[test]
    fn send_message_retains_for_30_days_while_task_control_evicts_after_24h() {
        let mut tracker = IdempotencyTracker::default();
        let t0: u64 = 1_000_000;
        let _ = tracker
            .begin_or_reuse("msg-1", OperationKind::SendMessage, b"hi", 1, t0)
            .unwrap();
        tracker.mark_succeeded("msg-1", t0).unwrap();

        let _ = tracker
            .begin_or_reuse("tsk-1", OperationKind::TaskControl, b"cancel", 1, t0)
            .unwrap();
        tracker.mark_succeeded("tsk-1", t0).unwrap();

        // At 25 hours: TaskControl evicted, SendMessage retained.
        let t_25h = t0 + 25 * 60 * 60 * 1000;
        let evicted = tracker.prune_expired_succeeded_by_policy(t_25h);
        assert_eq!(evicted, 1);
        assert!(tracker.get("tsk-1").is_none());
        assert!(tracker.get("msg-1").is_some());

        // At 30 days + 1ms: SendMessage evicted.
        let t_30d = t0 + CHAT_MESSAGE_SUCCEEDED_RETENTION_MS + 1;
        let evicted2 = tracker.prune_expired_succeeded_by_policy(t_30d);
        assert_eq!(evicted2, 1);
        assert!(tracker.get("msg-1").is_none());
        assert_eq!(tracker.settled_count(), 0);
    }

    #[test]
    fn double_click_while_pending_rejects_with_already_in_flight() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(1);
        let key = tracker
            .begin_scoped("op-dc", OperationKind::TaskCreate, b"create", &scope, 100)
            .unwrap();
        assert!(key.starts_with("idem-tcr-"));
        assert_eq!(key.len(), "idem-tcr-".len() + 32);
        assert_eq!(tracker.unresolved_count(), 1);
        assert_eq!(tracker.settled_count(), 0);

        let dup = tracker.begin_scoped("op-dc", OperationKind::TaskCreate, b"create", &scope, 105);
        assert_eq!(
            dup,
            Err(IdempotencyError::AlreadyInFlight {
                logical_op_id: "op-dc".to_owned(),
                idempotency_key: key,
            })
        );
    }

    #[test]
    fn post_success_double_click_rejects_and_records_receipt() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(2);
        let _ = tracker
            .begin_scoped(
                "op-succ",
                OperationKind::SendMessage,
                b"hello",
                &scope,
                1000,
            )
            .unwrap();
        tracker
            .mark_succeeded_with_receipt("op-succ", Some("rcpt-99".to_owned()), 1010)
            .unwrap();

        assert_eq!(tracker.unresolved_count(), 0);
        assert_eq!(tracker.settled_count(), 1);
        assert_eq!(
            tracker.get("op-succ").unwrap().outcome,
            OperationOutcome::Succeeded {
                receipt_ref: Some("rcpt-99".to_owned())
            }
        );

        let dup = tracker.begin_scoped(
            "op-succ",
            OperationKind::SendMessage,
            b"hello",
            &scope,
            1020,
        );
        assert_eq!(
            dup,
            Err(IdempotencyError::AlreadySucceeded {
                logical_op_id: "op-succ".to_owned(),
            })
        );
    }

    #[test]
    fn same_payload_retry_after_failed_retryable_reuses_exact_key() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(3);
        let k1 = tracker
            .begin_scoped(
                "op-retry",
                OperationKind::SkillLifecycle,
                b"install:foo",
                &scope,
                200,
            )
            .unwrap();
        tracker
            .mark_failed_retryable_with_status(
                "op-retry",
                Some(503),
                "service unavailable".into(),
                210,
            )
            .unwrap();
        assert_eq!(tracker.unresolved_count(), 0);
        assert_eq!(tracker.settled_count(), 1);

        let k2 = tracker
            .begin_scoped(
                "op-retry",
                OperationKind::SkillLifecycle,
                b"install:foo",
                &scope,
                220,
            )
            .unwrap();
        assert_eq!(k1, k2);
        assert_eq!(tracker.unresolved_count(), 1);
        assert_eq!(tracker.settled_count(), 0);
        assert_eq!(
            tracker.get("op-retry").unwrap().outcome,
            OperationOutcome::Pending
        );
    }

    #[test]
    fn payload_and_kind_mismatch_rejected() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(4);
        let _ = tracker
            .begin_scoped(
                "op-pm",
                OperationKind::ApprovalDecision,
                b"approve:1",
                &scope,
                100,
            )
            .unwrap();

        assert_eq!(
            tracker.begin_scoped(
                "op-pm",
                OperationKind::ApprovalDecision,
                b"reject:1",
                &scope,
                110,
            ),
            Err(IdempotencyError::PayloadMismatch {
                logical_op_id: "op-pm".to_owned(),
            })
        );

        assert_eq!(
            tracker.begin_scoped(
                "op-pm",
                OperationKind::DeviceControl,
                b"approve:1",
                &scope,
                120,
            ),
            Err(IdempotencyError::PayloadMismatch {
                logical_op_id: "op-pm".to_owned(),
            })
        );
    }

    #[test]
    fn scope_mismatch_rejected_across_all_scope_dimensions() {
        let mut tracker = IdempotencyTracker::default();
        let base = test_scope(10);
        let _ = tracker
            .begin_scoped("op-sc", OperationKind::MemoryControl, b"put", &base, 100)
            .unwrap();

        let mut diff_tenant = base.clone();
        diff_tenant.tenant_id = "tenant-b".to_owned();
        assert_eq!(
            tracker.begin_scoped(
                "op-sc",
                OperationKind::MemoryControl,
                b"put",
                &diff_tenant,
                101,
            ),
            Err(IdempotencyError::ScopeMismatch {
                logical_op_id: "op-sc".to_owned(),
            })
        );

        let mut diff_account = base.clone();
        diff_account.account_id = "acct-2".to_owned();
        assert!(matches!(
            tracker.begin_scoped(
                "op-sc",
                OperationKind::MemoryControl,
                b"put",
                &diff_account,
                102,
            ),
            Err(IdempotencyError::ScopeMismatch { .. })
        ));

        let mut diff_ws = base.clone();
        diff_ws.workspace_id = "ws-other".to_owned();
        assert!(matches!(
            tracker.begin_scoped("op-sc", OperationKind::MemoryControl, b"put", &diff_ws, 103),
            Err(IdempotencyError::ScopeMismatch { .. })
        ));

        let mut diff_epoch = base.clone();
        diff_epoch.session_epoch = 11;
        assert!(matches!(
            tracker.begin_scoped(
                "op-sc",
                OperationKind::MemoryControl,
                b"put",
                &diff_epoch,
                104,
            ),
            Err(IdempotencyError::ScopeMismatch { .. })
        ));

        let mut diff_rev = base;
        diff_rev.revocation_epoch = 2;
        assert!(matches!(
            tracker.begin_scoped(
                "op-sc",
                OperationKind::MemoryControl,
                b"put",
                &diff_rev,
                105,
            ),
            Err(IdempotencyError::ScopeMismatch { .. })
        ));
    }

    #[test]
    fn unknown_needs_reconciliation_blocks_blind_retry_and_honors_recovery_policy() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(5);

        // Read-only reconciliation policy (ApprovalDecision)
        let apr_key = tracker
            .begin_scoped(
                "op-apr",
                OperationKind::ApprovalDecision,
                b"approve:42",
                &scope,
                500,
            )
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("op-apr", "tcp reset".into(), 550)
            .unwrap();
        assert!(tracker.is_locked_unknown("op-apr"));
        assert!(tracker.get("op-apr").unwrap().outcome.is_unresolved());
        assert_eq!(
            tracker.get("op-apr").unwrap().outcome,
            OperationOutcome::UnknownNeedsReconciliation {
                reason: "tcp reset".to_owned(),
                dispatched_at_ms: 500,
            }
        );

        // Blind retry blocked
        assert_eq!(
            tracker.begin_scoped(
                "op-apr",
                OperationKind::ApprovalDecision,
                b"approve:42",
                &scope,
                560,
            ),
            Err(IdempotencyError::LockedUnknown {
                logical_op_id: "op-apr".to_owned(),
                idempotency_key: apr_key.clone(),
            })
        );
        // Controlled same-key replay ALSO blocked for ReconcileReadOnlyOnly
        assert_eq!(
            tracker.begin_idempotent_replay(
                "op-apr",
                OperationKind::ApprovalDecision,
                b"approve:42",
                &scope,
                570,
            ),
            Err(IdempotencyError::LockedUnknown {
                logical_op_id: "op-apr".to_owned(),
                idempotency_key: apr_key,
            })
        );

        // ReconcileOrSameKeyReplay policy (SendMessage)
        let msg_key = tracker
            .begin_scoped("op-msg", OperationKind::SendMessage, b"hello", &scope, 600)
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("op-msg", "timeout".into(), 650)
            .unwrap();
        // Blind retry via begin_scoped is still blocked
        assert!(matches!(
            tracker.begin_scoped("op-msg", OperationKind::SendMessage, b"hello", &scope, 660),
            Err(IdempotencyError::LockedUnknown { .. })
        ));
        // Explicit controlled replay succeeds with identical key
        let replayed = tracker
            .begin_idempotent_replay("op-msg", OperationKind::SendMessage, b"hello", &scope, 670)
            .unwrap();
        assert_eq!(replayed, msg_key);
        assert_eq!(
            tracker.get("op-msg").unwrap().outcome,
            OperationOutcome::Pending
        );
    }

    #[test]
    fn protocol_error_after_possible_commit_blocks_both_blind_retry_and_replay() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(6);

        let key = tracker
            .begin_scoped("op-200", OperationKind::SendMessage, b"msg", &scope, 700)
            .unwrap();
        tracker
            .mark_protocol_error_after_possible_commit(
                "op-200",
                200,
                "truncated JSON body".into(),
                710,
            )
            .unwrap();

        assert!(tracker.is_locked_unknown("op-200"));
        assert!(tracker.is_protocol_error_locked("op-200"));
        assert!(tracker.get("op-200").unwrap().outcome.is_unresolved());

        assert_eq!(
            tracker.begin_scoped("op-200", OperationKind::SendMessage, b"msg", &scope, 720),
            Err(IdempotencyError::ProtocolErrorLocked {
                logical_op_id: "op-200".to_owned(),
                idempotency_key: key.clone(),
                http_status: 200,
            })
        );
        // Even for SendMessage, ProtocolErrorAfterPossibleCommit forbids blind replay
        assert_eq!(
            tracker.begin_idempotent_replay(
                "op-200",
                OperationKind::SendMessage,
                b"msg",
                &scope,
                730,
            ),
            Err(IdempotencyError::ProtocolErrorLocked {
                logical_op_id: "op-200".to_owned(),
                idempotency_key: key,
                http_status: 200,
            })
        );

        // Read-only reconciliation unlocks it cleanly
        tracker
            .reconcile_outcome(
                "op-200",
                ReconciliationResult::ConfirmedSucceeded {
                    receipt_ref: Some("srv-msg-1".to_owned()),
                },
                740,
            )
            .unwrap();
        assert!(!tracker.is_locked_unknown("op-200"));
        assert_eq!(
            tracker.get("op-200").unwrap().outcome,
            OperationOutcome::Succeeded {
                receipt_ref: Some("srv-msg-1".to_owned()),
            }
        );
    }

    #[test]
    fn definitive_failures_409_401_403_block_retry_and_expire_after_1h() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(7);
        let t0: u64 = 10_000;

        for (id, status, code, reason) in [
            ("op-409", 409u16, "CONFLICT", "version conflict"),
            ("op-401", 401u16, "UNAUTHORIZED", "token expired"),
            ("op-403", 403u16, "FORBIDDEN", "insufficient role"),
        ] {
            let _ = tracker
                .begin_scoped(id, OperationKind::DeviceControl, b"estop", &scope, t0)
                .unwrap();
            tracker
                .mark_failed_definitive(
                    id,
                    Some(status),
                    Some(code.to_owned()),
                    reason.to_owned(),
                    t0 + 10,
                )
                .unwrap();
            assert_eq!(
                tracker.begin_scoped(id, OperationKind::DeviceControl, b"estop", &scope, t0 + 20),
                Err(IdempotencyError::FailedDefinitive {
                    logical_op_id: id.to_owned(),
                    reason: reason.to_owned(),
                })
            );
        }
        assert_eq!(tracker.settled_count(), 3);

        // Before 1h: retained
        assert_eq!(
            tracker.prune_expired_settled_by_policy(t0 + TERMINAL_FAILED_RETENTION_MS),
            0
        );
        // At 1h + 10ms: all 3 evicted
        assert_eq!(
            tracker.prune_expired_settled_by_policy(t0 + 10 + TERMINAL_FAILED_RETENTION_MS),
            3
        );
        assert_eq!(tracker.settled_count(), 0);
    }

    #[test]
    fn reconcile_outcome_transitions_and_invalid_transitions() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(8);

        // 1. Unknown -> StillUnknown -> ConfirmedNotApplied -> retry -> Succeeded
        let key = tracker
            .begin_scoped("r-1", OperationKind::ConnectorControl, b"sync", &scope, 100)
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("r-1", "eof".into(), 110)
            .unwrap();
        tracker
            .reconcile_outcome(
                "r-1",
                ReconciliationResult::StillUnknown {
                    reason: "502 on status check".into(),
                },
                120,
            )
            .unwrap();
        assert!(tracker.is_locked_unknown("r-1"));
        assert_eq!(
            tracker.get("r-1").unwrap().outcome,
            OperationOutcome::UnknownNeedsReconciliation {
                reason: "502 on status check".to_owned(),
                dispatched_at_ms: 100,
            }
        );

        tracker
            .reconcile_outcome(
                "r-1",
                ReconciliationResult::ConfirmedNotApplied {
                    reason: "not found on server".into(),
                },
                130,
            )
            .unwrap();
        let retry_key = tracker
            .begin_scoped("r-1", OperationKind::ConnectorControl, b"sync", &scope, 140)
            .unwrap();
        assert_eq!(retry_key, key);
        tracker.mark_succeeded("r-1", 150).unwrap();

        // Terminal -> invalid transitions rejected
        assert!(matches!(
            tracker.mark_succeeded("r-1", 160),
            Err(IdempotencyError::InvalidTransition { .. })
        ));
        assert!(matches!(
            tracker.reconcile_outcome(
                "r-1",
                ReconciliationResult::ConfirmedCancelled {
                    reason: "late".into()
                },
                170
            ),
            Err(IdempotencyError::InvalidTransition { .. })
        ));

        // 2. Unknown -> ConfirmedFailedDefinitive
        let _ = tracker
            .begin_scoped("r-2", OperationKind::BrowserTakeover, b"grab", &scope, 200)
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("r-2", "drop".into(), 210)
            .unwrap();
        tracker
            .reconcile_outcome(
                "r-2",
                ReconciliationResult::ConfirmedFailedDefinitive {
                    http_status: Some(409),
                    error_code: Some("LOCKED".into()),
                    reason: "already owned".into(),
                },
                220,
            )
            .unwrap();
        assert!(matches!(
            tracker.begin_scoped("r-2", OperationKind::BrowserTakeover, b"grab", &scope, 230),
            Err(IdempotencyError::FailedDefinitive { .. })
        ));

        // 3. Unknown -> ConfirmedCancelled
        let _ = tracker
            .begin_scoped("r-3", OperationKind::CampaignControl, b"start", &scope, 300)
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("r-3", "drop".into(), 310)
            .unwrap();
        tracker
            .reconcile_outcome(
                "r-3",
                ReconciliationResult::ConfirmedCancelled {
                    reason: "cancelled by admin".into(),
                },
                320,
            )
            .unwrap();
        assert!(matches!(
            tracker.begin_scoped("r-3", OperationKind::CampaignControl, b"start", &scope, 330),
            Err(IdempotencyError::Cancelled { .. })
        ));
    }

    #[test]
    fn ten_thousand_completed_ops_stay_strictly_bounded_and_never_evict_unresolved() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(9);
        let t0: u64 = 1_000_000;

        // Register 3 unresolved operations before the flood
        let _ = tracker
            .begin_scoped(
                "unres-pending",
                OperationKind::TaskControl,
                b"p",
                &scope,
                t0,
            )
            .unwrap();
        let _ = tracker
            .begin_scoped(
                "unres-unknown",
                OperationKind::ApprovalDecision,
                b"u",
                &scope,
                t0 + 1,
            )
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("unres-unknown", "timeout".into(), t0 + 2)
            .unwrap();
        let _ = tracker
            .begin_scoped(
                "unres-proto",
                OperationKind::MultimodalControl,
                b"m",
                &scope,
                t0 + 3,
            )
            .unwrap();
        tracker
            .mark_protocol_error_after_possible_commit(
                "unres-proto",
                201,
                "invalid json".into(),
                t0 + 4,
            )
            .unwrap();

        // Flood 10,500 completed operations (mix of chat and non-chat)
        for i in 0..10_500u64 {
            let id = format!("flood-{i:05}");
            let kind = if i % 5 == 0 {
                OperationKind::SendMessage
            } else {
                OperationKind::EventControl
            };
            let _ = tracker
                .begin_scoped(&id, kind, id.as_bytes(), &scope, t0 + 100 + i)
                .unwrap();
            tracker.mark_succeeded(&id, t0 + 100 + i).unwrap();
        }

        assert!(tracker.settled_count() <= MAX_SETTLED_ENTRIES);
        assert_eq!(tracker.settled_chat_index.len(), MAX_SETTLED_CHAT_ENTRIES);
        assert_eq!(
            tracker.settled_non_chat_index.len(),
            MAX_SETTLED_NON_CHAT_ENTRIES
        );
        assert_eq!(tracker.settled_count(), MAX_SETTLED_ENTRIES);
        assert_eq!(tracker.unresolved_count(), 3);
        assert_eq!(tracker.len(), MAX_SETTLED_ENTRIES + 3);

        // Every unresolved op MUST still be intact
        assert_eq!(
            tracker.get("unres-pending").unwrap().outcome,
            OperationOutcome::Pending
        );
        assert!(tracker.is_locked_unknown("unres-unknown"));
        assert!(tracker.is_protocol_error_locked("unres-proto"));
    }

    #[test]
    fn chat_30d_keys_preserved_under_heavy_non_chat_flood() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(10);
        let t0: u64 = 5_000_000;

        // 500 SendMessage keys (within MAX_SETTLED_CHAT_ENTRIES = 512)
        for i in 0..500u64 {
            let id = format!("chat-{i:03}");
            let _ = tracker
                .begin_scoped(
                    &id,
                    OperationKind::SendMessage,
                    id.as_bytes(),
                    &scope,
                    t0 + i,
                )
                .unwrap();
            tracker.mark_succeeded(&id, t0 + i).unwrap();
        }

        // Flood 10,000 non-chat workspace operations
        for i in 0..10_000u64 {
            let id = format!("nonchat-{i:05}");
            let _ = tracker
                .begin_scoped(
                    &id,
                    OperationKind::NotificationControl,
                    id.as_bytes(),
                    &scope,
                    t0 + 1_000 + i,
                )
                .unwrap();
            tracker.mark_succeeded(&id, t0 + 1_000 + i).unwrap();
        }

        // All 500 chat keys are completely untouched!
        assert_eq!(tracker.settled_chat_index.len(), 500);
        assert_eq!(
            tracker.settled_non_chat_index.len(),
            MAX_SETTLED_NON_CHAT_ENTRIES
        );
        for i in 0..500u64 {
            let id = format!("chat-{i:03}");
            assert!(
                tracker.get(&id).is_some(),
                "chat key {id} was evicted by non-chat flood"
            );
        }

        // Advance 25 hours: all non-chat expire, all 500 chat keys remain
        let t_25h = t0 + 25 * 60 * 60 * 1000;
        let evicted_non_chat = tracker.prune_expired_settled_by_policy(t_25h);
        assert_eq!(evicted_non_chat, MAX_SETTLED_NON_CHAT_ENTRIES);
        assert_eq!(tracker.settled_count(), 500);
        assert!(tracker.get("chat-000").is_some());
    }

    #[test]
    fn allocate_generation_stays_bounded_and_protects_unresolved_base_ids() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(11);
        let t0: u64 = 1_000;

        // Allocate generation for a base ID that has an unresolved op
        let g1 = tracker.allocate_generation("ws:protected", t0);
        assert_eq!(g1, 1);
        let _ = tracker
            .begin_scoped(
                "ws:protected:attempt=1",
                OperationKind::ArtifactControl,
                b"save",
                &scope,
                t0,
            )
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("ws:protected:attempt=1", "timeout".into(), t0 + 1)
            .unwrap();

        // Flood 4,000 other base IDs
        for i in 0..4_000u64 {
            let base = format!("ws:other:{i:05}");
            let g = tracker.allocate_generation(&base, t0 + 10 + i);
            assert!(g >= 1);
            assert!(g >= tracker.generation_floor().0);
        }

        assert_eq!(tracker.completed_gen_count(), MAX_COMPLETED_GEN_ENTRIES);
        assert!(tracker.generation_floor().0 >= 1);
        // Protected base ID MUST NOT have been evicted
        assert!(
            tracker
                .completed_generations_snapshot()
                .contains_key("ws:protected")
        );
        assert!(tracker.current_generation("ws:protected") >= 1);
    }

    #[test]
    fn unresolved_snapshots_and_reload_restore_downgrades_pending_to_unknown() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(12);

        let k_pend = tracker
            .begin_scoped(
                "s-pend",
                OperationKind::McpLifecycle,
                b"restart",
                &scope,
                100,
            )
            .unwrap();
        let k_unk = tracker
            .begin_scoped(
                "s-unk",
                OperationKind::IntelligenceControl,
                b"run",
                &scope,
                110,
            )
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("s-unk", "socket closed".into(), 120)
            .unwrap();
        let _ = tracker
            .begin_scoped(
                "s-proto",
                OperationKind::DevelopmentControl,
                b"build",
                &scope,
                130,
            )
            .unwrap();
        tracker
            .mark_protocol_error_after_possible_commit("s-proto", 200, "bad json".into(), 140)
            .unwrap();
        let _ = tracker
            .begin_scoped("s-done", OperationKind::SendMessage, b"ok", &scope, 150)
            .unwrap();
        tracker.mark_succeeded("s-done", 160).unwrap();

        let snaps = tracker.unresolved_snapshots();
        assert_eq!(snaps.len(), 3);
        assert!(snaps.iter().all(|s| s.logical_op_id != "s-done"));

        // Restore into fresh tracker after simulated reload
        let mut restored = IdempotencyTracker::default();
        let count = restored.restore_unresolved_snapshots(snaps, 500);
        assert_eq!(count, 3);
        assert_eq!(restored.unresolved_count(), 3);
        assert_eq!(restored.settled_count(), 0);

        // Previously Pending is now UnknownNeedsReconciliation and blocks blind retry
        assert!(restored.is_locked_unknown("s-pend"));
        assert_eq!(
            restored.begin_scoped(
                "s-pend",
                OperationKind::McpLifecycle,
                b"restart",
                &scope,
                510
            ),
            Err(IdempotencyError::LockedUnknown {
                logical_op_id: "s-pend".to_owned(),
                idempotency_key: k_pend,
            })
        );
        assert_eq!(restored.get("s-unk").unwrap().idempotency_key, k_unk);
        assert!(restored.is_protocol_error_locked("s-proto"));
    }

    #[test]
    fn purge_on_logout_clears_all_state() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(13);

        let _ = tracker.allocate_generation("base-1", 100);
        let _ = tracker
            .begin_scoped("p-1", OperationKind::SendMessage, b"hi", &scope, 100)
            .unwrap();
        tracker.mark_succeeded("p-1", 110).unwrap();
        let _ = tracker
            .begin_scoped("p-2", OperationKind::TaskControl, b"stop", &scope, 120)
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("p-2", "drop".into(), 130)
            .unwrap();

        assert_eq!(tracker.len(), 2);
        assert_eq!(tracker.settled_count(), 1);
        assert_eq!(tracker.unresolved_count(), 1);
        assert_eq!(tracker.completed_gen_count(), 1);

        tracker.purge();
        assert!(tracker.is_empty());
        assert_eq!(tracker.len(), 0);
        assert_eq!(tracker.settled_count(), 0);
        assert_eq!(tracker.unresolved_count(), 0);
        assert_eq!(tracker.completed_gen_count(), 0);
        assert!(tracker.unresolved_snapshots().is_empty());
    }

    #[test]
    fn scope_fingerprint_prevents_delimiter_collisions_and_all_kinds_have_valid_keys() {
        let s1 = SessionScopeKey {
            tenant_id: "a:b".to_owned(),
            account_id: "c".to_owned(),
            workspace_id: "w".to_owned(),
            session_epoch: 1,
            revocation_epoch: 0,
        };
        let s2 = SessionScopeKey {
            tenant_id: "a".to_owned(),
            account_id: "b:c".to_owned(),
            workspace_id: "w".to_owned(),
            session_epoch: 1,
            revocation_epoch: 0,
        };
        assert_ne!(s1.fingerprint(), s2.fingerprint());
        assert_eq!(s1.fingerprint().len(), 64);

        let mut tracker = IdempotencyTracker::default();
        let all_kinds = [
            OperationKind::SendMessage,
            OperationKind::ApprovalDecision,
            OperationKind::TaskControl,
            OperationKind::UploadInit,
            OperationKind::StudioLifecycle,
            OperationKind::TaskCreate,
            OperationKind::SkillLifecycle,
            OperationKind::McpLifecycle,
            OperationKind::DeviceControl,
            OperationKind::MemoryControl,
            OperationKind::CampaignControl,
            OperationKind::NotificationControl,
            OperationKind::EventControl,
            OperationKind::ArtifactControl,
            OperationKind::ConnectorControl,
            OperationKind::IntelligenceControl,
            OperationKind::DevelopmentControl,
            OperationKind::BrowserTakeover,
            OperationKind::MultimodalControl,
            OperationKind::CustomizationV2Capability,
            OperationKind::Custom("ext".to_owned()),
        ];

        for (idx, kind) in all_kinds.into_iter().enumerate() {
            let expected_prefix = format!("idem-{}-", kind.tag());
            let op_id = format!("kind-op-{idx}");
            let key = tracker
                .begin_scoped(&op_id, kind, b"payload", &s1, 1000 + idx as u64)
                .unwrap();
            assert!(
                key.starts_with(&expected_prefix),
                "key {key} missing prefix {expected_prefix}"
            );
            assert_eq!(key.len(), expected_prefix.len() + 32);
        }
    }

    #[test]
    fn completed_gen_retention_prunes_non_chat_at_24h_and_retains_chat_until_30d() {
        let mut tracker = IdempotencyTracker::default();
        let t0 = 1_000_000u64;
        assert_eq!(
            IdempotencyTracker::completed_gen_retention_ms("ws:action:foo"),
            DEFAULT_SUCCEEDED_RETENTION_MS
        );
        assert_eq!(
            IdempotencyTracker::completed_gen_retention_ms("web-msg-ch-1-abc"),
            CHAT_MESSAGE_SUCCEEDED_RETENTION_MS
        );

        assert_eq!(tracker.allocate_generation("ws:action:foo", t0), 1);
        assert_eq!(tracker.allocate_generation("web-msg-ch-1-abc", t0), 1);

        // At 24h - 1ms: neither pruned.
        assert_eq!(
            tracker.prune_expired_completed_generations(t0 + DEFAULT_SUCCEEDED_RETENTION_MS - 1),
            0
        );
        assert_eq!(tracker.current_generation("ws:action:foo"), 1);
        assert_eq!(tracker.current_generation("web-msg-ch-1-abc"), 1);

        // At 24h: non-chat pruned, chat retained.
        assert_eq!(
            tracker.prune_expired_completed_generations(t0 + DEFAULT_SUCCEEDED_RETENTION_MS),
            1
        );
        assert_eq!(tracker.current_generation("ws:action:foo"), 0);
        assert_eq!(tracker.current_generation("web-msg-ch-1-abc"), 1);

        // At 30d - 1ms: chat still retained.
        assert_eq!(
            tracker
                .prune_expired_completed_generations(t0 + CHAT_MESSAGE_SUCCEEDED_RETENTION_MS - 1),
            0
        );
        assert_eq!(tracker.current_generation("web-msg-ch-1-abc"), 1);

        // At 30d: chat pruned.
        assert_eq!(
            tracker.prune_expired_completed_generations(t0 + CHAT_MESSAGE_SUCCEEDED_RETENTION_MS),
            1
        );
        assert_eq!(tracker.current_generation("web-msg-ch-1-abc"), 0);
    }

    #[test]
    fn unresolved_ops_protect_completed_gen_during_prune_and_ensure_capacity_eviction() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(1);
        let t0 = 1_000u64;

        // Create an unresolved op at :attempt=1 and record completed_gen=1 at t0.
        assert_eq!(tracker.allocate_generation("ws:protected", t0), 1);
        let _ = tracker
            .begin_scoped(
                "ws:protected:attempt=1",
                OperationKind::TaskControl,
                b"payload",
                &scope,
                t0,
            )
            .unwrap();
        tracker
            .mark_unknown_needs_reconciliation("ws:protected:attempt=1", "timeout".into(), t0)
            .unwrap();

        // Even 60 days later, prune_expired_completed_generations MUST NOT prune ws:protected.
        assert_eq!(
            tracker
                .prune_expired_completed_generations(t0 + 2 * CHAT_MESSAGE_SUCCEEDED_RETENTION_MS),
            0
        );
        assert_eq!(tracker.current_generation("ws:protected"), 1);

        // Flood completed_gen past MAX_COMPLETED_GEN_ENTRIES via ensure_generation_at_least.
        for i in 0..(MAX_COMPLETED_GEN_ENTRIES + 25) {
            let base = format!("ws:flood:{i}");
            assert!(tracker.ensure_generation_at_least(&base, 1, t0 + 10 + i as u64));
        }
        assert_eq!(
            tracker.current_generation("ws:protected"),
            1,
            "ensure_generation_at_least capacity eviction must never evict unresolved base_id"
        );
    }

    #[test]
    fn restore_unresolved_snapshots_for_scope_isolates_accounts() {
        let mut tracker_a = IdempotencyTracker::default();
        let scope_a = SessionScopeKey {
            tenant_id: "tenant-1".to_owned(),
            account_id: "acct-a".to_owned(),
            workspace_id: "ws-1".to_owned(),
            session_epoch: 0,
            revocation_epoch: 0,
        };
        let scope_b = SessionScopeKey {
            tenant_id: "tenant-1".to_owned(),
            account_id: "acct-b".to_owned(),
            workspace_id: "ws-1".to_owned(),
            session_epoch: 0,
            revocation_epoch: 0,
        };

        let _ = tracker_a
            .begin_scoped(
                "ws:op-a:attempt=0",
                OperationKind::TaskControl,
                b"a",
                &scope_a,
                1_000,
            )
            .unwrap();
        tracker_a
            .mark_unknown_needs_reconciliation("ws:op-a:attempt=0", "drop".into(), 1_010)
            .unwrap();
        let snaps = tracker_a.unresolved_snapshots();
        assert_eq!(snaps.len(), 1);

        // Account B must restore 0 snapshots when filtering by scope_b.
        let mut tracker_b = IdempotencyTracker::default();
        let restored_b = tracker_b.restore_unresolved_snapshots_for_scope(
            snaps.clone(),
            Some(&scope_b.fingerprint()),
            2_000,
        );
        assert_eq!(restored_b, 0);
        assert_eq!(tracker_b.unresolved_count(), 0);

        // Account A re-login must restore its own snapshot.
        let mut tracker_a_relogin = IdempotencyTracker::default();
        let restored_a = tracker_a_relogin.restore_unresolved_snapshots_for_scope(
            snaps,
            Some(&scope_a.fingerprint()),
            2_000,
        );
        assert_eq!(restored_a, 1);
        assert_eq!(tracker_a_relogin.unresolved_count(), 1);
        assert!(tracker_a_relogin.is_locked_unknown("ws:op-a:attempt=0"));
    }

    #[test]
    fn r11_final_generation_floor_prevents_rollback_and_key_reuse_beyond_512_and_2048() {
        let mut tracker = IdempotencyTracker::default();
        let scope = test_scope(1);
        let t0 = 10_000_000u64;
        let mut seen_keys = BTreeSet::new();

        // Execute 2,100 distinct operations within retention TTL (exceeds both 512 and 2048).
        for i in 0..2_100u64 {
            let base = format!("ws:flood-op:{i:04}");
            let cur_gen = tracker.current_generation(&base);
            let op_id = format!("{base}:attempt={cur_gen}");
            let key = tracker
                .begin_scoped(
                    &op_id,
                    OperationKind::TaskControl,
                    b"same-payload",
                    &scope,
                    t0 + i,
                )
                .unwrap();
            assert!(seen_keys.insert(key), "idempotency key reused at op {i}");
            tracker.mark_succeeded(&op_id, t0 + i).unwrap();
            let allocated = tracker.allocate_generation(&base, t0 + i);
            assert!(allocated >= 1);
            assert!(tracker.completed_gen_count() <= MAX_COMPLETED_GEN_ENTRIES);
        }

        // Map stays strictly bounded at MAX_COMPLETED_GEN_ENTRIES (512) and floor > 0.
        assert_eq!(tracker.completed_gen_count(), MAX_COMPLETED_GEN_ENTRIES);
        let (floor, floor_ts) = tracker.generation_floor();
        assert!(
            floor >= 1,
            "generation_floor must advance on non-expired eviction"
        );
        assert!(floor_ts >= t0);

        // Re-executing the very first evicted base_id MUST NOT roll back to generation 0 or reuse key!
        let evicted_base = "ws:flood-op:0000";
        let next_gen = tracker.current_generation(evicted_base);
        assert!(
            next_gen >= floor,
            "evicted base must clamp to generation_floor ({floor}), got {next_gen}"
        );
        let op_retry = format!("{evicted_base}:attempt={next_gen}");
        let retry_key = tracker
            .begin_scoped(
                &op_retry,
                OperationKind::TaskControl,
                b"same-payload",
                &scope,
                t0 + 5_000,
            )
            .unwrap();
        assert!(
            seen_keys.insert(retry_key),
            "evicted base_id reused an earlier idempotency key!"
        );
    }

    #[test]
    fn r11_final_expired_prune_does_not_advance_generation_floor() {
        let mut tracker = IdempotencyTracker::default();
        let t0 = 1_000_000u64;
        for i in 0..10u64 {
            assert_eq!(tracker.allocate_generation(&format!("ws:exp:{i}"), t0), 1);
        }
        assert_eq!(tracker.generation_floor(), (0, 0));

        // Prune after 24h TTL: all 10 removed WITHOUT advancing generation_floor.
        let pruned =
            tracker.prune_expired_completed_generations(t0 + DEFAULT_SUCCEEDED_RETENTION_MS + 1);
        assert_eq!(pruned, 10);
        assert_eq!(tracker.completed_gen_count(), 0);
        assert_eq!(tracker.generation_floor(), (0, 0));
        assert_eq!(tracker.current_generation("ws:exp:0"), 0);
    }
}
