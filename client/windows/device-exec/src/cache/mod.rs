//! Trust-boundary-scoped in-memory workspace cache (Phase 3 + R2 hardening).
//!
//! Selectively adapted from `fastsh/src/workspace_cache.rs` (commit `ed05f34362725afe932bfbaa76f1fa270ec9512e`):
//! - 16-way sharded saturating CLOCK LRU (`ContentLru`) with 64 MiB default memory ceiling.
//! - Binary negative-cache (`is_binary_sample`) to avoid re-reading binary blobs.
//! - Zero global singleton: strictly partitioned by [`CacheScopeKey`] (`device_id`,
//!   `owner_user_id`, `tenant_id`, `workspace_id`, `workspace_root_identity`, `policy_generation`).
//! - Purely in-memory (no disk persistence of file contents or secrets).
//! - R2 hardening:
//!   - Monotonic `cache_epoch` preventing stale read re-insertion after concurrent invalidation.
//!   - Fail-closed bypass & eviction when a watcher fails, overflows, or stops.
//!   - Pre-read and post-read OS [`FileIdentity`] verification (`size`, `mtime_ns`, `dev`/`vol`, `ino`/`file_index`)
//!     anchored to open handles via [`WorkspacePathFence::open_file_in_workspace`].
//!   - Single-flight deduplication eliminating duplicate concurrent disk reads for the same file.

pub mod watcher;

use crate::config::DEFAULT_MAX_CACHE_BYTES;
use crate::encoding::is_binary_sample;
use crate::native::{FileContentProvider, NativeError};
use crate::security::{file_identity_from_file, FileIdentity, WorkspacePathFence};
use parking_lot::{Condvar, Mutex, RwLock};
use serde::{Deserialize, Serialize};
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, VecDeque};
use std::fs::File;
use std::hash::{Hash, Hasher};
use std::io::Read;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, OnceLock};
use watcher::{DirWatcher, WatchEvent};

const CACHE_SHARD_COUNT: usize = 16;
const MAX_SINGLE_CACHED_FILE_BYTES: usize = 512 * 1024;
const MAX_CLOCK_REF: u8 = 3;
const BINARY_SENTINEL_COST_BYTES: usize = 256;

static EMPTY_BYTES: OnceLock<Arc<Vec<u8>>> = OnceLock::new();

fn empty_bytes() -> Arc<Vec<u8>> {
    EMPTY_BYTES.get_or_init(|| Arc::new(Vec::new())).clone()
}

/// Trust-boundary partition key isolating cached data across devices, tenants, owners,
/// workspaces, canonical root identities, and policy/revocation generations.
#[derive(Clone, Debug, Hash, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheScopeKey {
    pub device_id: String,
    pub owner_user_id: String,
    pub tenant_id: String,
    pub workspace_id: String,
    pub workspace_root_identity: String,
    pub policy_generation: u64,
}

#[derive(Clone, Hash, PartialEq, Eq)]
struct EntryKey {
    scope: CacheScopeKey,
    path_key: String,
}

#[derive(Clone, Hash, PartialEq, Eq)]
struct InflightKey {
    entry: EntryKey,
    max_bytes: usize,
    identity: FileIdentity,
    cache_epoch: u64,
}

type BoundedReadResult = Result<(Arc<Vec<u8>>, bool), NativeError>;

struct InflightSlot {
    result: Mutex<Option<BoundedReadResult>>,
    cv: Condvar,
}

impl InflightSlot {
    fn new() -> Self {
        Self {
            result: Mutex::new(None),
            cv: Condvar::new(),
        }
    }

    fn complete(&self, res: Result<(Arc<Vec<u8>>, bool), NativeError>) {
        let mut guard = self.result.lock();
        *guard = Some(res);
        self.cv.notify_all();
    }

    fn wait_cancellable(
        &self,
        cancel: Option<&crate::config::CancelToken>,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        let mut guard = self.result.lock();
        while guard.is_none() {
            if let Some(c) = cancel {
                if c.is_cancelled() {
                    return Err(NativeError::Cancelled);
                }
                self.cv
                    .wait_for(&mut guard, std::time::Duration::from_millis(10));
            } else {
                self.cv.wait(&mut guard);
            }
        }
        guard.as_ref().expect("notified with result").clone()
    }
}

struct InflightGuard<'a> {
    table: &'a Mutex<HashMap<InflightKey, Arc<InflightSlot>>>,
    key: InflightKey,
    slot: Arc<InflightSlot>,
    completed: bool,
}

impl<'a> InflightGuard<'a> {
    fn finish(mut self, res: &Result<(Arc<Vec<u8>>, bool), NativeError>) {
        self.table.lock().remove(&self.key);
        self.slot.complete(res.clone());
        self.completed = true;
    }
}

impl Drop for InflightGuard<'_> {
    fn drop(&mut self) {
        if !self.completed {
            self.table.lock().remove(&self.key);
            self.slot.complete(Err(NativeError::Io(
                "SINGLE_FLIGHT_LEADER_ABORTED".to_owned(),
            )));
        }
    }
}

