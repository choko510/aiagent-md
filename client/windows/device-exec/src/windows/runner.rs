//! Native Win32 process execution engine selectively adapted & hardened from
//! `fastsh/src/runner_win.rs` (commits `ed05f34362725afe932bfbaa76f1fa270ec9512e`..`v1.4.2`).
//!
//! Hardening relative to upstream `fastsh`:
//! - Zero `PATH` search (`resolve_executable` omitted); caller must pass a verified absolute path.
//! - Zero `cmd.exe` / `.bat` / `.cmd` / PowerShell fallback (`spawn_cmd_raw` omitted).
//! - Zero ambient host environment caching (`ENV_CACHE` omitted); caller supplies explicit allowlist.
//! - `CreateProcessW` with `CREATE_SUSPENDED` + `EXTENDED_STARTUPINFO_PRESENT` + `CREATE_NO_WINDOW`
//!   + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` (strictly stdin/stdout/stderr handles only).
//! - `AssignProcessToJobObject` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) executes BEFORE `ResumeThread`.
//! - Fail-closed `TerminateProcess` on any assignment or resume error so no unmanaged process survives.
//! - Overlapped named pipes + IOCP single event loop + `AbortWaitGuard` + descendant helper reaping.

use super::{ProcessError, ProcessOutput};
use crate::config::CancelToken;
use crate::security::VerifiedExecutableHandle;
use std::collections::{HashMap, HashSet};
use std::ffi::{c_void, OsStr, OsString};
use std::os::windows::ffi::OsStrExt;
use std::path::Path;
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, SetHandleInformation, ERROR_INVALID_PARAMETER, ERROR_IO_PENDING,
    GENERIC_WRITE, HANDLE, HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE, STILL_ACTIVE,
};
use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, ReadFile, FILE_ATTRIBUTE_NORMAL, FILE_FLAG_FIRST_PIPE_INSTANCE,
    FILE_FLAG_OVERLAPPED, OPEN_EXISTING, PIPE_ACCESS_INBOUND,
};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectAssociateCompletionPortInformation,
    JobObjectExtendedLimitInformation, SetInformationJobObject, TerminateJobObject,
    JOBOBJECT_ASSOCIATE_COMPLETION_PORT, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, CreatePipe, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows_sys::Win32::System::Threading::{
    CreateEventW, CreateProcessW, DeleteProcThreadAttributeList, GetExitCodeProcess,
    InitializeProcThreadAttributeList, OpenProcess, QueryFullProcessImageNameW,
    RegisterWaitForSingleObject, ResumeThread, SetEvent, TerminateProcess, UnregisterWaitEx,
    UpdateProcThreadAttribute, CREATE_NO_WINDOW, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT,
    EXTENDED_STARTUPINFO_PRESENT, INFINITE, LPPROC_THREAD_ATTRIBUTE_LIST, PROCESS_INFORMATION,
    PROCESS_QUERY_LIMITED_INFORMATION, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, STARTF_USESTDHANDLES,
    STARTUPINFOEXW, STARTUPINFOW, WT_EXECUTEONLYONCE,
};
use windows_sys::Win32::System::IO::{
    CancelIoEx, CreateIoCompletionPort, GetOverlappedResult, GetQueuedCompletionStatus,
    PostQueuedCompletionStatus, OVERLAPPED,
};

const WAIT_TIMEOUT_WIN32: u32 = 0x0000_0102;
const STATUS_PENDING_WIN32: usize = 0x0000_0103;
const ERROR_PIPE_CONNECTED_WIN32: u32 = 535;
const JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO: u32 = 4;
const JOB_OBJECT_MSG_NEW_PROCESS: u32 = 6;
const JOB_OBJECT_MSG_EXIT_PROCESS: u32 = 7;
const JOB_OBJECT_MSG_ABNORMAL_EXIT_PROCESS: u32 = 8;

const IOCP_KEY_JOB: usize = 1;
const IOCP_KEY_STDOUT: usize = 2;
const IOCP_KEY_STDERR: usize = 3;
const IOCP_KEY_ABORT: usize = 4;

const MAX_WIN32_CMDLINE_UTF16: usize = 32_767;
static PIPE_SEQ: AtomicU64 = AtomicU64::new(1);

/// Safe RAII wrapper around a Win32 `HANDLE` (closes exactly once on drop).
#[derive(Debug)]
pub(crate) struct OwnedHandle(pub HANDLE);

unsafe impl Send for OwnedHandle {}
unsafe impl Sync for OwnedHandle {}

impl OwnedHandle {
    pub(crate) fn is_valid(&self) -> bool {
        !self.0.is_null() && self.0 != INVALID_HANDLE_VALUE
    }

