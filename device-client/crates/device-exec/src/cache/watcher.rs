//! Platform directory change watcher for `ScopedWorkspaceCache`.
//!
//! On Windows, uses `ReadDirectoryChangesW` with overlapped I/O and a RAII stop guard
//! (selectively adapted from `fastsh/src/workspace_cache.rs`, commit `ed05f34362725afe932bfbaa76f1fa270ec9512e`).
//! On notification overflow (`ERROR_NOTIFY_ENUM_DIR`), startup failure, or any watcher error/stop,
//! fails closed by marking `active = false`, `failed = true`, advancing `epoch`, and invoking
//! the invalidation callback so no stale entries remain or can be re-inserted.
//!
//! On non-Windows platforms, provides a lightweight epoch handle paired with live handle-anchored
//! [`FileIdentity`](crate::security::FileIdentity) `(size, mtime_ns, dev, ino)` verification on every lookup.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

/// Callback invoked on file change, watcher overflow, or watcher abnormal termination.
pub type InvalidateCallback = Arc<dyn Fn(WatchEvent) + Send + Sync>;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WatchEvent {
    Changed,
    OverflowOrError,
}

/// Active directory watcher handle with RAII cleanup on drop.
pub struct DirWatcher {
    root: PathBuf,
    active: Arc<AtomicBool>,
    failed: Arc<AtomicBool>,
    epoch: Arc<AtomicU64>,
    #[cfg(windows)]
    stop_flag: Arc<AtomicBool>,
    #[cfg(windows)]
    stop_event: Arc<crate::windows::runner::OwnedHandle>,
    #[cfg(windows)]
    thread: parking_lot::Mutex<Option<std::thread::JoinHandle<()>>>,
}

impl DirWatcher {
    pub fn start(root: PathBuf, on_event: InvalidateCallback) -> Self {
        #[cfg(windows)]
        {
            win32_watcher::start_win32(root, on_event)
        }
        #[cfg(not(windows))]
        {
            let _ = on_event;
            Self {
                root,
                active: Arc::new(AtomicBool::new(false)),
                failed: Arc::new(AtomicBool::new(false)),
                epoch: Arc::new(AtomicU64::new(1)),
            }
        }
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn is_active(&self) -> bool {
        self.active.load(Ordering::Acquire)
    }

    /// Returns `true` if the watcher failed to start, overflowed, or stopped abnormally.
    pub fn is_failed(&self) -> bool {
        self.failed.load(Ordering::Acquire)
    }

    /// Returns `true` if cache lookups/inserts may rely on this watcher's health.
    /// On Windows, the OS watcher MUST be active and non-failed.
    /// On non-Windows (stat-validated mode), it is healthy unless explicitly marked failed.
    pub fn is_healthy_for_caching(&self) -> bool {
        #[cfg(windows)]
        {
            !self.is_failed() && self.is_active()
        }
        #[cfg(not(windows))]
        {
            !self.is_failed()
        }
    }

    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// Forces fail-closed invalidation (e.g. on Local Stop, revocation, or overflow recovery).
    pub fn force_invalidate(&self) {
        self.active.store(false, Ordering::Release);
        self.failed.store(true, Ordering::Release);
        self.epoch.fetch_add(1, Ordering::AcqRel);
    }
}

#[cfg(windows)]
impl Drop for DirWatcher {
    fn drop(&mut self) {
        self.stop_flag.store(true, Ordering::Release);
        self.active.store(false, Ordering::Release);
        crate::windows::runner::signal_event(&self.stop_event);
        if let Some(handle) = self.thread.lock().take() {
            // Never self-join if the watcher thread drops the last Arc<DirWatcher>.
            if handle.thread().id() != std::thread::current().id() {
                let _ = handle.join();
            }
        }
    }
}

#[cfg(windows)]
mod win32_watcher {
    use super::*;
    use crate::windows::runner::{create_manual_reset_event, OwnedHandle};
    use std::ffi::c_void;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr::null_mut;
    use windows_sys::Win32::Foundation::{
        GetLastError, ERROR_IO_INCOMPLETE, ERROR_IO_PENDING, INVALID_HANDLE_VALUE, WAIT_OBJECT_0,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, ReadDirectoryChangesW, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OVERLAPPED,
        FILE_LIST_DIRECTORY, FILE_NOTIFY_CHANGE_DIR_NAME, FILE_NOTIFY_CHANGE_FILE_NAME,
        FILE_NOTIFY_CHANGE_LAST_WRITE, FILE_NOTIFY_CHANGE_SIZE, FILE_SHARE_DELETE, FILE_SHARE_READ,
        FILE_SHARE_WRITE, OPEN_EXISTING,
    };
    use windows_sys::Win32::System::Threading::{ResetEvent, WaitForMultipleObjects, INFINITE};
    use windows_sys::Win32::System::IO::{CancelIoEx, GetOverlappedResult, OVERLAPPED};