struct FileContentEntry {
    identity: FileIdentity,
    cache_epoch: u64,
    watcher_epoch: u64,
    gen_num: u64,
    is_binary: bool,
    ref_count: AtomicU8,
    bytes: Arc<Vec<u8>>,
}

fn entry_cost(e: &FileContentEntry) -> usize {
    if e.is_binary {
        BINARY_SENTINEL_COST_BYTES
    } else {
        e.bytes.len()
    }
}

struct ContentLru {
    map: HashMap<EntryKey, FileContentEntry>,
    order: VecDeque<(EntryKey, u64)>,
    next_gen: u64,
    total_bytes: usize,
    max_bytes: usize,
    max_entries: usize,
}

impl ContentLru {
    fn new(max_bytes: usize, max_entries: usize) -> Self {
        Self {
            map: HashMap::new(),
            order: VecDeque::new(),
            next_gen: 0,
            total_bytes: 0,
            max_bytes,
            max_entries,
        }
    }

    fn touch(entry: &FileContentEntry) {
        let cur = entry.ref_count.load(Ordering::Relaxed);
        if cur < MAX_CLOCK_REF {
            let _ = entry.ref_count.compare_exchange_weak(
                cur,
                cur + 1,
                Ordering::Relaxed,
                Ordering::Relaxed,
            );
        }
    }

    fn compact_if_needed(&mut self) {
        if self.order.len() > self.map.len().saturating_mul(2).saturating_add(128) {
            let map = &self.map;
            self.order
                .retain(|(k, g)| map.get(k).is_some_and(|e| e.gen_num == *g));
        }
    }

    fn remove(&mut self, key: &EntryKey) {
        if let Some(old) = self.map.remove(key) {
            self.total_bytes = self.total_bytes.saturating_sub(entry_cost(&old));
        }
    }

    fn insert(
        &mut self,
        key: EntryKey,
        identity: FileIdentity,
        cache_epoch: u64,
        watcher_epoch: u64,
        is_binary: bool,
        bytes: Arc<Vec<u8>>,
    ) {
        let cost = if is_binary {
            BINARY_SENTINEL_COST_BYTES
        } else {
            bytes.len()
        };
        if (!is_binary && cost > MAX_SINGLE_CACHED_FILE_BYTES) || cost > self.max_bytes {
            self.remove(&key);
            return;
        }
        if let Some(old) = self.map.remove(&key) {
            self.total_bytes = self.total_bytes.saturating_sub(entry_cost(&old));
        }

        // Saturating CLOCK eviction (ported from fastsh/src/workspace_cache.rs).
        let mut spins = 0usize;
        let max_spins = self
            .order
            .len()
            .saturating_mul(MAX_CLOCK_REF as usize + 1)
            .saturating_add(4);
        while self.total_bytes.saturating_add(cost) > self.max_bytes
            || (self.max_entries > 0 && self.map.len() >= self.max_entries)
        {
            if spins >= max_spins {
                break;
            }
            spins += 1;
            let Some((evict_key, evict_gen)) = self.order.pop_front() else {
                break;
            };
            let decision = match self.map.get_mut(&evict_key) {
                Some(e) if e.gen_num == evict_gen => {
                    let rc = e.ref_count.get_mut();
                    if *rc > 0 {
                        *rc -= 1;
                        1u8 // decay
                    } else {
                        2u8 // evict
                    }
                }
                _ => 0u8, // stale
            };
            match decision {
                1 => self.order.push_back((evict_key, evict_gen)),
                2 => {
                    if let Some(removed) = self.map.remove(&evict_key) {
                        self.total_bytes = self.total_bytes.saturating_sub(entry_cost(&removed));
                    }
                }
                _ => {}
            }
        }
        if self.total_bytes.saturating_add(cost) > self.max_bytes {
            return;
        }

        self.next_gen = self.next_gen.wrapping_add(1);
        let gen_num = self.next_gen;
        self.total_bytes = self.total_bytes.saturating_add(cost);
        self.order.push_back((key.clone(), gen_num));
        self.map.insert(
            key,
            FileContentEntry {
                identity,
                cache_epoch,
                watcher_epoch,
                gen_num,
                is_binary,
                ref_count: AtomicU8::new(0),
                bytes,
            },
        );
        self.compact_if_needed();
    }

    fn retain_scopes<F: Fn(&CacheScopeKey) -> bool>(&mut self, keep: F) {
        self.map.retain(|k, _| keep(&k.scope));
        self.total_bytes = self.map.values().map(entry_cost).sum();
        self.compact_if_needed();
    }

    fn clear(&mut self) {
        self.map.clear();
        self.order.clear();
        self.total_bytes = 0;
    }
}

#[repr(align(64))]
struct CacheShard {
    lru: RwLock<ContentLru>,
    hits: AtomicU64,
    misses: AtomicU64,
}

/// Snapshot of cache runtime statistics.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheStats {
    pub enabled: bool,
    pub entries: usize,
    pub total_bytes: usize,
    pub max_bytes: usize,
    pub hits: u64,
    pub misses: u64,
    pub invalidations: u64,
    pub single_flight_dedups: u64,
    pub stale_insert_rejections: u64,
}