    pub(crate) fn raw(&self) -> HANDLE {
        self.0
    }
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if self.is_valid() {
            unsafe {
                CloseHandle(self.0);
            }
            self.0 = null_mut();
        }
    }
}

pub(crate) fn create_manual_reset_event() -> Result<OwnedHandle, String> {
    let h = unsafe { CreateEventW(null(), 1, 0, null()) };
    if h.is_null() {
        return Err(format!("CreateEventW failed: OS error {}", unsafe {
            GetLastError()
        }));
    }
    Ok(OwnedHandle(h))
}

pub(crate) fn signal_event(handle: &OwnedHandle) {
    if handle.is_valid() {
        unsafe {
            SetEvent(handle.raw());
        }
    }
}

struct AttrListBuf {
    buf: Vec<usize>,
    _handles: Box<[HANDLE]>,
    initialized: bool,
}

impl AttrListBuf {
    fn new_with_handle_list(handles: &[HANDLE]) -> Result<Self, ProcessError> {
        let mut size: usize = 0;
        unsafe {
            InitializeProcThreadAttributeList(null_mut(), 1, 0, &mut size);
        }
        if size == 0 {
            return Err(ProcessError::SpawnFailed(
                "InitializeProcThreadAttributeList returned size 0".to_owned(),
            ));
        }
        let words = size.div_ceil(std::mem::size_of::<usize>());
        let mut buf = vec![0usize; words];
        let ptr = buf.as_mut_ptr() as LPPROC_THREAD_ATTRIBUTE_LIST;
        let ok = unsafe { InitializeProcThreadAttributeList(ptr, 1, 0, &mut size) };
        if ok == 0 {
            return Err(ProcessError::SpawnFailed(format!(
                "InitializeProcThreadAttributeList failed: OS error {}",
                unsafe { GetLastError() }
            )));
        }
        let owned_handles: Box<[HANDLE]> = handles.to_vec().into_boxed_slice();
        let handles_ptr = owned_handles.as_ptr() as *const c_void;
        let handles_bytes = std::mem::size_of_val(owned_handles.as_ref());
        let mut list = Self {
            buf,
            _handles: owned_handles,
            initialized: true,
        };
        let ok = unsafe {
            UpdateProcThreadAttribute(
                list.as_mut_ptr(),
                0,
                PROC_THREAD_ATTRIBUTE_HANDLE_LIST as usize,
                handles_ptr,
                handles_bytes,
                null_mut(),
                null(),
            )
        };
        if ok == 0 {
            return Err(ProcessError::SpawnFailed(format!(
                "UpdateProcThreadAttribute failed: OS error {}",
                unsafe { GetLastError() }
            )));
        }
        Ok(list)
    }

    fn as_mut_ptr(&mut self) -> LPPROC_THREAD_ATTRIBUTE_LIST {
        self.buf.as_mut_ptr() as LPPROC_THREAD_ATTRIBUTE_LIST
    }
}

impl Drop for AttrListBuf {
    fn drop(&mut self) {
        if self.initialized {
            unsafe {
                DeleteProcThreadAttributeList(self.as_mut_ptr());
            }
            self.initialized = false;
        }
    }
}

fn to_wide_null(s: &OsStr) -> Vec<u16> {
    s.encode_wide().chain(std::iter::once(0)).collect()
}

fn append_quoted_arg(out: &mut String, arg: &OsStr) {
    let s = arg.to_string_lossy();
    let needs_quote = s.is_empty() || s.bytes().any(|b| matches!(b, b' ' | b'\t' | b'"'));
    if !needs_quote {
        out.push_str(&s);
        return;
    }
    out.push('"');
    let mut backslashes = 0usize;
    for ch in s.chars() {
        if ch == '\\' {
            backslashes += 1;
        } else if ch == '"' {
            for _ in 0..(backslashes * 2 + 1) {
                out.push('\\');
            }
            out.push('"');
            backslashes = 0;
        } else {
            for _ in 0..backslashes {
                out.push('\\');
            }
            backslashes = 0;
            out.push(ch);
        }
    }
    for _ in 0..(backslashes * 2) {
        out.push('\\');
    }
    out.push('"');
}

fn build_command_line(program: &Path, args: &[OsString]) -> Result<Vec<u16>, ProcessError> {
    let mut cmdline = String::new();
    append_quoted_arg(&mut cmdline, program.as_os_str());
    for arg in args {
        cmdline.push(' ');
        append_quoted_arg(&mut cmdline, arg);
    }
    let wide: Vec<u16> = cmdline.encode_utf16().chain(std::iter::once(0)).collect();
    if wide.len() > MAX_WIN32_CMDLINE_UTF16 {
        return Err(ProcessError::InvalidArgument("CMDLINE_TOO_LONG"));
    }
    Ok(wide)
}

