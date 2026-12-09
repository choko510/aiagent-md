use client_theme::sha256::sha256_hex;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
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
    Custom(String),
}

impl OperationKind {
    #[must_use]
    fn tag(&self) -> &str {
        match self {
            Self::SendMessage => "msg",
            Self::ApprovalDecision => "apr",
            Self::TaskControl => "tsk",
            Self::UploadInit => "upl",
            Self::StudioLifecycle => "stu",
            Self::Custom(s) => s.as_str(),
        }
    }
}

/// Execution state of an idempotent logical operation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationOutcome {
    Pending,
    Succeeded,
    FailedRetryable {
        reason: String,
    },
    /// Outcome is unknown (e.g. network drop / timeout after dispatch).
    /// Blind re-execution is blocked until server reconciliation completes.
    UnknownNeedsReconciliation {
        reason: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TrackedOperation {
    pub logical_op_id: String,
    pub kind: OperationKind,
    pub idempotency_key: String,
    pub payload_sha256: String,
    pub outcome: OperationOutcome,
    pub created_at_ms: u64,
    pub updated_at_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IdempotencyError {
    LockedUnknown {
        logical_op_id: String,
        idempotency_key: String,
    },
    PayloadMismatch {
        logical_op_id: String,
    },
    AlreadySucceeded {
        logical_op_id: String,
    },
    NotFound(String),
}

impl fmt::Display for IdempotencyError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::LockedUnknown {
                logical_op_id,
                idempotency_key,
            } => write!(
                f,
                "operation '{logical_op_id}' (key '{idempotency_key}') is in UNKNOWN state; reconciliation required before retry"
            ),
            Self::PayloadMismatch { logical_op_id } => write!(
                f,
                "operation '{logical_op_id}' payload hash does not match previously registered payload"
            ),
            Self::AlreadySucceeded { logical_op_id } => {
                write!(f, "operation '{logical_op_id}' already succeeded")
            }
            Self::NotFound(id) => write!(f, "operation '{id}' not found"),
        }
    }
}

impl std::error::Error for IdempotencyError {}

/// Default retention window (24 hours) for `Succeeded` idempotency records before
/// TTL-based cleanup may evict them. `Pending`, `FailedRetryable`, and
/// `UnknownNeedsReconciliation` entries are never auto-evicted.
pub const DEFAULT_SUCCEEDED_RETENTION_MS: u64 = 24 * 60 * 60 * 1000;
/// Backend `ui_spaces_routes.py` retains `ui_channel_message` idempotency keys for 30 days.
pub const CHAT_MESSAGE_SUCCEEDED_RETENTION_MS: u64 = 30 * 24 * 60 * 60 * 1000;

/// Minimum interval between opportunistic TTL sweeps (5 minutes) to avoid per-op scans.
const TTL_SWEEP_INTERVAL_MS: u64 = 5 * 60 * 1000;

/// Issues and retains a stable `idempotency_key` per logical operation, and
/// blocks blind retries whenever an operation enters `UNKNOWN` status.
#[derive(Debug, Clone, Default)]
pub struct IdempotencyTracker {
    operations: BTreeMap<String, TrackedOperation>,
    last_ttl_sweep_ms: u64,
}

impl IdempotencyTracker {
    /// Registers a new logical operation or returns the existing stable key if retryable.
    ///
    /// Fails closed if the operation is locked in `UnknownNeedsReconciliation`, already
    /// succeeded, or if the caller attempts to reuse a logical ID with a different payload.
    pub fn begin_or_reuse(
        &mut self,
        logical_op_id: &str,
        kind: OperationKind,
        payload_bytes: &[u8],
        session_epoch: u64,
        now_ms: u64,
    ) -> Result<String, IdempotencyError> {
        let payload_sha256 = sha256_hex(payload_bytes);

        if let Some(existing) = self.operations.get_mut(logical_op_id) {
            if existing.kind != kind || existing.payload_sha256 != payload_sha256 {
                return Err(IdempotencyError::PayloadMismatch {
                    logical_op_id: logical_op_id.to_owned(),
                });
            }
            return match &existing.outcome {
                OperationOutcome::UnknownNeedsReconciliation { .. } => {
                    Err(IdempotencyError::LockedUnknown {
                        logical_op_id: logical_op_id.to_owned(),
                        idempotency_key: existing.idempotency_key.clone(),
                    })
                }
                OperationOutcome::Succeeded => Err(IdempotencyError::AlreadySucceeded {
                    logical_op_id: logical_op_id.to_owned(),
                }),
                OperationOutcome::Pending | OperationOutcome::FailedRetryable { .. } => {
                    existing.outcome = OperationOutcome::Pending;
                    existing.updated_at_ms = now_ms;
                    Ok(existing.idempotency_key.clone())
                }
            };
        }

        let key_material = format!(
            "v1:{}:{}:{}:{}",
            kind.tag(),
            session_epoch,
            logical_op_id,
            payload_sha256
        );
        let key_hash = sha256_hex(key_material.as_bytes());
        let idempotency_key = format!("idem-{}-{}", kind.tag(), &key_hash[..32]);

        let op = TrackedOperation {
            logical_op_id: logical_op_id.to_owned(),
            kind,
            idempotency_key: idempotency_key.clone(),
            payload_sha256,
            outcome: OperationOutcome::Pending,
            created_at_ms: now_ms,
            updated_at_ms: now_ms,
        };
        self.operations.insert(logical_op_id.to_owned(), op);
        self.maybe_sweep_expired_succeeded(now_ms);
        Ok(idempotency_key)
    }