/// Trust-boundary-scoped, 16-way sharded in-memory workspace cache.
pub struct ScopedWorkspaceCache {
    enabled: AtomicBool,
    max_bytes: usize,
    max_entries: usize,
    watch_filesystem: bool,
    shards: Vec<CacheShard>,
    watchers: RwLock<HashMap<CacheScopeKey, Arc<DirWatcher>>>,
    inflight: Mutex<HashMap<InflightKey, Arc<InflightSlot>>>,
    cache_epoch: AtomicU64,
    invalidations: AtomicU64,
    single_flight_dedups: AtomicU64,
    stale_insert_rejections: AtomicU64,
    #[cfg(test)]
    test_after_open_hook: Mutex<Option<Arc<dyn Fn() + Send + Sync>>>,
}

impl ScopedWorkspaceCache {
    pub fn new(enabled: bool, max_bytes: usize) -> Arc<Self> {
        Self::with_limits(
            enabled,
            max_bytes,
            crate::config::DEFAULT_MAX_CACHE_ENTRIES,
            true,
        )
    }

    pub fn with_limits(
        enabled: bool,
        max_bytes: usize,
        max_entries: usize,
        watch_filesystem: bool,
    ) -> Arc<Self> {
        let cap = if enabled {
            max_bytes.min(crate::config::HARD_MAX_CACHE_BYTES)
        } else {
            0
        };
        let entry_cap = if enabled {
            max_entries.clamp(1, crate::config::HARD_MAX_CACHE_ENTRIES)
        } else {
            0
        };
        let per_shard = (cap / CACHE_SHARD_COUNT).max(if cap > 0 { 4096 } else { 0 });
        let per_shard_entries = (entry_cap / CACHE_SHARD_COUNT).max(usize::from(entry_cap > 0));
        let mut shards = Vec::with_capacity(CACHE_SHARD_COUNT);
        for _ in 0..CACHE_SHARD_COUNT {
            shards.push(CacheShard {
                lru: RwLock::new(ContentLru::new(per_shard, per_shard_entries)),
                hits: AtomicU64::new(0),
                misses: AtomicU64::new(0),
            });
        }
        Arc::new(Self {
            enabled: AtomicBool::new(enabled && cap > 0 && entry_cap > 0),
            max_bytes: cap,
            max_entries: entry_cap,
            watch_filesystem,
            shards,
            watchers: RwLock::new(HashMap::new()),
            inflight: Mutex::new(HashMap::new()),
            cache_epoch: AtomicU64::new(1),
            invalidations: AtomicU64::new(0),
            single_flight_dedups: AtomicU64::new(0),
            stale_insert_rejections: AtomicU64::new(0),
            #[cfg(test)]
            test_after_open_hook: Mutex::new(None),
        })
    }

    pub fn default_64mib() -> Arc<Self> {
        Self::new(true, DEFAULT_MAX_CACHE_BYTES)
    }

    pub fn max_entries(&self) -> usize {
        self.max_entries
    }

    pub fn watch_filesystem(&self) -> bool {
        self.watch_filesystem
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled.load(Ordering::Acquire)
    }

    pub fn set_enabled(&self, val: bool) {
        let next = val && self.max_bytes > 0;
        self.enabled.store(next, Ordering::Release);
        if !next {
            self.invalidate_all();
        }
    }

    pub fn current_epoch(&self) -> u64 {
        self.cache_epoch.load(Ordering::Acquire)
    }

    fn shard_index(key: &EntryKey) -> usize {
        let mut h = DefaultHasher::new();
        key.hash(&mut h);
        (h.finish() as usize) % CACHE_SHARD_COUNT
    }

    fn normalize_path_key(path: &Path) -> String {
        let s = path.to_string_lossy();
        if cfg!(windows) {
            s.to_ascii_lowercase()
        } else {
            s.into_owned()
        }
    }

    /// Registers a directory watcher for `scope` at `root` (idempotent).
    pub fn ensure_watcher(self: &Arc<Self>, scope: &CacheScopeKey, root: &Path) -> Arc<DirWatcher> {
        if let Some(existing) = self.watchers.read().get(scope) {
            if existing.is_healthy_for_caching() {
                return Arc::clone(existing);
            }
        }
        let weak_cache = Arc::downgrade(self);
        let scope_clone = scope.clone();
        let watcher = Arc::new(DirWatcher::start(
            root.to_path_buf(),
            Arc::new(move |event| {
                if let Some(cache) = weak_cache.upgrade() {
                    match event {
                        WatchEvent::Changed => {
                            // Evict cached entries while keeping the active watcher alive.
                            cache.invalidate_scope_entries(&scope_clone);
                        }
                        WatchEvent::OverflowOrError => {
                            // Fail closed: evict entries and detach overflowed/errored watcher.
                            cache.invalidate_scope(&scope_clone);
                        }
                    }
                }
            }),
        ));
        let prev = self
            .watchers
            .write()
            .insert(scope.clone(), Arc::clone(&watcher));
        drop(prev);
        watcher
    }