fn build_env_block(env: &HashMap<OsString, OsString>) -> Vec<u16> {
    let mut pairs: Vec<(&OsString, &OsString)> = env.iter().collect();
    pairs.sort_by(|(a, _), (b, _)| {
        a.to_string_lossy()
            .to_ascii_uppercase()
            .cmp(&b.to_string_lossy().to_ascii_uppercase())
    });
    let mut block: Vec<u16> = Vec::new();
    for (k, v) in pairs {
        block.extend(k.encode_wide());
        block.push(b'=' as u16);
        block.extend(v.encode_wide());
        block.push(0);
    }
    if block.is_empty() {
        block.push(0);
    }
    block.push(0);
    block
}

fn set_inheritable(handle: &OwnedHandle) -> Result<(), ProcessError> {
    let ok =
        unsafe { SetHandleInformation(handle.raw(), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT) };
    if ok == 0 {
        return Err(ProcessError::SpawnFailed(format!(
            "SetHandleInformation failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    Ok(())
}

fn create_null_stdin_read() -> Result<OwnedHandle, ProcessError> {
    let (r, w) = create_pipe_pair()?;
    drop(w);
    Ok(r)
}

fn create_pipe_pair() -> Result<(OwnedHandle, OwnedHandle), ProcessError> {
    let sa = SECURITY_ATTRIBUTES {
        nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: null_mut(),
        bInheritHandle: 0,
    };
    let mut read_h: HANDLE = null_mut();
    let mut write_h: HANDLE = null_mut();
    let ok = unsafe { CreatePipe(&mut read_h, &mut write_h, &sa, 0) };
    if ok == 0 {
        return Err(ProcessError::SpawnFailed(format!(
            "CreatePipe failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    Ok((OwnedHandle(read_h), OwnedHandle(write_h)))
}

fn create_overlapped_pipe_pair() -> Result<(OwnedHandle, OwnedHandle), ProcessError> {
    let pid = std::process::id();
    let seq = PIPE_SEQ.fetch_add(1, Ordering::Relaxed);
    let pipe_name = format!(r"\\.\pipe\aiagent-device-exec-{pid}-{seq}");
    let pipe_w = to_wide_null(OsStr::new(&pipe_name));

    let server_raw = unsafe {
        CreateNamedPipeW(
            pipe_w.as_ptr(),
            PIPE_ACCESS_INBOUND | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1,
            64 * 1024,
            64 * 1024,
            0,
            null(),
        )
    };
    if server_raw == INVALID_HANDLE_VALUE || server_raw.is_null() {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateNamedPipeW failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    let server = OwnedHandle(server_raw);

    let sa = SECURITY_ATTRIBUTES {
        nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: null_mut(),
        bInheritHandle: 0,
    };
    let client_raw = unsafe {
        CreateFileW(
            pipe_w.as_ptr(),
            GENERIC_WRITE,
            0,
            &sa,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            null_mut(),
        )
    };
    if client_raw == INVALID_HANDLE_VALUE || client_raw.is_null() {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateFileW(pipe client) failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    let client = OwnedHandle(client_raw);

    let conn_evt = create_manual_reset_event().map_err(ProcessError::SpawnFailed)?;
    let mut ov: OVERLAPPED = unsafe { std::mem::zeroed() };
    ov.hEvent = conn_evt.raw();
    let ok = unsafe { ConnectNamedPipe(server.raw(), &mut ov) };
    if ok == 0 {
        let err = unsafe { GetLastError() };
        if err != ERROR_PIPE_CONNECTED_WIN32 {
            if err == ERROR_IO_PENDING {
                let mut dummy: u32 = 0;
                if unsafe { GetOverlappedResult(server.raw(), &ov, &mut dummy, 1) } == 0 {
                    return Err(ProcessError::SpawnFailed(format!(
                        "GetOverlappedResult(ConnectNamedPipe) failed: OS error {}",
                        unsafe { GetLastError() }
                    )));
                }
            } else {
                return Err(ProcessError::SpawnFailed(format!(
                    "ConnectNamedPipe failed: OS error {err}"
                )));
            }
        }
    }
    Ok((server, client))
}

fn create_kill_on_close_job() -> Result<OwnedHandle, ProcessError> {
    let job_raw = unsafe { CreateJobObjectW(null(), null()) };
    if job_raw.is_null() {
        return Err(ProcessError::JobObjectFailed(format!(
            "CreateJobObjectW failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    let job = OwnedHandle(job_raw);

    let mut limit_info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
    limit_info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    let ok = unsafe {
        SetInformationJobObject(
            job.raw(),
            JobObjectExtendedLimitInformation,
            (&raw const limit_info) as *const c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    };
    if ok == 0 {
        return Err(ProcessError::JobObjectFailed(format!(
            "SetInformationJobObject failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    Ok(job)
}

struct CappedSink {
    buf: Vec<u8>,
    max_bytes: usize,
    truncated: bool,
}

impl CappedSink {
    fn new(max_bytes: usize) -> Self {
        Self {
            buf: Vec::new(),
            max_bytes,
            truncated: false,
        }
    }

    fn push(&mut self, chunk: &[u8]) {
        if chunk.is_empty() {
            return;
        }
        if self.buf.len() < self.max_bytes {
            let take = chunk.len().min(self.max_bytes - self.buf.len());
            self.buf.extend_from_slice(&chunk[..take]);
            if take < chunk.len() {
                self.truncated = true;
            }
        } else {
            self.truncated = true;
        }
    }

    fn into_bytes(self) -> (Vec<u8>, bool) {
        (self.buf, self.truncated)
    }
}

struct PipeReadSlot {
    handle: OwnedHandle,
    overlapped: Box<OVERLAPPED>,
    buf: Box<[u8; 16 * 1024]>,
    pending: bool,
    eof: bool,
}

unsafe impl Send for PipeReadSlot {}

impl PipeReadSlot {
    fn new(handle: OwnedHandle) -> Self {
        Self {
            handle,
            overlapped: Box::new(unsafe { std::mem::zeroed() }),
            buf: Box::new([0u8; 16 * 1024]),
            pending: false,
            eof: false,
        }
    }

    fn issue_read(&mut self) -> bool {
        if self.eof || self.pending {
            return !self.eof;
        }
        unsafe {
            std::ptr::write_bytes(self.overlapped.as_mut() as *mut OVERLAPPED, 0, 1);
        }
        let mut bytes_read: u32 = 0;
        let ok = unsafe {
            ReadFile(
                self.handle.raw(),
                self.buf.as_mut_ptr(),
                self.buf.len() as u32,
                &mut bytes_read,
                self.overlapped.as_mut() as *mut OVERLAPPED,
            )
        };
        if ok != 0 {
            self.pending = true;
            true
        } else {
            let err = unsafe { GetLastError() };
            if err == ERROR_IO_PENDING {
                self.pending = true;
                true
            } else {
                self.eof = true;
                false
            }
        }
    }
}

impl PipeReadSlot {
    fn cancel_and_drain(&mut self, iocp: &OwnedHandle) {
        if !self.pending || !self.handle.is_valid() {
            return;
        }
        unsafe {
            CancelIoEx(
                self.handle.raw(),
                self.overlapped.as_mut() as *mut OVERLAPPED,
            );
        }
        let ov_addr = self.overlapped.as_ref() as *const OVERLAPPED as usize;
        let drain_dl = Instant::now() + Duration::from_millis(500);
        while unsafe { std::ptr::read_volatile(&self.overlapped.Internal) } == STATUS_PENDING_WIN32
            && Instant::now() < drain_dl
        {
            let mut bytes: u32 = 0;
            let mut key: usize = 0;
            let mut lp_ov: *mut OVERLAPPED = null_mut();
            let ok = unsafe {
                GetQueuedCompletionStatus(iocp.raw(), &mut bytes, &mut key, &mut lp_ov, 25)
            };
            if ok == 0 && lp_ov.is_null() {
                continue;
            }
            if lp_ov as usize == ov_addr {
                break;
            }
        }
        self.pending = false;
        self.eof = true;
    }
}

impl Drop for PipeReadSlot {
    fn drop(&mut self) {
        if self.pending && self.handle.is_valid() {
            unsafe {
                CancelIoEx(
                    self.handle.raw(),
                    self.overlapped.as_mut() as *mut OVERLAPPED,
                );
            }
            let drain_dl = Instant::now() + Duration::from_millis(200);
            while unsafe { std::ptr::read_volatile(&self.overlapped.Internal) }
                == STATUS_PENDING_WIN32
                && Instant::now() < drain_dl
            {
                std::thread::sleep(Duration::from_millis(1));
            }
            self.pending = false;
            self.eof = true;
        }
    }
}

struct AbortWaitCtx {
    iocp: HANDLE,
}

unsafe impl Send for AbortWaitCtx {}
unsafe impl Sync for AbortWaitCtx {}

unsafe extern "system" fn abort_wait_callback(ctx: *mut c_void, _timed_out: bool) {
    if !ctx.is_null() {
        let c = &*(ctx as *const AbortWaitCtx);
        if !c.iocp.is_null() && c.iocp != INVALID_HANDLE_VALUE {
            PostQueuedCompletionStatus(c.iocp, 0, IOCP_KEY_ABORT, null());
        }
    }
}

struct AbortWaitGuard {
    wait_handle: HANDLE,
    _ctx: Box<AbortWaitCtx>,
}

impl AbortWaitGuard {
    fn register(event: &OwnedHandle, iocp: &OwnedHandle) -> Option<Self> {
        if !event.is_valid() || !iocp.is_valid() {
            return None;
        }
        let ctx = Box::new(AbortWaitCtx { iocp: iocp.raw() });
        let ctx_ptr = (&*ctx) as *const AbortWaitCtx as *const c_void;
        let mut wait_handle: HANDLE = null_mut();
        let ok = unsafe {
            RegisterWaitForSingleObject(
                &mut wait_handle,
                event.raw(),
                Some(abort_wait_callback),
                ctx_ptr,
                INFINITE,
                WT_EXECUTEONLYONCE,
            )
        };
        if ok == 0 || wait_handle.is_null() {
            return None;
        }
        Some(Self {
            wait_handle,
            _ctx: ctx,
        })
    }
}

impl Drop for AbortWaitGuard {
    fn drop(&mut self) {
        if !self.wait_handle.is_null() {
            unsafe {
                UnregisterWaitEx(self.wait_handle, INVALID_HANDLE_VALUE);
            }
            self.wait_handle = null_mut();
        }
    }
}

fn read_primary_exit_code(process: &OwnedHandle) -> i32 {
    let mut code: u32 = 1;
    let ok = unsafe { GetExitCodeProcess(process.raw(), &mut code) };
    if ok != 0 && code != STILL_ACTIVE as u32 {
        code as i32
    } else {
        1
    }
}

/// Returns `true` when `pid` is an already-exited process or a Windows console host helper
/// (`conhost.exe` / `openconsole.exe`) that should not be counted as a surviving background
/// helper process (selectively ported from `fastsh` commit `acfaffc` / v1.4.2).
fn is_ignored_or_exited_helper_pid(pid: u32) -> bool {
    let h_raw = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if h_raw.is_null() {
        // When a short-lived helper finishes tearing down before its
        // JOB_OBJECT_MSG_EXIT_PROCESS packet is popped from the IOCP, OpenProcess fails with
        // ERROR_INVALID_PARAMETER because the PID no longer exists.
        return unsafe { GetLastError() } == ERROR_INVALID_PARAMETER;
    }
    let proc_h = OwnedHandle(h_raw);
    let mut exit_code: u32 = 0;
    if unsafe { GetExitCodeProcess(proc_h.raw(), &mut exit_code) } != 0
        && exit_code != STILL_ACTIVE as u32
    {
        return true; // Already exited; do not count as a surviving helper.
    }
    let mut img_buf = [0u16; 1024];
    let mut img_len = img_buf.len() as u32;
    if unsafe { QueryFullProcessImageNameW(proc_h.raw(), 0, img_buf.as_mut_ptr(), &mut img_len) }
        != 0
        && img_len > 0
    {
        let img_path = String::from_utf16_lossy(&img_buf[..(img_len as usize).min(img_buf.len())]);
        let base = img_path
            .rsplit(['\\', '/'])
            .next()
            .unwrap_or("")
            .to_ascii_lowercase();
        if base == "conhost.exe" || base == "openconsole.exe" {
            return true;
        }
    } else if unsafe { GetExitCodeProcess(proc_h.raw(), &mut exit_code) } == 0
        || exit_code != STILL_ACTIVE as u32
    {
        return true; // Exited between the first check and image-name query.
    }
    false
}

fn count_non_console_helpers(helper_pids: &HashSet<u32>) -> usize {
    helper_pids
        .iter()
        .filter(|&&pid| !is_ignored_or_exited_helper_pid(pid))
        .count()
}

fn compute_wait_ms(deadline: Instant, now: Instant) -> u32 {
    if now >= deadline {
        return 0;
    }
    let rem = deadline.saturating_duration_since(now).as_millis();
    rem.min(u32::MAX as u128 - 1) as u32
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn run_pinned_win32(
    verified_exe: &VerifiedExecutableHandle,
    args: &[OsString],
    verified_cwd: &Path,
    env_map: &HashMap<OsString, OsString>,
    timeout: Duration,
    max_stdout_bytes: usize,
    max_stderr_bytes: usize,
    cancel: Option<&CancelToken>,
) -> Result<ProcessOutput, ProcessError> {
    let exe_path = verified_exe.path();
    let mut cmdline_w = build_command_line(exe_path, args)?;
    let app_w = to_wide_null(exe_path.as_os_str());
    let cwd_w = to_wide_null(verified_cwd.as_os_str());
    let env_w = build_env_block(env_map);

    let iocp_raw = unsafe { CreateIoCompletionPort(INVALID_HANDLE_VALUE, null_mut(), 0, 1) };
    if iocp_raw.is_null() {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateIoCompletionPort failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    let iocp = OwnedHandle(iocp_raw);

    let job = Arc::new(create_kill_on_close_job()?);
    let assoc = JOBOBJECT_ASSOCIATE_COMPLETION_PORT {
        CompletionKey: IOCP_KEY_JOB as *mut c_void,
        CompletionPort: iocp.raw(),
    };
    let assoc_ok = unsafe {
        SetInformationJobObject(
            job.raw(),
            JobObjectAssociateCompletionPortInformation,
            (&raw const assoc) as *const c_void,
            std::mem::size_of::<JOBOBJECT_ASSOCIATE_COMPLETION_PORT>() as u32,
        )
    };
    if assoc_ok == 0 {
        return Err(ProcessError::JobObjectFailed(format!(
            "SetInformationJobObject(AssociateCompletionPort) failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }

    let stdin_read = create_null_stdin_read()?;
    let (stdout_read, stdout_write) = create_overlapped_pipe_pair()?;
    let (stderr_read, stderr_write) = create_overlapped_pipe_pair()?;

    if unsafe { CreateIoCompletionPort(stdout_read.raw(), iocp.raw(), IOCP_KEY_STDOUT, 0) }
        .is_null()
    {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateIoCompletionPort(stdout) failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }
    if unsafe { CreateIoCompletionPort(stderr_read.raw(), iocp.raw(), IOCP_KEY_STDERR, 0) }
        .is_null()
    {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateIoCompletionPort(stderr) failed: OS error {}",
            unsafe { GetLastError() }
        )));
    }

    set_inheritable(&stdin_read)?;
    set_inheritable(&stdout_write)?;
    set_inheritable(&stderr_write)?;

    let inherit_list = [stdin_read.raw(), stdout_write.raw(), stderr_write.raw()];
    let mut attr_list = AttrListBuf::new_with_handle_list(&inherit_list)?;

    let mut si_ex: STARTUPINFOEXW = unsafe { std::mem::zeroed() };
    si_ex.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
    si_ex.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    si_ex.StartupInfo.hStdInput = stdin_read.raw();
    si_ex.StartupInfo.hStdOutput = stdout_write.raw();
    si_ex.StartupInfo.hStdError = stderr_write.raw();
    si_ex.lpAttributeList = attr_list.as_mut_ptr();

    let mut pi: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };
    let ok = unsafe {
        CreateProcessW(
            app_w.as_ptr(),
            cmdline_w.as_mut_ptr(),
            null(),
            null(),
            1, // bInheritHandles = TRUE (strictly bounded by PROC_THREAD_ATTRIBUTE_HANDLE_LIST)
            EXTENDED_STARTUPINFO_PRESENT
                | CREATE_SUSPENDED
                | CREATE_NO_WINDOW
                | CREATE_UNICODE_ENVIRONMENT,
            env_w.as_ptr() as *const c_void,
            cwd_w.as_ptr(),
            (&raw const si_ex) as *const STARTUPINFOW,
            &mut pi,
        )
    };
    let create_err = if ok == 0 {
        unsafe { GetLastError() }
    } else {
        0
    };

    // Immediately drop parent copies of child pipe ends regardless of CreateProcessW outcome.
    drop(stdin_read);
    drop(stdout_write);
    drop(stderr_write);

    if ok == 0 {
        return Err(ProcessError::SpawnFailed(format!(
            "CreateProcessW('{}') failed: OS error {create_err}",
            exe_path.display()
        )));
    }

    let process = OwnedHandle(pi.hProcess);
    let thread_h = OwnedHandle(pi.hThread);
    let pid = pi.dwProcessId;

    // Assign suspended process to Job Object BEFORE resuming (fail-closed on any error).
    if unsafe { AssignProcessToJobObject(job.raw(), process.raw()) } == 0 {
        let err = unsafe { GetLastError() };
        unsafe {
            TerminateProcess(process.raw(), 1);
        }
        return Err(ProcessError::JobObjectFailed(format!(
            "AssignProcessToJobObject failed: OS error {err}"
        )));
    }

    if unsafe { ResumeThread(thread_h.raw()) } == u32::MAX {
        let err = unsafe { GetLastError() };
        unsafe {
            TerminateProcess(process.raw(), 1);
        }
        return Err(ProcessError::SpawnFailed(format!(
            "ResumeThread failed: OS error {err}"
        )));
    }
    drop(thread_h);

    let mut stdout_slot = PipeReadSlot::new(stdout_read);
    let mut stderr_slot = PipeReadSlot::new(stderr_read);
    let mut stdout_sink = CappedSink::new(max_stdout_bytes);
    let mut stderr_sink = CappedSink::new(max_stderr_bytes);

    let fallback_flag = AtomicBool::new(false);
    let abort_flag = cancel.map(CancelToken::flag_ref).unwrap_or(&fallback_flag);
    let _abort_guard = cancel
        .and_then(CancelToken::win32_event)
        .and_then(|ev| AbortWaitGuard::register(ev, &iocp));

    let deadline = Instant::now() + timeout;
    stdout_slot.issue_read();
    stderr_slot.issue_read();

    let mut primary_exited = false;
    let mut primary_exit_code: Option<i32> = None;
    let mut job_zero = false;
    let mut helper_pids: HashSet<u32> = HashSet::new();
    let mut reaped_helpers = 0usize;
    let mut reaped_done = false;
    let mut timed_out = false;
    let mut cancelled = false;
    let mut reap_deadline: Option<Instant> = None;
    let mut zero_fallback_deadline: Option<Instant> = None;

    loop {
        let pipes_done = stdout_slot.eof && stderr_slot.eof;
        if pipes_done && job_zero {
            break;
        }
        if abort_flag.load(Ordering::Acquire) {
            cancelled = true;
            break;
        }
        if Instant::now() >= deadline {
            timed_out = true;
            break;
        }

        if primary_exited && !job_zero && !reaped_done {
            let live_helpers = count_non_console_helpers(&helper_pids);
            if live_helpers > 0 {
                zero_fallback_deadline = None;
                let should_reap =
                    pipes_done || reap_deadline.is_some_and(|rdl| Instant::now() >= rdl);
                if should_reap {
                    reaped_helpers = live_helpers;
                    reaped_done = true;
                    reap_deadline = None;
                    unsafe {
                        TerminateJobObject(job.raw(), 1);
                    }
                } else if reap_deadline.is_none() {
                    reap_deadline = Some(Instant::now() + Duration::from_millis(15));
                }
            } else {
                reap_deadline = None;
                if zero_fallback_deadline.is_some_and(|zdl| Instant::now() >= zdl) {
                    reaped_done = true;
                    zero_fallback_deadline = None;
                    unsafe {
                        TerminateJobObject(job.raw(), 1);
                    }
                } else if zero_fallback_deadline.is_none() {
                    zero_fallback_deadline = Some(Instant::now() + Duration::from_millis(50));
                }
            }
        }

        let next_dl = [Some(deadline), reap_deadline, zero_fallback_deadline]
            .into_iter()
            .flatten()
            .min()
            .unwrap_or(deadline);
        let wait_ms = compute_wait_ms(next_dl, Instant::now());

        let mut bytes_transferred: u32 = 0;
        let mut completion_key: usize = 0;
        let mut lp_overlapped: *mut OVERLAPPED = null_mut();
        let ok = unsafe {
            GetQueuedCompletionStatus(
                iocp.raw(),
                &mut bytes_transferred,
                &mut completion_key,
                &mut lp_overlapped,
                wait_ms,
            )
        };

        if ok == 0 && lp_overlapped.is_null() {
            let err = unsafe { GetLastError() };
            if err == WAIT_TIMEOUT_WIN32 {
                continue;
            }
            unsafe {
                TerminateJobObject(job.raw(), 1);
            }
            return Err(ProcessError::SpawnFailed(format!(
                "GetQueuedCompletionStatus failed: error {err}"
            )));
        }

        match completion_key {
            IOCP_KEY_ABORT => {
                cancelled = true;
                break;
            }
            IOCP_KEY_JOB => {
                let msg = bytes_transferred;
                let msg_pid = (lp_overlapped as usize) as u32;
                match msg {
                    JOB_OBJECT_MSG_NEW_PROCESS => {
                        if msg_pid != 0 && msg_pid != pid {
                            helper_pids.insert(msg_pid);
                        }
                    }
                    JOB_OBJECT_MSG_EXIT_PROCESS | JOB_OBJECT_MSG_ABNORMAL_EXIT_PROCESS => {
                        if msg_pid == pid {
                            if !primary_exited {
                                primary_exited = true;
                                primary_exit_code = Some(read_primary_exit_code(&process));
                            }
                        } else {
                            helper_pids.remove(&msg_pid);
                        }
                    }
                    JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO => {
                        job_zero = true;
                        helper_pids.clear();
                        reap_deadline = None;
                        zero_fallback_deadline = None;
                        if !primary_exited {
                            primary_exited = true;
                            primary_exit_code = Some(read_primary_exit_code(&process));
                        }
                    }
                    _ => {}
                }
            }
            IOCP_KEY_STDOUT | IOCP_KEY_STDERR => {
                let (slot, sink) = if completion_key == IOCP_KEY_STDOUT {
                    (&mut stdout_slot, &mut stdout_sink)
                } else {
                    (&mut stderr_slot, &mut stderr_sink)
                };
                slot.pending = false;
                if ok != 0 && bytes_transferred > 0 {
                    let n = (bytes_transferred as usize).min(slot.buf.len());
                    sink.push(&slot.buf[..n]);
                    slot.issue_read();
                } else {
                    slot.eof = true;
                }
            }
            _ => {}
        }
    }

    if cancelled || timed_out {
        unsafe {
            TerminateJobObject(job.raw(), 124);
            TerminateProcess(process.raw(), 124);
        }
        stdout_slot.cancel_and_drain(&iocp);
        stderr_slot.cancel_and_drain(&iocp);
        drop(stdout_slot);
        drop(stderr_slot);
        return Err(if cancelled {
            ProcessError::Cancelled
        } else {
            ProcessError::Timeout
        });
    }

    let exit_code = primary_exit_code.or_else(|| Some(read_primary_exit_code(&process)));
    let (stdout, stdout_truncated) = stdout_sink.into_bytes();
    let (stderr, stderr_truncated) = stderr_sink.into_bytes();
    Ok(ProcessOutput {
        exit_code,
        stdout,
        stderr,
        stdout_truncated,
        stderr_truncated,
        timed_out: false,
        cancelled: false,
        reaped_helpers,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capped_sink_preserves_raw_bytes_and_decodes_utf8_and_cp932_cleanly() {
        // UTF-8 split mid-character: raw bytes preserved, decode_bytes_truncated trims cleanly.
        let mut sink = CappedSink::new(3);
        sink.push("a日".as_bytes());
        let (bytes, truncated) = sink.into_bytes();
        assert!(truncated);
        assert_eq!(bytes, &"a日".as_bytes()[..3]);
        let dec_utf8 = crate::encoding::decode_bytes_truncated(
            &bytes,
            crate::encoding::EncodingMode::Auto,
            Some(encoding_rs::SHIFT_JIS),
            truncated,
        );
        assert_eq!(dec_utf8.text, "a");
        assert_eq!(dec_utf8.encoding_used, "utf-8");
        assert_eq!(dec_utf8.invalid_sequences, 0);

        // CP932 ASCII + half-width katakana 0xC2 ('ﾂ') at truncation ceiling: raw byte preserved.
        let mut sjis_sink = CappedSink::new(4);
        sjis_sink.push(&[b'a', b'b', b'c', 0xC2, 0xC3]);
        let (sjis_bytes, sjis_trunc) = sjis_sink.into_bytes();
        assert!(sjis_trunc);
        assert_eq!(sjis_bytes, vec![b'a', b'b', b'c', 0xC2]);
        let dec_sjis = crate::encoding::decode_bytes_truncated(
            &sjis_bytes,
            crate::encoding::EncodingMode::Auto,
            Some(encoding_rs::SHIFT_JIS),
            sjis_trunc,
        );
        assert_eq!(dec_sjis.text, "abcﾂ");
        assert_eq!(dec_sjis.encoding_used, "Shift_JIS");
        assert_eq!(dec_sjis.invalid_sequences, 0);
    }

    #[test]
    fn count_non_console_helpers_ignores_exited_pids_and_counts_live_non_console_pids() {
        let mut set = HashSet::new();
        // Invalid/exited PID (not a multiple of 4, guaranteed absent on Windows) -> OpenProcess
        // returns ERROR_INVALID_PARAMETER and must NOT be counted as a surviving helper.
        set.insert(u32::MAX - 1);
        assert_eq!(count_non_console_helpers(&set), 0);

        // Current test binary is a live non-console process -> must be counted.
        set.insert(std::process::id());
        assert_eq!(count_non_console_helpers(&set), 1);
    }
}
