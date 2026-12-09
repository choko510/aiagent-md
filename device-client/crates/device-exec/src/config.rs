//! Configuration, safe resource bounds, and cooperative cancellation for `device-exec`.

use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

/// Default maximum in-memory workspace cache size (64 MiB).
pub const DEFAULT_MAX_CACHE_BYTES: usize = 64 * 1024 * 1024;
/// Hard ceiling for in-memory workspace cache size (256 MiB).
pub const HARD_MAX_CACHE_BYTES: usize = 256 * 1024 * 1024;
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
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NativeExecConfig {
    pub enabled: bool,
    pub cache_enabled: bool,
    pub max_cache_bytes: usize,
    pub max_concurrency: usize,
    pub default_timeout_ms: u64,
    pub max_output_bytes: usize,
}

impl Default for NativeExecConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            cache_enabled: true,
            max_cache_bytes: DEFAULT_MAX_CACHE_BYTES,
            max_concurrency: 4,
            default_timeout_ms: DEFAULT_TIMEOUT_MS,
            max_output_bytes: DEFAULT_NATIVE_OUTPUT_BYTES,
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

/// Cooperative cancellation handle shared across native operations, child processes, and batches.
#[derive(Clone, Debug, Default)]
pub struct CancelToken {
    cancelled: Arc<AtomicBool>,
    #[cfg(windows)]
    event: Option<Arc<crate::windows::runner::OwnedHandle>>,
}

impl CancelToken {
    pub fn new() -> Self {
        #[cfg(windows)]
        let event = crate::windows::runner::create_manual_reset_event()
            .ok()
            .map(Arc::new);
        Self {
            cancelled: Arc::new(AtomicBool::new(false)),
            #[cfg(windows)]
            event,
        }
    }

    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::Release);
        #[cfg(windows)]
        if let Some(ref ev) = self.event {
            crate::windows::runner::signal_event(ev);
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
    }

    pub fn flag_ref(&self) -> &AtomicBool {
        &self.cancelled
    }

    #[cfg(windows)]
    pub(crate) fn win32_event(&self) -> Option<&crate::windows::runner::OwnedHandle> {
        self.event.as_deref()
    }
}