    /// Invalidates cached shard entries for `scope` while keeping any active directory watcher attached.
    pub fn invalidate_scope_entries(&self, scope: &CacheScopeKey) {
        // Advance cache_epoch BEFORE evicting so any concurrent reader that began before this
        // invalidation will see an epoch mismatch and refuse to re-insert stale bytes.
        self.cache_epoch.fetch_add(1, Ordering::AcqRel);
        for shard in &self.shards {
            shard.lru.write().retain_scopes(|s| s != scope);
        }
        self.invalidations.fetch_add(1, Ordering::Relaxed);
    }

    /// Invalidates all entries for a single workspace scope (workspace switch, watcher overflow, mutation).
    pub fn invalidate_scope(&self, scope: &CacheScopeKey) {
        self.cache_epoch.fetch_add(1, Ordering::AcqRel);
        for shard in &self.shards {
            shard.lru.write().retain_scopes(|s| s != scope);
        }
        // Release write lock before dropping Arc<DirWatcher> so DirWatcher::drop never joins under lock.
        let removed = self.watchers.write().remove(scope);
        if let Some(w) = removed {
            w.force_invalidate();
            drop(w);
        }
        self.invalidations.fetch_add(1, Ordering::Relaxed);
    }

    /// Invalidates all entries belonging to a `(tenant_id, owner_user_id)` (logout / owner change).
    pub fn invalidate_owner(&self, tenant_id: &str, owner_user_id: &str) {
        self.cache_epoch.fetch_add(1, Ordering::AcqRel);
        for shard in &self.shards {
            shard
                .lru
                .write()
                .retain_scopes(|s| !(s.tenant_id == tenant_id && s.owner_user_id == owner_user_id));
        }
        let removed: Vec<Arc<DirWatcher>> = {
            let mut ws = self.watchers.write();
            let keys: Vec<CacheScopeKey> = ws
                .keys()
                .filter(|k| k.tenant_id == tenant_id && k.owner_user_id == owner_user_id)
                .cloned()
                .collect();
            keys.into_iter().filter_map(|k| ws.remove(&k)).collect()
        };
        for w in removed {
            w.force_invalidate();
            drop(w);
        }
        self.invalidations.fetch_add(1, Ordering::Relaxed);
    }

    /// Invalidates the entire cache (Local Stop, device revoke, or cache disable).
    pub fn invalidate_all(&self) {
        self.cache_epoch.fetch_add(1, Ordering::AcqRel);
        for shard in &self.shards {
            shard.lru.write().clear();
        }
        let removed: Vec<Arc<DirWatcher>> = {
            let mut ws = self.watchers.write();
            ws.drain().map(|(_, w)| w).collect()
        };
        for w in removed {
            w.force_invalidate();
            drop(w);
        }
        self.invalidations.fetch_add(1, Ordering::Relaxed);
    }

    pub fn stats(&self) -> CacheStats {
        let mut entries = 0usize;
        let mut total_bytes = 0usize;
        let mut hits = 0u64;
        let mut misses = 0u64;
        for shard in &self.shards {
            let guard = shard.lru.read();
            entries += guard.map.len();
            total_bytes += guard.total_bytes;
            hits += shard.hits.load(Ordering::Relaxed);
            misses += shard.misses.load(Ordering::Relaxed);
        }
        CacheStats {
            enabled: self.is_enabled(),
            entries,
            total_bytes,
            max_bytes: self.max_bytes,
            hits,
            misses,
            invalidations: self.invalidations.load(Ordering::Relaxed),
            single_flight_dedups: self.single_flight_dedups.load(Ordering::Relaxed),
            stale_insert_rejections: self.stale_insert_rejections.load(Ordering::Relaxed),
        }
    }

    /// Creates a [`ScopedCacheProvider`] bound to `scope` and `fence` for use with Phase 2 builtins.
    pub fn provider_for(
        self: &Arc<Self>,
        scope: CacheScopeKey,
        fence: WorkspacePathFence,
    ) -> ScopedCacheProvider {
        if self.is_enabled() && self.watch_filesystem {
            let _ = self.ensure_watcher(&scope, fence.root());
        }
        ScopedCacheProvider {
            cache: Arc::clone(self),
            scope,
            fence,
        }
    }
}

/// [`FileContentProvider`] backed by [`ScopedWorkspaceCache`] with handle-anchored TOCTOU fencing,
/// pre/post-read OS file identity verification, epoch-fenced insertion, fail-closed watcher checks,
/// and single-flight deduplication.
pub struct ScopedCacheProvider {
    cache: Arc<ScopedWorkspaceCache>,
    scope: CacheScopeKey,
    fence: WorkspacePathFence,
}

impl ScopedCacheProvider {
    fn watcher_snapshot(&self) -> Option<(u64, bool)> {
        self.cache
            .watchers
            .read()
            .get(&self.scope)
            .map(|w| (w.epoch(), w.is_healthy_for_caching()))
    }