    pub(super) fn start_win32(root: PathBuf, on_event: InvalidateCallback) -> DirWatcher {
        let active = Arc::new(AtomicBool::new(false));
        let failed = Arc::new(AtomicBool::new(false));
        let epoch = Arc::new(AtomicU64::new(1));
        let stop_flag = Arc::new(AtomicBool::new(false));
        let Ok(stop_ev) = create_manual_reset_event() else {
            failed.store(true, Ordering::Release);
            on_event(WatchEvent::OverflowOrError);
            return DirWatcher {
                root,
                active,
                failed,
                epoch,
                stop_flag,
                stop_event: Arc::new(OwnedHandle(null_mut())),
                thread: parking_lot::Mutex::new(None),
            };
        };
        let stop_event = Arc::new(stop_ev);

        let wide_root: Vec<u16> = root
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let dir_raw = unsafe {
            CreateFileW(
                wide_root.as_ptr(),
                FILE_LIST_DIRECTORY,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
                null_mut(),
            )
        };
        if dir_raw == INVALID_HANDLE_VALUE || dir_raw.is_null() {
            failed.store(true, Ordering::Release);
            on_event(WatchEvent::OverflowOrError);
            return DirWatcher {
                root,
                active,
                failed,
                epoch,
                stop_flag,
                stop_event,
                thread: parking_lot::Mutex::new(None),
            };
        }
        let dir_handle = OwnedHandle(dir_raw);

        let active_bg = Arc::clone(&active);
        let failed_bg = Arc::clone(&failed);
        let epoch_bg = Arc::clone(&epoch);
        let stop_flag_bg = Arc::clone(&stop_flag);
        let stop_ev_bg = Arc::clone(&stop_event);
        let on_event_bg = Arc::clone(&on_event);

        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<bool>(1);
        let join = std::thread::Builder::new()
            .name("device-exec-dir-watcher".to_owned())
            .spawn(move || {
                let on_event = on_event_bg;
                let mut signaled_ready = false;
                let Ok(io_evt) = create_manual_reset_event() else {
                    active_bg.store(false, Ordering::Release);
                    failed_bg.store(true, Ordering::Release);
                    epoch_bg.fetch_add(1, Ordering::AcqRel);
                    let _ = ready_tx.send(false);
                    on_event(WatchEvent::OverflowOrError);
                    return;
                };
                // ReadDirectoryChangesW requires a DWORD-aligned buffer.
                let mut buf = vec![0u32; 16 * 1024];
                let buf_byte_len = (buf.len() * std::mem::size_of::<u32>()) as u32;
                let notify_filter = FILE_NOTIFY_CHANGE_FILE_NAME
                    | FILE_NOTIFY_CHANGE_DIR_NAME
                    | FILE_NOTIFY_CHANGE_LAST_WRITE
                    | FILE_NOTIFY_CHANGE_SIZE;

                while !stop_flag_bg.load(Ordering::Acquire) {
                    unsafe {
                        ResetEvent(io_evt.raw());
                    }
                    let mut ov: OVERLAPPED = unsafe { std::mem::zeroed() };
                    ov.hEvent = io_evt.raw();
                    let mut bytes_returned: u32 = 0;

                    let ok = unsafe {
                        ReadDirectoryChangesW(
                            dir_handle.raw(),
                            buf.as_mut_ptr() as *mut c_void,
                            buf_byte_len,
                            1, // watch subtree
                            notify_filter,
                            &mut bytes_returned,
                            &mut ov,
                            None,
                        )
                    };
                    if ok == 0 {
                        let err = unsafe { GetLastError() };
                        if err != ERROR_IO_PENDING {
                            active_bg.store(false, Ordering::Release);
                            failed_bg.store(true, Ordering::Release);
                            epoch_bg.fetch_add(1, Ordering::AcqRel);
                            if !signaled_ready {
                                let _ = ready_tx.send(false);
                            }
                            on_event(WatchEvent::OverflowOrError);
                            break;
                        }
                    }
                    if !signaled_ready {
                        signaled_ready = true;
                        active_bg.store(true, Ordering::Release);
                        let _ = ready_tx.send(true);
                    }

                    let handles = [io_evt.raw(), stop_ev_bg.raw()];
                    let wait = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, INFINITE) };
                    if wait == WAIT_OBJECT_0 + 1 || stop_flag_bg.load(Ordering::Acquire) {
                        unsafe {
                            CancelIoEx(dir_handle.raw(), &ov);
                            let mut dummy: u32 = 0;
                            let _ = GetOverlappedResult(dir_handle.raw(), &ov, &mut dummy, 1);
                        }
                        break;
                    }
                    if wait != WAIT_OBJECT_0 {
                        // Cancel & drain pending overlapped I/O before dropping stack `ov` and `buf`.
                        unsafe {
                            CancelIoEx(dir_handle.raw(), &ov);
                            let mut dummy: u32 = 0;
                            let _ = GetOverlappedResult(dir_handle.raw(), &ov, &mut dummy, 1);
                        }
                        active_bg.store(false, Ordering::Release);
                        failed_bg.store(true, Ordering::Release);
                        epoch_bg.fetch_add(1, Ordering::AcqRel);
                        on_event(WatchEvent::OverflowOrError);
                        break;
                    }

                    let mut transferred: u32 = 0;
                    let res =
                        unsafe { GetOverlappedResult(dir_handle.raw(), &ov, &mut transferred, 0) };
                    if res == 0 {
                        let err = unsafe { GetLastError() };
                        if err == ERROR_IO_INCOMPLETE {
                            unsafe {
                                CancelIoEx(dir_handle.raw(), &ov);
                                let mut dummy: u32 = 0;
                                let _ = GetOverlappedResult(dir_handle.raw(), &ov, &mut dummy, 1);
                            }
                        }
                        active_bg.store(false, Ordering::Release);
                        failed_bg.store(true, Ordering::Release);
                        epoch_bg.fetch_add(1, Ordering::AcqRel);
                        on_event(WatchEvent::OverflowOrError);
                        break;
                    }

                    epoch_bg.fetch_add(1, Ordering::AcqRel);
                    if transferred == 0 {
                        // Zero-byte completion indicates notification buffer overflow -> fail closed.
                        active_bg.store(false, Ordering::Release);
                        failed_bg.store(true, Ordering::Release);
                        on_event(WatchEvent::OverflowOrError);
                        break;
                    }
                    on_event(WatchEvent::Changed);
                }
                active_bg.store(false, Ordering::Release);
            })
            .ok();
        if join.is_some() {
            let armed = matches!(
                ready_rx.recv_timeout(std::time::Duration::from_secs(2)),
                Ok(true)
            );
            if !armed {
                active.store(false, Ordering::Release);
                failed.store(true, Ordering::Release);
                on_event(WatchEvent::OverflowOrError);
            }
        } else {
            failed.store(true, Ordering::Release);
            on_event(WatchEvent::OverflowOrError);
        }

        DirWatcher {
            root,
            active,
            failed,
            epoch,
            stop_flag,
            stop_event,
            thread: parking_lot::Mutex::new(join),
        }
    }
}
