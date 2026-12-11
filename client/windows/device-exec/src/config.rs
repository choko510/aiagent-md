//! Configuration, safe resource bounds, and hierarchical cooperative cancellation for `device-exec`.

use parking_lot::Mutex;
use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Weak};
use std::time::Duration;
use tokio::sync::Notify;

/// Default maximum in-memory workspace cache size (64 MiB).
pub const DEFAULT_MAX_CACHE_BYTES: usize = 64 * 1024 * 1024;
/// Hard ceiling for in-memory workspace cache size (256 MiB).
pub const HARD_MAX_CACHE_BYTES: usize = 256 * 1024 * 1024;
/// Default maximum cached entries across all shards.
pub const DEFAULT_MAX_CACHE_ENTRIES: usize = 1024;
/// Hard ceiling for maximum cached entries across all shards.
pub const HARD_MAX_CACHE_ENTRIES: usize = 16_384;
/// Default maximum stdout/stderr bytes captured per external process stream (64 KiB).
pub const DEFAULT_PROCESS_OUTPUT_BYTES: usize = 64 * 1024;
/// Default maximum bytes returned by a single typed native read operation (256 KiB).
pub const DEFAULT_NATIVE_OUTPUT_BYTES: usize = 256 * 1024;
/// Hard ceiling for any single native operation output (4 MiB).
pub const HARD_MAX_OUTPUT_BYTES: usize = 4 * 1024 * 1024;
/// Default execution timeout (30 seconds).
pub const DEFAULT_TIMEOUT_MS: u64 = 30_000;
/// Hard ceiling for maximum parallel batch concurrency.
pub const HARD_MAX_CONCURRENCY: usize = 16;

/// Configuration for the native device execution engine.
/// Defaults to `enabled: false` (fail-closed) so no new execution surface is active by default.
fn default_max_cache_entries() -> usize {
    DEFAULT_MAX_CACHE_ENTRIES
}

fn default_watch_filesystem() -> bool {
    true
}

fn default_encoding_mode() -> String {
    "auto".to_owned()
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NativeExecConfig {
    pub enabled: bool,
    pub cache_enabled: bool,
    pub max_cache_bytes: usize,
    #[serde(default = "default_max_cache_entries")]
    pub max_cache_entries: usize,
    #[serde(default = "default_watch_filesystem")]
    pub watch_filesystem: bool,
    pub max_concurrency: usize,
    pub default_timeout_ms: u64,
    pub max_output_bytes: usize,
    #[serde(default = "default_encoding_mode")]
    pub encoding_mode: String,
}

impl Default for NativeExecConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            cache_enabled: true,
            max_cache_bytes: DEFAULT_MAX_CACHE_BYTES,
            max_cache_entries: DEFAULT_MAX_CACHE_ENTRIES,
            watch_filesystem: true,
            max_concurrency: 4,
            default_timeout_ms: DEFAULT_TIMEOUT_MS,
            max_output_bytes: DEFAULT_NATIVE_OUTPUT_BYTES,
            encoding_mode: default_encoding_mode(),
        }
    }
}

impl NativeExecConfig {
    pub fn disabled() -> Self {
        Self::default()
    }

    pub fn enabled_default() -> Self {
        Self {
            enabled: true,
            ..Self::default()
        }
    }

    pub fn effective_max_cache_bytes(&self) -> usize {
        if !self.cache_enabled {
            return 0;
        }
        self.max_cache_bytes.min(HARD_MAX_CACHE_BYTES)
    }

    pub fn effective_max_cache_entries(&self) -> usize {
        if !self.cache_enabled {
            return 0;
        }
        self.max_cache_entries.clamp(1, HARD_MAX_CACHE_ENTRIES)
    }

    pub fn effective_max_concurrency(&self) -> usize {
        self.max_concurrency.clamp(1, HARD_MAX_CONCURRENCY)
    }

    pub fn effective_timeout(&self) -> Duration {
        Duration::from_millis(self.default_timeout_ms.clamp(100, 300_000))
    }

    pub fn effective_max_output_bytes(&self) -> usize {
        self.max_output_bytes.clamp(1024, HARD_MAX_OUTPUT_BYTES)
    }
}

#[derive(Debug)]
struct CancelState {
    cancelled: AtomicBool,
    notify: Notify,
    children: Mutex<Vec<Weak<CancelState>>>,
    #[cfg(windows)]
    event: Option<Arc<crate::windows::runner::OwnedHandle>>,
}

impl CancelState {
    fn new() -> Arc<Self> {
        #[cfg(windows)]
        let event = crate::windows::runner::create_manual_reset_event()
            .ok()
            .map(Arc::new);
        Arc::new(Self {
            cancelled: AtomicBool::new(false),
            notify: Notify::new(),
            children: Mutex::new(Vec::new()),
            #[cfg(windows)]
            event,
        })
    }

    fn cancel_tree(&self) {
        let was_cancelled = self.cancelled.swap(true, Ordering::AcqRel);
        #[cfg(windows)]
        if let Some(ref ev) = self.event {
            crate::windows::runner::signal_event(ev);
        }
        self.notify.notify_waiters();
        if !was_cancelled {
            let live_children: Vec<Arc<CancelState>> = {
                let mut guard = self.children.lock();
                guard.retain(|w| w.strong_count() > 0);
                guard.iter().filter_map(Weak::upgrade).collect()
            };
            for child in live_children {
                child.cancel_tree();
            }
        }
    }
}

/// Hierarchical cooperative cancellation handle shared across native operations, child processes,
/// and batches. Cancelling a parent (e.g. Local Stop / Revoke / Disconnect) immediately cancels
/// all active child tokens (and signals their Win32 events + async waiters); cancelling a child
/// token (e.g. per-item timeout) affects only that child.
#[derive(Clone, Debug)]
pub struct CancelToken {
    state: Arc<CancelState>,
}

impl Default for CancelToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancelToken {
    pub fn new() -> Self {
        Self {
            state: CancelState::new(),
        }
    }

    /// Creates a child [`CancelToken`] linked to `self`.
    pub fn child(&self) -> Self {
        let child_state = CancelState::new();
        {
            let mut guard = self.state.children.lock();
            guard.retain(|w| w.strong_count() > 0);
            guard.push(Arc::downgrade(&child_state));
        }
        if self.is_cancelled() {
            child_state.cancel_tree();
        }
        Self { state: child_state }
    }

    pub fn cancel(&self) {
        self.state.cancel_tree();
    }

    pub fn is_cancelled(&self) -> bool {
        self.state.cancelled.load(Ordering::Acquire)
    }

    /// Asynchronously waits until this token (or any ancestor) is cancelled.
    pub async fn cancelled(&self) {
        loop {
            let notified = self.state.notify.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if self.is_cancelled() {
                return;
            }
            notified.await;
        }
    }

    pub fn flag_ref(&self) -> &AtomicBool {
        &self.state.cancelled
    }

    #[cfg(windows)]
    pub(crate) fn win32_event(&self) -> Option<&crate::windows::runner::OwnedHandle> {
        self.state.event.as_deref()
    }
}