    fn read_file_handle_bounded(
        file: &mut File,
        max_bytes: usize,
        path_display: &Path,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        let mut buf = Vec::new();
        let mut handle = file.take((max_bytes as u64).saturating_add(1));
        handle
            .read_to_end(&mut buf)
            .map_err(|e| NativeError::Io(format!("read {}: {e}", path_display.display())))?;
        let truncated = buf.len() > max_bytes;
        if truncated {
            buf.truncate(max_bytes);
        }
        Ok((Arc::new(buf), truncated))
    }
}

impl ScopedCacheProvider {
    fn read_file_bounded_inner(
        &self,
        verified_path: &Path,
        max_bytes: usize,
        cancel: Option<&crate::config::CancelToken>,
        allow_binary_sentinel: bool,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        if let Some(c) = cancel {
            if c.is_cancelled() {
                return Err(NativeError::Cancelled);
            }
        }
        // 1. Snapshot cache epoch + watcher health BEFORE opening the file.
        let epoch_before = self.cache.cache_epoch.load(Ordering::Acquire);
        let watcher_before = self.watcher_snapshot();
        let watcher_healthy_before = watcher_before.is_some_and(|(_, healthy)| healthy);
        let watcher_epoch_before = watcher_before.map(|(ep, _)| ep).unwrap_or(0);

        // 2. Always open via directory-handle-anchored fence (zero path-based TOCTOU).
        let (checked_path, mut file) = self.fence.open_file_in_workspace(verified_path)?;
        let identity_before = file_identity_from_file(&file)?;

        if !self.cache.is_enabled() || !watcher_healthy_before {
            return Self::read_file_handle_bounded(&mut file, max_bytes, &checked_path);
        }

        let entry_key = EntryKey {
            scope: self.scope.clone(),
            path_key: ScopedWorkspaceCache::normalize_path_key(&checked_path),
        };
        let shard = &self.cache.shards[ScopedWorkspaceCache::shard_index(&entry_key)];

        // 3. Fast read-lock probe verified against live open-handle FileIdentity + watcher epoch.
        {
            let guard = shard.lru.read();
            if let Some(entry) = guard.map.get(&entry_key) {
                if entry.identity == identity_before
                    && entry.watcher_epoch == watcher_epoch_before
                    && entry.cache_epoch <= epoch_before
                {
                    ContentLru::touch(entry);
                    shard.hits.fetch_add(1, Ordering::Relaxed);
                    if entry.is_binary {
                        if allow_binary_sentinel {
                            return Ok((Arc::new(vec![0u8]), false));
                        }
                        drop(guard);
                        return Self::read_file_handle_bounded(&mut file, max_bytes, &checked_path);
                    }
                    if entry.bytes.len() <= max_bytes {
                        return Ok((Arc::clone(&entry.bytes), false));
                    }
                    return Ok((Arc::new(entry.bytes[..max_bytes].to_vec()), true));
                }
            }
        }

        // 4. Single-flight deduplication scoped to (entry, max_bytes, FileIdentity, cache_epoch)
        //    so followers NEVER coalesce onto a leader reading a different file version or epoch.
        let inflight_key = InflightKey {
            entry: entry_key.clone(),
            max_bytes,
            identity: identity_before,
            cache_epoch: epoch_before,
        };
        let leader_guard = {
            let mut table = self.cache.inflight.lock();
            if let Some(existing) = table.get(&inflight_key).cloned() {
                drop(table);
                drop(file); // Release duplicate fd while waiting on single-flight leader.
                self.cache
                    .single_flight_dedups
                    .fetch_add(1, Ordering::Relaxed);
                return existing.wait_cancellable(cancel);
            }
            let slot = Arc::new(InflightSlot::new());
            table.insert(inflight_key.clone(), Arc::clone(&slot));
            InflightGuard {
                table: &self.cache.inflight,
                key: inflight_key,
                slot,
                completed: false,
            }
        };

        shard.misses.fetch_add(1, Ordering::Relaxed);

        #[cfg(test)]
        if let Some(hook) = self.cache.test_after_open_hook.lock().clone() {
            hook();
        }

        let read_res = Self::read_file_handle_bounded(&mut file, max_bytes, &checked_path);
        let Ok((bytes, truncated)) = read_res else {
            let err = read_res.unwrap_err();
            leader_guard.finish(&Err(err.clone()));
            return Err(err);
        };

        // 5. Post-read verification:
        //    (a) open handle identity unchanged during read (catches in-place modification)
        //    (b) live path identity unchanged (catches unlink+replace during read)
        //    (c) cache_epoch and watcher health/epoch unchanged (prevents stale re-insertion after invalidation)
        let identity_after_handle = file_identity_from_file(&file).ok();
        let identity_after_live = self
            .fence
            .open_file_in_workspace(verified_path)
            .ok()
            .and_then(|(_, f2)| file_identity_from_file(&f2).ok());
        let epoch_after = self.cache.cache_epoch.load(Ordering::Acquire);
        let watcher_after = self.watcher_snapshot();
        let watcher_still_valid =
            watcher_after == Some((watcher_epoch_before, true)) && watcher_healthy_before;

        let can_cache = !truncated
            && bytes.len() <= MAX_SINGLE_CACHED_FILE_BYTES
            && self.cache.is_enabled()
            && epoch_after == epoch_before
            && watcher_still_valid
            && identity_after_handle == Some(identity_before)
            && identity_after_live == Some(identity_before);

        if can_cache {
            let is_bin = is_binary_sample(&bytes);
            let stored = if is_bin {
                empty_bytes()
            } else {
                Arc::clone(&bytes)
            };
            let mut guard = shard.lru.write();
            // Final epoch check under shard write lock to close any race with invalidate_*.
            if self.cache.cache_epoch.load(Ordering::Acquire) == epoch_before
                && self.cache.is_enabled()
            {
                guard.insert(
                    entry_key,
                    identity_before,
                    epoch_before,
                    watcher_epoch_before,
                    is_bin,
                    stored,
                );
            } else {
                self.cache
                    .stale_insert_rejections
                    .fetch_add(1, Ordering::Relaxed);
            }
        } else if !truncated && bytes.len() <= MAX_SINGLE_CACHED_FILE_BYTES {
            self.cache
                .stale_insert_rejections
                .fetch_add(1, Ordering::Relaxed);
        }

        let result = Ok((bytes, truncated));
        leader_guard.finish(&result);
        result
    }
}