    pub fn mark_succeeded(
        &mut self,
        logical_op_id: &str,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        op.outcome = OperationOutcome::Succeeded;
        op.updated_at_ms = now_ms;
        self.maybe_sweep_expired_succeeded(now_ms);
        Ok(())
    }

    pub fn mark_failed_retryable(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        op.outcome = OperationOutcome::FailedRetryable { reason };
        op.updated_at_ms = now_ms;
        Ok(())
    }

    /// Marks an operation as `UNKNOWN` (e.g. transport timeout/disconnect), locking out
    /// blind retries until [`Self::reconcile`] is called.
    pub fn mark_unknown(
        &mut self,
        logical_op_id: &str,
        reason: String,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        op.outcome = OperationOutcome::UnknownNeedsReconciliation { reason };
        op.updated_at_ms = now_ms;
        Ok(())
    }

    /// Resolves an `UNKNOWN` operation after querying authoritative server state.
    pub fn reconcile(
        &mut self,
        logical_op_id: &str,
        server_confirmed: bool,
        now_ms: u64,
    ) -> Result<(), IdempotencyError> {
        let op = self
            .operations
            .get_mut(logical_op_id)
            .ok_or_else(|| IdempotencyError::NotFound(logical_op_id.to_owned()))?;
        op.outcome = if server_confirmed {
            OperationOutcome::Succeeded
        } else {
            OperationOutcome::FailedRetryable {
                reason: "reconciled as not applied on server".to_owned(),
            }
        };
        op.updated_at_ms = now_ms;
        Ok(())
    }

    #[must_use]
    pub fn get(&self, logical_op_id: &str) -> Option<&TrackedOperation> {
        self.operations.get(logical_op_id)
    }

    #[must_use]
    pub fn is_locked_unknown(&self, logical_op_id: &str) -> bool {
        matches!(
            self.operations.get(logical_op_id).map(|o| &o.outcome),
            Some(OperationOutcome::UnknownNeedsReconciliation { .. })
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

    fn maybe_sweep_expired_succeeded(&mut self, now_ms: u64) {
        if now_ms < self.last_ttl_sweep_ms.saturating_add(TTL_SWEEP_INTERVAL_MS) {
            return;
        }
        self.last_ttl_sweep_ms = now_ms;
        self.prune_expired_succeeded_by_policy(now_ms);
    }

    /// Removes only `Succeeded` entries strictly older than their kind-specific backend TTL.
    pub fn prune_expired_succeeded_by_policy(&mut self, now_ms: u64) -> usize {
        let before = self.operations.len();
        self.operations.retain(|_, op| {
            if !matches!(op.outcome, OperationOutcome::Succeeded) {
                return true;
            }
            let max_age_ms = Self::succeeded_retention_ms(&op.kind);
            now_ms < op.updated_at_ms.saturating_add(max_age_ms)
        });
        before - self.operations.len()
    }

    /// Removes only `Succeeded` entries strictly older than `max_age_ms` relative to `now_ms`.
    ///
    /// `Pending`, `FailedRetryable`, and `UnknownNeedsReconciliation` entries are NEVER evicted,
    /// and recent `Succeeded` entries are never evicted solely due to entry count.
    pub fn prune_expired_succeeded(&mut self, now_ms: u64, max_age_ms: u64) -> usize {
        let before = self.operations.len();
        self.operations.retain(|_, op| {
            if !matches!(op.outcome, OperationOutcome::Succeeded) {
                return true;
            }
            now_ms < op.updated_at_ms.saturating_add(max_age_ms)
        });
        before - self.operations.len()
    }

    pub fn purge(&mut self) {
        self.operations.clear();
        self.last_ttl_sweep_ms = 0;
    }
}

#[cfg(test)]
mod r11_ttl_tests {
    use super::*;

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
    }
}
