//! Typed parallel batch execution engine with Tokio Semaphore concurrency control,
//! Kahn's cycle-checked DAG scheduling, mandatory per-item authorization (pre- and post-permit),
//! same-target serialization, stable result ordering, zero-orphan per-item timeout cancellation
//! (holding Semaphore permits until blocking worker exit), batch-wide output resource ceiling,
//! and immediate Local Stop / Revoke / Disconnect cancellation (Phase 4 + R3).
//!
//! Selectively adapted from `fastsh/src/shell/batch.rs` (commit `ed05f34362725afe932bfbaa76f1fa270ec9512e`).

use crate::builtins::execute_native_operation;
use crate::config::{CancelToken, NativeExecConfig};
use crate::native::{FileContentProvider, NativeError, NativeOperation, NativeResult};
use crate::security::WorkspacePathFence;
use parking_lot::Mutex;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Instant;
use tokio::sync::{Notify, Semaphore};

/// Maximum number of items permitted in a single batch request.
pub const MAX_BATCH_ITEMS: usize = 64;
/// Hard ceiling for aggregate output bytes accumulated across all items in a single batch (8 MiB).
pub const HARD_MAX_BATCH_OUTPUT_BYTES: usize = 8 * 1024 * 1024;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct BatchItem {
    pub id: String,
    pub operation: NativeOperation,
    #[serde(default)]
    pub after: Vec<String>,
    /// Optional serialization key: items sharing the same key execute strictly sequentially.
    #[serde(default)]
    pub target_lock_key: Option<String>,
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct BatchRequest {
    pub items: Vec<BatchItem>,
    #[serde(default)]
    pub max_concurrency: Option<usize>,
    #[serde(default)]
    pub fail_fast: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BatchStatus {
    Completed,
    PartialFailure,
    Cancelled,
    Failed,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum BatchItemOutcome {
    Completed { result: NativeResult },
    Denied { error: String },
    Failed { error: String },
    Skipped { reason: String },
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BatchItemResult {
    pub id: String,
    pub outcome: BatchItemOutcome,
    pub elapsed_ms: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BatchResponse {
    pub status: BatchStatus,
    pub total: usize,
    pub succeeded: usize,
    pub failed: usize,
    pub denied: usize,
    pub skipped: usize,
    pub cancelled: usize,
    pub total_elapsed_ms: u64,
    pub items: Vec<BatchItemResult>,
}

/// Conservative memory/payload byte estimate for a [`NativeResult`] used to enforce
/// the batch-wide aggregate resource ceiling.
fn estimate_result_bytes(res: &NativeResult) -> usize {
    match res {
        NativeResult::ReadFile(r) => r.content.len() + r.path.len() + 64,
        NativeResult::ReadFileRange(r) => r.content.len() + r.path.len() + 64,
        NativeResult::SearchText(r) => r
            .matches
            .iter()
            .map(|m| m.path.len() + m.line.len() + 24)
            .sum::<usize>()
            .saturating_add(64),
        NativeResult::FindFiles(r) => r
            .entries
            .iter()
            .map(|e| e.path.len() + 24)
            .sum::<usize>()
            .saturating_add(64),
        NativeResult::ListDirectory(r) => r
            .entries
            .iter()
            .map(|e| e.name.len() + e.path.len() + 32)
            .sum::<usize>()
            .saturating_add(64),
        NativeResult::FileMetadata(r) => r.path.len() + 64,
        NativeResult::CountLines(r) => r.path.len() + 64,
        NativeResult::DiskUsage(r) => r
            .entries
            .iter()
            .map(|e| e.path.len() + 24)
            .sum::<usize>()
            .saturating_add(64),
        NativeResult::SortLines(r) | NativeResult::UniqueLines(r) => r
            .lines
            .iter()
            .map(|l| l.len() + 8)
            .sum::<usize>()
            .saturating_add(r.path.len() + 64),
        NativeResult::CompareFiles(r) => r
            .changes
            .iter()
            .map(|c| match c {
                crate::native::DiffLine::Equal { line }
                | crate::native::DiffLine::Delete { line }
                | crate::native::DiffLine::Insert { line } => line.len() + 16,
            })
            .sum::<usize>()
            .saturating_add(r.left_path.len() + r.right_path.len() + 64),
    }
}

/// Validates item IDs (unique case-insensitively), dependency references, and DAG acyclicity via Kahn's algorithm.
pub fn validate_batch_dag(items: &[BatchItem]) -> Result<(), String> {
    if items.is_empty() {
        return Err("EMPTY_BATCH".to_owned());
    }
    if items.len() > MAX_BATCH_ITEMS {
        return Err(format!("BATCH_TOO_LARGE: max {MAX_BATCH_ITEMS}"));
    }

    let mut id_to_idx: HashMap<&str, usize> = HashMap::with_capacity(items.len());
    let mut id_lower: HashSet<String> = HashSet::with_capacity(items.len());
    for (i, item) in items.iter().enumerate() {
        if item.id.is_empty()
            || item.id.len() > 64
            || !item
                .id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
        {
            return Err(format!("INVALID_BATCH_ITEM_ID: {}", item.id));
        }
        if !id_lower.insert(item.id.to_ascii_lowercase()) {
            return Err(format!("DUPLICATE_BATCH_ITEM_ID: {}", item.id));
        }
        id_to_idx.insert(item.id.as_str(), i);
    }

    let n = items.len();
    let mut indeg = vec![0usize; n];
    let mut rev: Vec<Vec<usize>> = vec![Vec::new(); n];
    for (i, item) in items.iter().enumerate() {
        let mut seen = HashSet::new();
        for dep in &item.after {
            let Some(&d) = id_to_idx.get(dep.as_str()) else {
                return Err(format!("UNKNOWN_DEPENDENCY_ID: {dep}"));
            };
            if d == i {
                return Err(format!("SELF_DEPENDENCY_CYCLE: {dep}"));
            }
            if seen.insert(d) {
                indeg[i] += 1;
                rev[d].push(i);
            }
        }
    }

    let mut q: VecDeque<usize> = (0..n).filter(|&i| indeg[i] == 0).collect();
    let mut visited = 0usize;
    while let Some(u) = q.pop_front() {
        visited += 1;
        for &v in &rev[u] {
            indeg[v] -= 1;
            if indeg[v] == 0 {
                q.push_back(v);
            }
        }
    }
    if visited != n {
        return Err("BATCH_DEPENDENCY_CYCLE_DETECTED".to_owned());
    }
    Ok(())
}

/// Executes a typed batch concurrently on the active Tokio runtime with:
/// - `NativeExecConfig::enabled` fail-closed check
/// - Mandatory per-item authorization (`authorize_item`) before queueing AND after acquiring permits
/// - Semaphore-bounded concurrency (`1..=HARD_MAX_CONCURRENCY`) held until blocking worker exit
/// - Zero-orphan per-item timeout via hierarchical child `CancelToken` (awaited to exit, never detached)
/// - Kahn's DAG ordering + per-`target_lock_key` async mutex serialization
/// - Batch-wide aggregate output byte ceiling (`HARD_MAX_BATCH_OUTPUT_BYTES`)
/// - Immediate cooperative Local Stop / Revoke / Disconnect handling and stable result ordering
pub async fn execute_batch<A>(
    config: Arc<NativeExecConfig>,
    fence: Arc<WorkspacePathFence>,
    provider: Arc<dyn FileContentProvider>,
    request: BatchRequest,
    cancel: Option<CancelToken>,
    authorize_item: Arc<A>,
) -> Result<BatchResponse, NativeError>
where
    A: Fn(&BatchItem) -> Result<(), String> + Send + Sync + 'static,
{
    if !config.enabled {
        return Err(NativeError::Disabled);
    }
    validate_batch_dag(&request.items).map_err(NativeError::InvalidInput)?;

    let batch_start = Instant::now();
    let conc = request
        .max_concurrency
        .unwrap_or_else(|| config.effective_max_concurrency())
        .clamp(1, config.effective_max_concurrency());
    let batch_output_budget = config
        .effective_max_output_bytes()
        .saturating_mul(8)
        .min(HARD_MAX_BATCH_OUTPUT_BYTES);
    let batch_output_used = Arc::new(AtomicUsize::new(0));

    let n = request.items.len();
    let sem = Arc::new(Semaphore::new(conc));
    let notify = Arc::new(Notify::new());
    let fail_fast_triggered = Arc::new(AtomicBool::new(false));
    let fail_fast_notify = Arc::new(tokio::sync::Notify::new());
    let batch_cancel = match cancel {
        Some(parent) => parent.child(),
        None => CancelToken::new(),
    };
    let id_map: Arc<HashMap<String, usize>> = Arc::new(
        request
            .items
            .iter()
            .enumerate()
            .map(|(i, item)| (item.id.clone(), i))
            .collect(),
    );

    // Per-target async mutexes for serializing operations sharing `target_lock_key`.
    let mut target_locks_map: HashMap<String, Arc<tokio::sync::Mutex<()>>> = HashMap::new();
    for item in &request.items {
        if let Some(ref key) = item.target_lock_key {
            target_locks_map
                .entry(key.clone())
                .or_insert_with(|| Arc::new(tokio::sync::Mutex::new(())));
        }
    }
    let target_locks = Arc::new(target_locks_map);

    // Track per-index completion status: None = pending, Some(true) = succeeded, Some(false) = failed/denied/skipped/cancelled.
    let done_states: Arc<Mutex<Vec<Option<bool>>>> = Arc::new(Mutex::new(vec![None; n]));
    let results_slots: Arc<Mutex<Vec<Option<BatchItemResult>>>> =
        Arc::new(Mutex::new(vec![None; n]));

    let mut handles = Vec::with_capacity(n);
    for (idx, item) in request.items.into_iter().enumerate() {
        let config = Arc::clone(&config);
        let fence = Arc::clone(&fence);
        let provider = Arc::clone(&provider);
        let sem = Arc::clone(&sem);
        let notify = Arc::clone(&notify);
        let fail_fast_triggered = Arc::clone(&fail_fast_triggered);
        let fail_fast_notify = Arc::clone(&fail_fast_notify);
        let batch_output_used = Arc::clone(&batch_output_used);
        let id_map = Arc::clone(&id_map);
        let target_locks = Arc::clone(&target_locks);
        let done_states = Arc::clone(&done_states);
        let results_slots = Arc::clone(&results_slots);
        let authorize_item = Arc::clone(&authorize_item);
        let batch_cancel = batch_cancel.clone();
        let fail_fast = request.fail_fast;

        handles.push(tokio::spawn(async move {
            let item_start = Instant::now();
            let item_id = item.id.clone();

            // 1. Wait for DAG dependencies if any (wakes immediately on Local Stop / Revoke / Disconnect).
            let mut skip_reason: Option<String> = None;
            if !item.after.is_empty() {
                loop {
                    let notified = notify.notified();
                    tokio::pin!(notified);
                    notified.as_mut().enable();

                    if batch_cancel.is_cancelled() {
                        break;
                    }
                    if fail_fast && fail_fast_triggered.load(Ordering::Acquire) {
                        skip_reason = Some("FAIL_FAST_ABORTED".to_owned());
                        break;
                    }

                    let all_ready = {
                        let guard = done_states.lock();
                        let mut ready = true;
                        for dep in &item.after {
                            let d_idx = id_map[dep];
                            match guard[d_idx] {
                                None => ready = false,
                                Some(false) => {
                                    skip_reason = Some(format!("DEPENDENCY_FAILED: {dep}"));
                                    ready = true;
                                    break;
                                }
                                Some(true) => {}
                            }
                        }
                        ready
                    };
                    if all_ready || skip_reason.is_some() {
                        break;
                    }
                    tokio::select! {
                        _ = notified => {}
                        _ = batch_cancel.cancelled() => {
                            break;
                        }
                    }
                }
            }

            // 2. Check cancellation / fail-fast / skipped.
            let outcome = if batch_cancel.is_cancelled() {
                BatchItemOutcome::Cancelled
            } else if let Some(reason) = skip_reason {
                BatchItemOutcome::Skipped { reason }
            } else if fail_fast && fail_fast_triggered.load(Ordering::Acquire) {
                BatchItemOutcome::Skipped {
                    reason: "FAIL_FAST_ABORTED".to_owned(),
                }
            } else {
                // 3. Mandatory per-item authorization before acquiring execution resources.
                match authorize_item(&item) {
                    Err(reason) => {
                        if fail_fast {
                            fail_fast_triggered.store(true, Ordering::Release);
                            fail_fast_notify.notify_waiters();
                        }
                        BatchItemOutcome::Denied { error: reason }
                    }
                    Ok(()) => {
                        // 4. Acquire optional same-target lock (abortable on cancel or fail_fast).
                        let target_guard = match item.target_lock_key.as_ref() {
                            Some(k) => {
                                let lock = target_locks[k].clone();
                                tokio::select! {
                                    g = lock.lock_owned() => Some(g),
                                    _ = batch_cancel.cancelled() => None,
                                    _ = fail_fast_notify.notified(), if fail_fast => None,
                                }
                            }
                            None => None,
                        };
                        if item.target_lock_key.is_some() && target_guard.is_none() {
                            if fail_fast
                                && fail_fast_triggered.load(Ordering::Acquire)
                                && !batch_cancel.is_cancelled()
                            {
                                BatchItemOutcome::Skipped {
                                    reason: "FAIL_FAST_ABORTED".to_owned(),
                                }
                            } else {
                                BatchItemOutcome::Cancelled
                            }
                        } else {
                            // 5. Acquire concurrency semaphore (abortable on cancel or fail_fast).
                            let permit = tokio::select! {
                                p = sem.acquire_owned() => p.ok(),
                                _ = batch_cancel.cancelled() => None,
                                _ = fail_fast_notify.notified(), if fail_fast => None,
                            };
                            match permit {
                                None => {
                                    if fail_fast
                                        && fail_fast_triggered.load(Ordering::Acquire)
                                        && !batch_cancel.is_cancelled()
                                    {
                                        BatchItemOutcome::Skipped {
                                            reason: "FAIL_FAST_ABORTED".to_owned(),
                                        }
                                    } else {
                                        BatchItemOutcome::Cancelled
                                    }
                                }
                                Some(permit) => {
                                    // 6. Re-verify cancellation, fail_fast, and authorization AFTER acquiring permit
                                    //    so a mid-queue revoke/Local Stop/fail_fast is never bypassed.
                                    if batch_cancel.is_cancelled() {
                                        drop(permit);
                                        drop(target_guard);
                                        BatchItemOutcome::Cancelled
                                    } else if fail_fast
                                        && fail_fast_triggered.load(Ordering::Acquire)
                                    {
                                        drop(permit);
                                        drop(target_guard);
                                        BatchItemOutcome::Skipped {
                                            reason: "FAIL_FAST_ABORTED".to_owned(),
                                        }
                                    } else if let Err(reason) = authorize_item(&item) {
                                        drop(permit);
                                        drop(target_guard);
                                        if fail_fast {
                                            fail_fast_triggered.store(true, Ordering::Release);
                                            fail_fast_notify.notify_waiters();
                                        }
                                        BatchItemOutcome::Denied { error: reason }
                                    } else {
                                        let mut item_cfg = (*config).clone();
                                        if let Some(ms) = item.timeout_ms {
                                            item_cfg.default_timeout_ms =
                                                ms.min(config.default_timeout_ms);
                                        }
                                        let timeout_dur = item_cfg.effective_timeout();
                                        // Child token: cancelling it on item timeout aborts ONLY this item,
                                        // while cancelling `batch_cancel` aborts this item immediately too.
                                        let item_cancel = batch_cancel.child();
                                        let item_timed_out = Arc::new(AtomicBool::new(false));

                                        let timer_cancel = item_cancel.clone();
                                        let timer_flag = Arc::clone(&item_timed_out);
                                        let timer_handle = tokio::spawn(async move {
                                            tokio::select! {
                                                _ = tokio::time::sleep(timeout_dur) => {
                                                    timer_flag.store(true, Ordering::Release);
                                                    timer_cancel.cancel();
                                                }
                                                _ = timer_cancel.cancelled() => {}
                                            }
                                        });

                                        let op = item.operation;
                                        let cancel_bg = item_cancel.clone();
                                        // Move `permit` and `target_guard` INTO `spawn_blocking` so they are
                                        // strictly held until the blocking worker exits (zero permit leak,
                                        // zero orphaned task on timeout).
                                        let join_res = tokio::task::spawn_blocking(move || {
                                            let _permit_held = permit;
                                            let _target_held = target_guard;
                                            execute_native_operation(
                                                &item_cfg,
                                                &fence,
                                                provider.as_ref(),
                                                &op,
                                                Some(&cancel_bg),
                                            )
                                        })
                                        .await;

                                        item_cancel.cancel();
                                        timer_handle.abort();

                                        match join_res {
                                            Ok(Ok(res)) => {
                                                let est = estimate_result_bytes(&res);
                                                let reserved = loop {
                                                    let cur =
                                                        batch_output_used.load(Ordering::Acquire);
                                                    let next = cur.saturating_add(est);
                                                    if next > batch_output_budget {
                                                        break Err(cur);
                                                    }
                                                    if batch_output_used
                                                        .compare_exchange_weak(
                                                            cur,
                                                            next,
                                                            Ordering::AcqRel,
                                                            Ordering::Acquire,
                                                        )
                                                        .is_ok()
                                                    {
                                                        break Ok(next);
                                                    }
                                                };
                                                if reserved.is_err() {
                                                    if fail_fast {
                                                        fail_fast_triggered
                                                            .store(true, Ordering::Release);
                                                        fail_fast_notify.notify_waiters();
                                                    }
                                                    BatchItemOutcome::Failed {
                                                        error: "BATCH_OUTPUT_BUDGET_EXCEEDED"
                                                            .to_owned(),
                                                    }
                                                } else {
                                                    BatchItemOutcome::Completed { result: res }
                                                }
                                            }
                                            Ok(Err(NativeError::Cancelled)) => {
                                                if !batch_cancel.is_cancelled()
                                                    && item_timed_out.load(Ordering::Acquire)
                                                {
                                                    if fail_fast {
                                                        fail_fast_triggered
                                                            .store(true, Ordering::Release);
                                                        fail_fast_notify.notify_waiters();
                                                    }
                                                    BatchItemOutcome::Failed {
                                                        error: "EXECUTION_TIMEOUT".to_owned(),
                                                    }
                                                } else {
                                                    BatchItemOutcome::Cancelled
                                                }
                                            }
                                            Ok(Err(NativeError::Timeout)) => {
                                                if fail_fast {
                                                    fail_fast_triggered
                                                        .store(true, Ordering::Release);
                                                }
                                                BatchItemOutcome::Failed {
                                                    error: "EXECUTION_TIMEOUT".to_owned(),
                                                }
                                            }
                                            Ok(Err(err)) => {
                                                if fail_fast {
                                                    fail_fast_triggered
                                                        .store(true, Ordering::Release);
                                                }
                                                BatchItemOutcome::Failed {
                                                    error: err.to_string(),
                                                }
                                            }
                                            Err(join_err) => {
                                                if fail_fast {
                                                    fail_fast_triggered
                                                        .store(true, Ordering::Release);
                                                }
                                                BatchItemOutcome::Failed {
                                                    error: format!("TASK_PANIC: {join_err}"),
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            };

            let ok = matches!(outcome, BatchItemOutcome::Completed { .. });
            {
                let mut slots = results_slots.lock();
                slots[idx] = Some(BatchItemResult {
                    id: item_id,
                    outcome,
                    elapsed_ms: item_start.elapsed().as_millis() as u64,
                });
            }
            {
                let mut states = done_states.lock();
                states[idx] = Some(ok);
            }
            notify.notify_waiters();
        }));
    }

    for h in handles {
        let _ = h.await;
    }

    let items: Vec<BatchItemResult> = results_slots
        .lock()
        .drain(..)
        .enumerate()
        .map(|(i, slot)| {
            slot.unwrap_or_else(|| BatchItemResult {
                id: format!("item_{i}"),
                outcome: BatchItemOutcome::Cancelled,
                elapsed_ms: 0,
            })
        })
        .collect();

    let mut succeeded = 0usize;
    let mut failed = 0usize;
    let mut denied = 0usize;
    let mut skipped = 0usize;
    let mut cancelled_cnt = 0usize;
    for it in &items {
        match it.outcome {
            BatchItemOutcome::Completed { .. } => succeeded += 1,
            BatchItemOutcome::Denied { .. } => denied += 1,
            BatchItemOutcome::Failed { .. } => failed += 1,
            BatchItemOutcome::Skipped { .. } => skipped += 1,
            BatchItemOutcome::Cancelled => cancelled_cnt += 1,
        }
    }

    let status = if succeeded == n {
        BatchStatus::Completed
    } else if batch_cancel.is_cancelled() && succeeded == 0 {
        BatchStatus::Cancelled
    } else if succeeded > 0 {
        BatchStatus::PartialFailure
    } else {
        BatchStatus::Failed
    };

    Ok(BatchResponse {
        status,
        total: n,
        succeeded,
        failed,
        denied,
        skipped,
        cancelled: cancelled_cnt,
        total_elapsed_ms: batch_start.elapsed().as_millis() as u64,
        items,
    })
}

/// Synchronous wrapper for non-async callers (reuses active Tokio runtime or creates a scoped one).
pub fn execute_batch_blocking<A>(
    config: Arc<NativeExecConfig>,
    fence: Arc<WorkspacePathFence>,
    provider: Arc<dyn FileContentProvider>,
    request: BatchRequest,
    cancel: Option<CancelToken>,
    authorize_item: Arc<A>,
) -> Result<BatchResponse, NativeError>
where
    A: Fn(&BatchItem) -> Result<(), String> + Send + Sync + 'static,
{
    if let Ok(handle) = tokio::runtime::Handle::try_current() {
        return tokio::task::block_in_place(|| {
            handle.block_on(execute_batch(
                config,
                fence,
                provider,
                request,
                cancel,
                authorize_item,
            ))
        });
    }
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(config.effective_max_concurrency().min(4))
        .enable_time()
        .build()
        .map_err(|e| NativeError::Io(format!("tokio runtime init failed: {e}")))?;
    rt.block_on(execute_batch(
        config,
        fence,
        provider,
        request,
        cancel,
        authorize_item,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::native::{CountLinesRequest, DirectFsProvider, ReadFileRequest};
    use std::path::Path;
    use std::time::Duration;
    use tempfile::tempdir;

    #[tokio::test]
    async fn parallel_batch_preserves_order_enforces_per_item_auth_and_reports_partial_failure() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::write(root.join("a.txt"), "alpha\nbeta\n").unwrap();
        std::fs::write(root.join("b.txt"), "gamma\n").unwrap();

        let cfg = Arc::new(NativeExecConfig::enabled_default());
        let fence = Arc::new(WorkspacePathFence::new(&root).unwrap());
        let provider: Arc<dyn FileContentProvider> = Arc::new(DirectFsProvider);

        let req = BatchRequest {
            items: vec![
                BatchItem {
                    id: "first".into(),
                    operation: NativeOperation::ReadFile(ReadFileRequest {
                        path: "a.txt".into(),
                        max_bytes: None,
                        encoding: None,
                    }),
                    after: vec![],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "denied_item".into(),
                    operation: NativeOperation::ReadFile(ReadFileRequest {
                        path: "b.txt".into(),
                        max_bytes: None,
                        encoding: None,
                    }),
                    after: vec![],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "depends_on_denied".into(),
                    operation: NativeOperation::CountLines(CountLinesRequest {
                        path: "a.txt".into(),
                    }),
                    after: vec!["denied_item".into()],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "depends_on_first".into(),
                    operation: NativeOperation::CountLines(CountLinesRequest {
                        path: "a.txt".into(),
                    }),
                    after: vec!["first".into()],
                    target_lock_key: Some("a.txt".into()),
                    timeout_ms: None,
                },
            ],
            max_concurrency: Some(2),
            fail_fast: false,
        };

        let auth = Arc::new(|item: &BatchItem| {
            if item.id == "denied_item" {
                Err("ITEM_GRANT_DENIED".to_owned())
            } else {
                Ok(())
            }
        });

        let resp = execute_batch(cfg, fence, provider, req, None, auth)
            .await
            .unwrap();
        assert_eq!(resp.status, BatchStatus::PartialFailure);
        assert_eq!(resp.total, 4);
        assert_eq!(resp.succeeded, 2);
        assert_eq!(resp.denied, 1);
        assert_eq!(resp.skipped, 1);
        assert_eq!(
            resp.items.iter().map(|r| r.id.as_str()).collect::<Vec<_>>(),
            vec![
                "first",
                "denied_item",
                "depends_on_denied",
                "depends_on_first"
            ]
        );
        assert!(matches!(
            resp.items[1].outcome,
            BatchItemOutcome::Denied { .. }
        ));
        assert!(matches!(
            resp.items[2].outcome,
            BatchItemOutcome::Skipped { .. }
        ));
        assert!(matches!(
            resp.items[3].outcome,
            BatchItemOutcome::Completed { .. }
        ));
    }

    #[tokio::test]
    async fn rejects_dag_cycles_and_honors_local_stop_cancellation() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::write(root.join("a.txt"), "hello\n").unwrap();

        let cfg = Arc::new(NativeExecConfig::enabled_default());
        let fence = Arc::new(WorkspacePathFence::new(&root).unwrap());
        let provider: Arc<dyn FileContentProvider> = Arc::new(DirectFsProvider);
        let allow_all = Arc::new(|_: &BatchItem| Ok(()));

        // Cycle rejected
        let cyclic = BatchRequest {
            items: vec![
                BatchItem {
                    id: "x".into(),
                    operation: NativeOperation::CountLines(CountLinesRequest {
                        path: "a.txt".into(),
                    }),
                    after: vec!["y".into()],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "y".into(),
                    operation: NativeOperation::CountLines(CountLinesRequest {
                        path: "a.txt".into(),
                    }),
                    after: vec!["x".into()],
                    target_lock_key: None,
                    timeout_ms: None,
                },
            ],
            max_concurrency: None,
            fail_fast: false,
        };
        let err = execute_batch(
            Arc::clone(&cfg),
            Arc::clone(&fence),
            Arc::clone(&provider),
            cyclic,
            None,
            Arc::clone(&allow_all),
        )
        .await
        .unwrap_err();
        assert!(matches!(err, NativeError::InvalidInput(_)));

        // Pre-cancelled Local Stop token cancels all items
        let token = CancelToken::new();
        token.cancel();
        let req = BatchRequest {
            items: vec![BatchItem {
                id: "one".into(),
                operation: NativeOperation::CountLines(CountLinesRequest {
                    path: "a.txt".into(),
                }),
                after: vec![],
                target_lock_key: None,
                timeout_ms: None,
            }],
            max_concurrency: None,
            fail_fast: false,
        };
        let resp = execute_batch(cfg, fence, provider, req, Some(token), allow_all)
            .await
            .unwrap();
        assert_eq!(resp.status, BatchStatus::Cancelled);
        assert_eq!(resp.cancelled, 1);
    }

    struct SlowProvider {
        active: Arc<AtomicUsize>,
        max_observed: Arc<AtomicUsize>,
        delay: Duration,
    }

    impl FileContentProvider for SlowProvider {
        fn read_file_bounded(
            &self,
            fence: &WorkspacePathFence,
            verified_path: &Path,
            max_bytes: usize,
        ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
            let cur = self.active.fetch_add(1, Ordering::AcqRel) + 1;
            self.max_observed.fetch_max(cur, Ordering::AcqRel);
            std::thread::sleep(self.delay);
            let res = DirectFsProvider.read_file_bounded(fence, verified_path, max_bytes);
            self.active.fetch_sub(1, Ordering::AcqRel);
            res
        }
    }

    #[tokio::test]
    async fn r3_holds_semaphore_until_worker_exit_and_enforces_batch_budget() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::write(root.join("big.txt"), vec![b'A'; 4096]).unwrap();

        let active = Arc::new(AtomicUsize::new(0));
        let max_observed = Arc::new(AtomicUsize::new(0));
        let provider: Arc<dyn FileContentProvider> = Arc::new(SlowProvider {
            active: Arc::clone(&active),
            max_observed: Arc::clone(&max_observed),
            delay: Duration::from_millis(80),
        });

        let mut cfg = NativeExecConfig::enabled_default();
        cfg.max_concurrency = 1;
        cfg.max_output_bytes = 1024; // batch budget = 1024 * 8 = 8192 bytes
        let cfg = Arc::new(cfg);
        let fence = Arc::new(WorkspacePathFence::new(&root).unwrap());

        // 10 items * 1024 bytes > 8192 batch budget, concurrency strictly 1
        let items: Vec<BatchItem> = (0..10)
            .map(|i| BatchItem {
                id: format!("it_{i}"),
                operation: NativeOperation::ReadFile(ReadFileRequest {
                    path: "big.txt".into(),
                    max_bytes: Some(1024),
                    encoding: None,
                }),
                after: vec![],
                target_lock_key: None,
                timeout_ms: Some(150),
            })
            .collect();
        let req = BatchRequest {
            items,
            max_concurrency: Some(1),
            fail_fast: false,
        };

        let resp = execute_batch(
            cfg,
            fence,
            provider,
            req,
            None,
            Arc::new(|_: &BatchItem| Ok(())),
        )
        .await
        .unwrap();

        assert_eq!(
            active.load(Ordering::Acquire),
            0,
            "zero orphaned blocking workers may remain after execute_batch returns"
        );
        assert_eq!(
            max_observed.load(Ordering::Acquire),
            1,
            "Semaphore permit must be held until worker exits"
        );
        assert!(
            resp.items.iter().any(|r| matches!(
                &r.outcome,
                BatchItemOutcome::Failed { error } if error == "BATCH_OUTPUT_BUDGET_EXCEEDED"
            )),
            "aggregate batch output budget must be enforced"
        );
    }

    #[tokio::test]
    async fn r3_mid_execution_cancel_aborts_queued_items_immediately() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::write(root.join("a.txt"), "hello\n").unwrap();

        let provider: Arc<dyn FileContentProvider> = Arc::new(SlowProvider {
            active: Arc::new(AtomicUsize::new(0)),
            max_observed: Arc::new(AtomicUsize::new(0)),
            delay: Duration::from_millis(120),
        });
        let cfg = Arc::new(NativeExecConfig::enabled_default());
        let fence = Arc::new(WorkspacePathFence::new(&root).unwrap());
        let token = CancelToken::new();
        let trigger = token.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(40)).await;
            trigger.cancel();
        });

        let req = BatchRequest {
            items: vec![
                BatchItem {
                    id: "step1".into(),
                    operation: NativeOperation::ReadFile(ReadFileRequest {
                        path: "a.txt".into(),
                        max_bytes: None,
                        encoding: None,
                    }),
                    after: vec![],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "step2".into(),
                    operation: NativeOperation::ReadFile(ReadFileRequest {
                        path: "a.txt".into(),
                        max_bytes: None,
                        encoding: None,
                    }),
                    after: vec!["step1".into()],
                    target_lock_key: None,
                    timeout_ms: None,
                },
            ],
            max_concurrency: Some(1),
            fail_fast: false,
        };

        let resp = execute_batch(
            cfg,
            fence,
            provider,
            req,
            Some(token),
            Arc::new(|_: &BatchItem| Ok(())),
        )
        .await
        .unwrap();
        assert_eq!(resp.items[1].outcome, BatchItemOutcome::Cancelled);
    }
}