impl FileContentProvider for ScopedCacheProvider {
    fn read_file_bounded(
        &self,
        _fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        self.read_file_bounded_inner(verified_path, max_bytes, None, true)
    }

    fn read_file_bounded_cancellable(
        &self,
        _fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
        cancel: Option<&crate::config::CancelToken>,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        self.read_file_bounded_inner(verified_path, max_bytes, cancel, true)
    }

    fn read_file_bounded_raw_cancellable(
        &self,
        _fence: &WorkspacePathFence,
        verified_path: &Path,
        max_bytes: usize,
        cancel: Option<&crate::config::CancelToken>,
    ) -> Result<(Arc<Vec<u8>>, bool), NativeError> {
        self.read_file_bounded_inner(verified_path, max_bytes, cancel, false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::builtins::execute_native_operation;
    use crate::config::NativeExecConfig;
    use crate::native::{NativeOperation, NativeResult, ReadFileRequest};
    use std::fs;
    use std::sync::Barrier;
    use tempfile::tempdir;

    fn scope(tenant: &str, owner: &str, ws: &str, policy_gen: u64, root: &Path) -> CacheScopeKey {
        CacheScopeKey {
            device_id: "dev-1".into(),
            owner_user_id: owner.into(),
            tenant_id: tenant.into(),
            workspace_id: ws.into(),
            workspace_root_identity: root.display().to_string(),
            policy_generation: policy_gen,
        }
    }

    #[test]
    fn cache_hits_invalidate_on_edit_and_isolate_tenants_and_policy_generations() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let file = root.join("hello.txt");
        fs::write(&file, "version-1").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cfg = NativeExecConfig::enabled_default();
        let cache = ScopedWorkspaceCache::default_64mib();

        let s1 = scope("tenant-a", "user-1", "ws-1", 1, &root);
        let p1 = cache.provider_for(s1.clone(), fence.clone());

        // Cold miss
        let op = NativeOperation::ReadFile(ReadFileRequest {
            path: "hello.txt".into(),
            max_bytes: None,
            encoding: None,
        });
        let NativeResult::ReadFile(r1) =
            execute_native_operation(&cfg, &fence, &p1, &op, None).unwrap()
        else {
            panic!("expected ReadFile");
        };
        assert_eq!(r1.content, "version-1");
        assert_eq!(cache.stats().misses, 1);
        assert_eq!(cache.stats().hits, 0);

        // Warm hit
        let NativeResult::ReadFile(r2) =
            execute_native_operation(&cfg, &fence, &p1, &op, None).unwrap()
        else {
            panic!("expected ReadFile");
        };
        assert_eq!(r2.content, "version-1");
        assert_eq!(cache.stats().hits, 1);

        // Different tenant or policy_generation MUST miss (zero cross-tenant/policy bleed)
        let s_other_tenant = scope("tenant-b", "user-1", "ws-1", 1, &root);
        let p_other = cache.provider_for(s_other_tenant, fence.clone());
        let _ = execute_native_operation(&cfg, &fence, &p_other, &op, None).unwrap();
        assert_eq!(cache.stats().misses, 2);

        let s_new_policy = scope("tenant-a", "user-1", "ws-1", 2, &root);
        let p_new_policy = cache.provider_for(s_new_policy, fence.clone());
        let _ = execute_native_operation(&cfg, &fence, &p_new_policy, &op, None).unwrap();
        assert_eq!(cache.stats().misses, 3);

        // External edit invalidates stale bytes immediately
        fs::write(&file, "version-2-updated").unwrap();
        let NativeResult::ReadFile(r3) =
            execute_native_operation(&cfg, &fence, &p1, &op, None).unwrap()
        else {
            panic!("expected ReadFile");
        };
        assert_eq!(r3.content, "version-2-updated");

        // Local Stop / revoke clears all entries
        cache.invalidate_all();
        assert_eq!(cache.stats().entries, 0);
        assert_eq!(cache.stats().total_bytes, 0);
    }

    #[test]
    fn cache_respects_memory_cap_eviction_and_disable_flag() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let fence = WorkspacePathFence::new(&root).unwrap();
        // Tiny 16 KiB total cache (~4 KiB per shard min)
        let cache = ScopedWorkspaceCache::new(true, 16 * 1024);
        let s = scope("t", "u", "w", 1, &root);
        let prov = cache.provider_for(s, fence.clone());

        for i in 0..32 {
            let p = root.join(format!("f_{i}.txt"));
            fs::write(&p, vec![b'x'; 2048]).unwrap();
            let _ = prov.read_file_bounded(&fence, &p, 8192).unwrap();
        }
        let st = cache.stats();
        assert!(st.total_bytes <= 16 * 4096, "total_bytes bounded");

        // Disabling clears cache immediately and bypasses caching
        cache.set_enabled(false);
        assert!(!cache.is_enabled());
        assert_eq!(cache.stats().entries, 0);
        let p0 = root.join("f_0.txt");
        let _ = prov.read_file_bounded(&fence, &p0, 8192).unwrap();
        assert_eq!(cache.stats().entries, 0);
    }

    #[test]
    fn r2_prevents_stale_read_reinsertion_after_concurrent_invalidation() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let file = root.join("race.txt");
        fs::write(&file, "old-value").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cache = ScopedWorkspaceCache::default_64mib();
        let s = scope("t", "u", "w", 1, &root);
        let prov = cache.provider_for(s, fence.clone());

        // Simulate invalidation firing mid-read (after open, before insert).
        let cache_for_hook = Arc::clone(&cache);
        *cache.test_after_open_hook.lock() = Some(Arc::new(move || {
            cache_for_hook.invalidate_all();
        }));

        let (bytes, _) = prov.read_file_bounded(&fence, &file, 4096).unwrap();
        assert_eq!(&*bytes, b"old-value");
        assert_eq!(
            cache.stats().entries,
            0,
            "stale read after invalidation MUST NOT be inserted into cache"
        );
        assert_eq!(cache.stats().stale_insert_rejections, 1);
    }

    #[test]
    fn r2_rejects_caching_when_file_mutated_mid_read() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let file = root.join("mutated.txt");
        fs::write(&file, "initial").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cache = ScopedWorkspaceCache::default_64mib();
        let s = scope("t", "u", "w", 1, &root);
        let prov = cache.provider_for(s, fence.clone());

        let file_for_hook = file.clone();
        *cache.test_after_open_hook.lock() = Some(Arc::new(move || {
            let _ = fs::write(&file_for_hook, "modified-during-read-longer");
        }));

        let _ = prov.read_file_bounded(&fence, &file, 4096).unwrap();
        assert_eq!(
            cache.stats().entries,
            0,
            "mid-read file identity change MUST prevent caching"
        );
        assert_eq!(cache.stats().stale_insert_rejections, 1);
    }

    #[test]
    fn r2_single_flight_deduplicates_concurrent_misses() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let file = root.join("shared.txt");
        fs::write(&file, "hello-single-flight").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cache = ScopedWorkspaceCache::default_64mib();
        let s = scope("t", "u", "w", 1, &root);

        // Hold the leader briefly so all other threads coalesce onto its single-flight slot.
        *cache.test_after_open_hook.lock() = Some(Arc::new(|| {
            std::thread::sleep(std::time::Duration::from_millis(60));
        }));

        let n_threads = 6;
        let barrier = Arc::new(Barrier::new(n_threads));
        let mut handles = Vec::new();
        for _ in 0..n_threads {
            let cache_c = Arc::clone(&cache);
            let s_c = s.clone();
            let fence_c = fence.clone();
            let file_c = file.clone();
            let barrier_c = Arc::clone(&barrier);
            handles.push(std::thread::spawn(move || {
                let prov = cache_c.provider_for(s_c, fence_c.clone());
                barrier_c.wait();
                prov.read_file_bounded(&fence_c, &file_c, 4096).unwrap()
            }));
        }
        for h in handles {
            let (bytes, truncated) = h.join().unwrap();
            assert!(!truncated);
            assert_eq!(&*bytes, b"hello-single-flight");
        }
        let st = cache.stats();
        assert_eq!(st.misses, 1, "only 1 leader disk read should execute");
        assert_eq!(
            st.single_flight_dedups,
            (n_threads - 1) as u64,
            "remaining threads must coalesce onto single-flight"
        );
    }

    #[test]
    fn r2_watcher_failure_fails_closed() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let file = root.join("watch.txt");
        fs::write(&file, "v1").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cache = ScopedWorkspaceCache::default_64mib();
        let s = scope("t", "u", "w", 1, &root);
        let prov = cache.provider_for(s.clone(), fence.clone());

        let _ = prov.read_file_bounded(&fence, &file, 4096).unwrap();
        assert_eq!(cache.stats().entries, 1);

        // Simulate watcher failure/overflow
        if let Some(w) = cache.watchers.read().get(&s).cloned() {
            w.force_invalidate();
        }
        // Subsequent read MUST fail-closed (no hit, no re-insert while watcher is failed)
        let (bytes, _) = prov.read_file_bounded(&fence, &file, 4096).unwrap();
        assert_eq!(&*bytes, b"v1");
        assert_eq!(cache.stats().hits, 0);
    }
    #[test]
    fn r10_cache_preserves_raw_bytes_and_decodes_utf8_cp932_utf16_cleanly() {
        let tmp = tempfile::tempdir().unwrap();
        let utf8_file = tmp.path().join("utf8.txt");
        let cp932_file = tmp.path().join("cp932_hw.txt");
        let utf16_file = tmp.path().join("utf16le.txt");
        // "a日本語" -> [b'a', 0xE6, 0x97, 0xA5, ...]
        std::fs::write(&utf8_file, "a日本語").unwrap();
        // CP932 ASCII + half-width katakana 'ﾂ' (0xC2) + 'ﾃ' (0xC3)
        std::fs::write(&cp932_file, [b'a', b'b', b'c', 0xC2, 0xC3]).unwrap();
        // UTF-16LE with BOM: "あい" = FF FE 42 30 44 30
        std::fs::write(&utf16_file, [0xFF, 0xFE, 0x42, 0x30, 0x44, 0x30]).unwrap();

        let fence = WorkspacePathFence::new(tmp.path()).unwrap();
        let cache = ScopedWorkspaceCache::new(true, 4 * 1024 * 1024);
        let scope = CacheScopeKey {
            device_id: "dev-1".into(),
            owner_user_id: "u1".into(),
            tenant_id: "t1".into(),
            workspace_id: "w1".into(),
            workspace_root_identity: fence.root().to_string_lossy().into_owned(),
            policy_generation: 1,
        };
        let provider = cache.provider_for(scope, fence.clone());

        // Populate cache with full files.
        let (full, trunc_full) = provider.read_file_bounded(&fence, &utf8_file, 64).unwrap();
        assert!(!trunc_full);
        assert_eq!(full.as_slice(), "a日本語".as_bytes());
        let (full_sjis, _) = provider.read_file_bounded(&fence, &cp932_file, 64).unwrap();
        assert_eq!(full_sjis.as_slice(), &[b'a', b'b', b'c', 0xC2, 0xC3]);
        let (full_u16, _) = provider.read_file_bounded(&fence, &utf16_file, 64).unwrap();
        assert_eq!(full_u16.as_slice(), &[0xFF, 0xFE, 0x42, 0x30, 0x44, 0x30]);

        // Cache hit with cap=3 preserves exact 3 raw bytes; decode_bytes_truncated trims cleanly.
        let (cut_utf8, trunc_utf8) = provider.read_file_bounded(&fence, &utf8_file, 3).unwrap();
        assert!(trunc_utf8);
        assert_eq!(cut_utf8.as_slice(), &"a日本語".as_bytes()[..3]);
        let dec_utf8 = crate::encoding::decode_bytes_truncated(
            &cut_utf8,
            crate::encoding::EncodingMode::Auto,
            Some(encoding_rs::SHIFT_JIS),
            trunc_utf8,
        );
        assert_eq!(dec_utf8.text, "a");
        assert_eq!(dec_utf8.encoding_used, "utf-8");
        assert_eq!(dec_utf8.invalid_sequences, 0);

        // Cache hit with cap=4 on CP932 preserves 0xC2 ('ﾂ') without dropping it.
        let (cut_sjis, trunc_sjis) = provider.read_file_bounded(&fence, &cp932_file, 4).unwrap();
        assert!(trunc_sjis);
        assert_eq!(cut_sjis.as_slice(), &[b'a', b'b', b'c', 0xC2]);
        let dec_sjis = crate::encoding::decode_bytes_truncated(
            &cut_sjis,
            crate::encoding::EncodingMode::Auto,
            Some(encoding_rs::SHIFT_JIS),
            trunc_sjis,
        );
        assert_eq!(dec_sjis.text, "abcﾂ");
        assert_eq!(dec_sjis.encoding_used, "Shift_JIS");
        assert_eq!(dec_sjis.invalid_sequences, 0);

        // Cache hit with cap=4 on UTF-16LE with BOM preserves exact 4 bytes ("あ").
        let (cut_u16, trunc_u16) = provider.read_file_bounded(&fence, &utf16_file, 4).unwrap();
        assert!(trunc_u16);
        assert_eq!(cut_u16.as_slice(), &[0xFF, 0xFE, 0x42, 0x30]);
        let dec_u16 = crate::encoding::decode_bytes_truncated(
            &cut_u16,
            crate::encoding::EncodingMode::Auto,
            None,
            trunc_u16,
        );
        assert_eq!(dec_u16.text, "あ");
        assert!(dec_u16.had_bom);
        assert_eq!(dec_u16.invalid_sequences, 0);
    }
}
