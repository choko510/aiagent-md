//! Windows Dedicated Secure Named Pipe IPC Transport.
//!
//! # Security Boundary & Honest Threat Model
//!
//! This transport enforces OS-level isolation for local device IPC on Windows:
//! - Deterministic pipe name scoped to the current OS user SID and interactive session ID:
//!   `\\.\pipe\aiagent-device-v1-<scope_hash>`.
//! - `FILE_FLAG_FIRST_PIPE_INSTANCE` on initial bind to prevent pipe-squatting attacks.
//! - `PIPE_REJECT_REMOTE_CLIENTS` to refuse all SMB/network clients.
//! - Explicit owner-SID protected DACL (`D:P(A;;GA;;;{owner_sid})`) via `SECURITY_ATTRIBUTES` +
//!   `SECURITY_DESCRIPTOR` with `bInheritHandle = 0`.
//! - Interactive desktop session verification (`ProcessIdToSessionId` + non-Session-0 check +
//!   `WTSGetActiveConsoleSessionId` sanity check) and peer PID verification
//!   (`GetNamedPipeClientProcessId` / `GetNamedPipeServerProcessId`).
//! - Client-side `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION` to prevent server token
//!   impersonation beyond identification.
//!
//! **IMPORTANT SECURITY LIMITATION:**
//! Windows OS ACLs do **not** claim complete isolation from a malicious process already running
//! as the **same OS user SID** within the same interactive desktop session. OS ACLs protect
//! against cross-user, remote-network, Session-0, and pipe-squatting threats; defense against
//! same-user compromises relies on process-boundary discipline, typed protocol restrictions,
//! and trusted-shell authorization.

use std::ffi::OsString;
use std::io;
use std::os::windows::ffi::OsStringExt;
use std::ptr::{null, null_mut};

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, ERROR_ACCESS_DENIED, ERROR_BROKEN_PIPE, ERROR_PIPE_BUSY,
    ERROR_PIPE_CONNECTED, GENERIC_READ, GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE,
};
use windows_sys::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows_sys::Win32::Security::{
    GetTokenInformation, TokenUser, PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES, TOKEN_QUERY,
    TOKEN_USER,
};
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, FlushFileBuffers, ReadFile, WriteFile, FILE_FLAG_FIRST_PIPE_INSTANCE,
    OPEN_EXISTING, PIPE_ACCESS_DUPLEX, SECURITY_IDENTIFICATION, SECURITY_SQOS_PRESENT,
};
use windows_sys::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, GetNamedPipeClientProcessId,
    GetNamedPipeServerProcessId, PeekNamedPipe, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows_sys::Win32::System::RemoteDesktop::{
    ProcessIdToSessionId, WTSGetActiveConsoleSessionId,
};
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentProcessId, OpenProcess, OpenProcessToken,
    PROCESS_QUERY_LIMITED_INFORMATION,
};

use crate::error::IpcError;
use crate::protocol::{FRAME_HEADER_BYTES, MAX_FRAME_BYTES};
use crate::security::derive_scoped_pipe_name;
use crate::transport::IpcTransport;

const PIPE_BUFFER_BYTES: u32 = (MAX_FRAME_BYTES + FRAME_HEADER_BYTES) as u32;
const MAX_PIPE_INSTANCES: u32 = 8;
const NO_ACTIVE_CONSOLE_SESSION: u32 = 0xFFFF_FFFF;

struct OwnedHandle(HANDLE);

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if self.0 != 0 && self.0 != INVALID_HANDLE_VALUE {
            // SAFETY: Handle is exclusively owned and valid.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

struct OwnedSecurityDescriptor(PSECURITY_DESCRIPTOR);

impl Drop for OwnedSecurityDescriptor {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: Allocated by ConvertStringSecurityDescriptorToSecurityDescriptorW; freed via LocalFree.
            unsafe {
                LocalFree(self.0);
            }
        }
    }
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn query_token_user_sid_string(token_handle: HANDLE) -> Result<String, IpcError> {
    let mut needed: u32 = 0;
    // SAFETY: Query required buffer size with null pointer.
    unsafe {
        GetTokenInformation(token_handle, TokenUser, null_mut(), 0, &mut needed);
    }
    if needed == 0 {
        return Err(IpcError::Io(io::Error::last_os_error()));
    }

    let mut buffer = vec![0u8; needed as usize];
    // SAFETY: Buffer has the exact size reported by GetTokenInformation.
    let ok = unsafe {
        GetTokenInformation(
            token_handle,
            TokenUser,
            buffer.as_mut_ptr().cast(),
            needed,
            &mut needed,
        )
    };
    if ok == 0 {
        return Err(IpcError::Io(io::Error::last_os_error()));
    }

    // SAFETY: buffer begins with a valid TOKEN_USER structure populated by Windows.
    let token_user = unsafe { &*(buffer.as_ptr().cast::<TOKEN_USER>()) };
    let mut sid_wide_ptr: *mut u16 = null_mut();
    // SAFETY: token_user.User.Sid is valid for the lifetime of `buffer`.
    let ok = unsafe { ConvertSidToStringSidW(token_user.User.Sid, &mut sid_wide_ptr) };
    if ok == 0 || sid_wide_ptr.is_null() {
        return Err(IpcError::Io(io::Error::last_os_error()));
    }

    // SAFETY: ConvertSidToStringSidW returns a NUL-terminated UTF-16 string allocated via LocalAlloc.
    let sid_str = unsafe {
        let mut len = 0usize;
        while *sid_wide_ptr.add(len) != 0 {
            len += 1;
        }
        let slice = std::slice::from_raw_parts(sid_wide_ptr, len);
        let os = OsString::from_wide(slice);
        LocalFree(sid_wide_ptr.cast());
        os.to_string_lossy().into_owned()
    };

    if sid_str.is_empty() {
        return Err(IpcError::InvalidScope(
            "failed to resolve OS user SID".to_string(),
        ));
    }
    Ok(sid_str)
}

/// Queries the current process token for the OS user SID string (e.g., `S-1-5-21-...`).
pub fn current_user_sid_string() -> Result<String, IpcError> {
    let mut token_handle: HANDLE = 0;
    // SAFETY: GetCurrentProcess returns a pseudo-handle; OpenProcessToken writes a real handle.
    let ok = unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token_handle) };
    if ok == 0 {
        return Err(IpcError::Io(io::Error::last_os_error()));
    }
    let _token = OwnedHandle(token_handle);
    query_token_user_sid_string(token_handle)
}

/// Queries the owner SID string of a peer process via `OpenProcess` + `OpenProcessToken` + `TokenUser`.
fn process_owner_sid_string(pid: u32) -> Result<String, IpcError> {
    // SAFETY: PROCESS_QUERY_LIMITED_INFORMATION is the minimum right required to inspect a peer's token.
    let proc_handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if proc_handle == 0 || proc_handle == INVALID_HANDLE_VALUE {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!(
                "OpenProcess failed while verifying server owner SID for pid={pid}: {}",
                io::Error::last_os_error()
            ),
        });
    }
    let _proc = OwnedHandle(proc_handle);

    let mut token_handle: HANDLE = 0;
    // SAFETY: proc_handle is a valid process handle owned by `_proc`.
    let ok = unsafe { OpenProcessToken(proc_handle, TOKEN_QUERY, &mut token_handle) };
    if ok == 0 {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!(
                "OpenProcessToken failed while verifying server owner SID for pid={pid}: {}",
                io::Error::last_os_error()
            ),
        });
    }
    let _token = OwnedHandle(token_handle);
    query_token_user_sid_string(token_handle)
}

/// Verifies that `pid` belongs to a non-Session-0 interactive Windows session and returns its session ID.
pub fn verify_interactive_session(pid: u32) -> Result<u32, IpcError> {
    let mut session_id: u32 = 0;
    // SAFETY: Standard Win32 query for process session ID.
    let ok = unsafe { ProcessIdToSessionId(pid, &mut session_id) };
    if ok == 0 {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!(
                "ProcessIdToSessionId failed for pid={pid}: {}",
                io::Error::last_os_error()
            ),
        });
    }
    if session_id == 0 {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!("pid={pid} is running in non-interactive Session 0"),
        });
    }
    // Check that an active console session exists (non-headless interactive environment check).
    // SAFETY: Parameterless Win32 query.
    let active_console = unsafe { WTSGetActiveConsoleSessionId() };
    if active_console == NO_ACTIVE_CONSOLE_SESSION {
        return Err(IpcError::UnauthorizedPeer {
            reason: "no active interactive console session available".to_string(),
        });
    }
    Ok(session_id)
}

fn build_owner_only_security_descriptor(
    owner_sid: &str,
) -> Result<OwnedSecurityDescriptor, IpcError> {
    // Protected DACL granting Generic All ONLY to the exact owner SID.
    // Falls back to OW only if caller passed an empty string (already rejected earlier).
    let sddl = format!("D:P(A;;GA;;;{owner_sid})");
    let wide = to_wide_null(&sddl);
    let mut sd: PSECURITY_DESCRIPTOR = null_mut();
    // SAFETY: wide is NUL-terminated UTF-16; Windows allocates `sd` via LocalAlloc.
    let ok = unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            wide.as_ptr(),
            SDDL_REVISION_1,
            &mut sd,
            null_mut(),
        )
    };
    if ok == 0 || sd.is_null() {
        return Err(IpcError::Io(io::Error::last_os_error()));
    }
    Ok(OwnedSecurityDescriptor(sd))
}

/// Connected Windows Named Pipe stream implementing `IpcTransport`.
pub struct WindowsPipeStream {
    handle: OwnedHandle,
    peer_pid: u32,
    is_server_side: bool,
}

impl WindowsPipeStream {
    fn read_exact_bytes(&self, buf: &mut [u8]) -> Result<(), IpcError> {
        let mut offset = 0usize;
        while offset < buf.len() {
            let mut bytes_read: u32 = 0;
            let remaining = (buf.len() - offset).min(u32::MAX as usize) as u32;
            // SAFETY: handle is valid; slice bounds are verified.
            let ok = unsafe {
                ReadFile(
                    self.handle.0,
                    buf[offset..].as_mut_ptr(),
                    remaining,
                    &mut bytes_read,
                    null_mut(),
                )
            };
            if ok == 0 {
                let err = unsafe { GetLastError() };
                if err == ERROR_BROKEN_PIPE {
                    if offset == 0 {
                        return Err(IpcError::Closed);
                    }
                    return Err(IpcError::TruncatedFrame {
                        expected: buf.len(),
                        actual: offset,
                    });
                }
                return Err(IpcError::Io(io::Error::from_raw_os_error(err as i32)));
            }
            if bytes_read == 0 {
                if offset == 0 {
                    return Err(IpcError::Closed);
                }
                return Err(IpcError::TruncatedFrame {
                    expected: buf.len(),
                    actual: offset,
                });
            }
            offset += bytes_read as usize;
        }
        Ok(())
    }

    fn write_all_bytes(&self, buf: &[u8]) -> Result<(), IpcError> {
        let mut offset = 0usize;
        while offset < buf.len() {
            let mut bytes_written: u32 = 0;
            let remaining = (buf.len() - offset).min(u32::MAX as usize) as u32;
            // SAFETY: handle is valid; slice bounds are verified.
            let ok = unsafe {
                WriteFile(
                    self.handle.0,
                    buf[offset..].as_ptr(),
                    remaining,
                    &mut bytes_written,
                    null_mut(),
                )
            };
            if ok == 0 {
                let err = unsafe { GetLastError() };
                if err == ERROR_BROKEN_PIPE {
                    return Err(IpcError::Closed);
                }
                return Err(IpcError::Io(io::Error::from_raw_os_error(err as i32)));
            }
            offset += bytes_written as usize;
        }
        // SAFETY: handle is valid.
        unsafe {
            FlushFileBuffers(self.handle.0);
        }
        Ok(())
    }
}

impl IpcTransport for WindowsPipeStream {
    fn send_raw_frame(&mut self, frame: &[u8]) -> Result<(), IpcError> {
        if frame.len() < FRAME_HEADER_BYTES {
            return Err(IpcError::TruncatedFrame {
                expected: FRAME_HEADER_BYTES,
                actual: frame.len(),
            });
        }
        if frame.len() > MAX_FRAME_BYTES + FRAME_HEADER_BYTES {
            return Err(IpcError::FrameTooLarge {
                len: frame.len() - FRAME_HEADER_BYTES,
                max: MAX_FRAME_BYTES,
            });
        }
        self.write_all_bytes(frame)
    }

    fn recv_raw_frame(&mut self) -> Result<Vec<u8>, IpcError> {
        let mut header = [0u8; FRAME_HEADER_BYTES];
        self.read_exact_bytes(&mut header)?;
        let payload_len = u32::from_le_bytes(header) as usize;
        if payload_len == 0 {
            return Err(IpcError::ZeroLengthFrame);
        }
        if payload_len > MAX_FRAME_BYTES {
            return Err(IpcError::FrameTooLarge {
                len: payload_len,
                max: MAX_FRAME_BYTES,
            });
        }
        let mut frame = vec![0u8; FRAME_HEADER_BYTES + payload_len];
        frame[..FRAME_HEADER_BYTES].copy_from_slice(&header);
        self.read_exact_bytes(&mut frame[FRAME_HEADER_BYTES..])?;
        Ok(frame)
    }

    fn try_recv_raw_frame(&mut self) -> Result<Option<Vec<u8>>, IpcError> {
        let mut avail: u32 = 0;
        // SAFETY: Non-blocking peek into the pipe buffer.
        let ok = unsafe {
            PeekNamedPipe(
                self.handle.0,
                null_mut(),
                0,
                null_mut(),
                &mut avail,
                null_mut(),
            )
        };
        if ok == 0 {
            let err = unsafe { GetLastError() };
            if err == ERROR_BROKEN_PIPE {
                return Err(IpcError::Closed);
            }
            return Err(IpcError::Io(io::Error::from_raw_os_error(err as i32)));
        }
        if (avail as usize) < FRAME_HEADER_BYTES {
            return Ok(None);
        }
        self.recv_raw_frame().map(Some)
    }

    fn peer_pid(&self) -> Result<u32, IpcError> {
        Ok(self.peer_pid)
    }

    fn close(&mut self) -> Result<(), IpcError> {
        if self.is_server_side && self.handle.0 != 0 && self.handle.0 != INVALID_HANDLE_VALUE {
            // SAFETY: Valid server pipe handle.
            unsafe {
                DisconnectNamedPipe(self.handle.0);
            }
        }
        if self.handle.0 != 0 && self.handle.0 != INVALID_HANDLE_VALUE {
            // SAFETY: Valid handle; mark as 0 so Drop does not double-close.
            unsafe {
                CloseHandle(self.handle.0);
            }
            self.handle.0 = 0;
        }
        Ok(())
    }
}

/// Windows Named Pipe server bound exclusively to the current OS user SID and interactive session.
///
/// Uses a multi-instance accept pattern (`MAX_PIPE_INSTANCES = 8`): the first instance is created
/// with `FILE_FLAG_FIRST_PIPE_INSTANCE` (anti-pipe-squatting), and every subsequent listening
/// instance is created immediately upon accepting a client with the identical owner-only DACL and
/// `PIPE_REJECT_REMOTE_CLIENTS` so there is zero TOCTOU pipe-squatting gap and a stalled client
/// can never starve an `EmergencyStop` preemption connection.
pub struct WindowsPipeServer {
    pipe_name: String,
    user_sid: String,
    server_session_id: u32,
    pending_handle: Option<OwnedHandle>,
}

impl WindowsPipeServer {
    fn create_pipe_instance(
        pipe_name: &str,
        user_sid: &str,
        first_instance: bool,
    ) -> Result<OwnedHandle, IpcError> {
        let sd = build_owner_only_security_descriptor(user_sid)?;
        let sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: 0,
        };
        let open_mode = if first_instance {
            PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE
        } else {
            PIPE_ACCESS_DUPLEX
        };
        let wide_name = to_wide_null(pipe_name);
        // SAFETY: All pointers and parameters are valid for CreateNamedPipeW.
        let handle = unsafe {
            CreateNamedPipeW(
                wide_name.as_ptr(),
                open_mode,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                MAX_PIPE_INSTANCES,
                PIPE_BUFFER_BYTES,
                PIPE_BUFFER_BYTES,
                0,
                &sa,
            )
        };
        if handle == INVALID_HANDLE_VALUE || handle == 0 {
            let err = unsafe { GetLastError() };
            if first_instance && (err == ERROR_ACCESS_DENIED || err == ERROR_PIPE_BUSY) {
                return Err(IpcError::PipeAlreadyExists(pipe_name.to_owned()));
            }
            return Err(IpcError::Io(io::Error::from_raw_os_error(err as i32)));
        }
        Ok(OwnedHandle(handle))
    }

    /// Creates the first instance of the user- and session-scoped Named Pipe with:
    /// - `FILE_FLAG_FIRST_PIPE_INSTANCE` (anti-pipe-squatting)
    /// - `PIPE_REJECT_REMOTE_CLIENTS`
    /// - `nMaxInstances = 8` (allowing concurrent clients & EmergencyStop preemption)
    /// - Protected owner-SID DACL (`SECURITY_ATTRIBUTES` + `SECURITY_DESCRIPTOR`)
    /// - Non-Session-0 interactive session verification
    pub fn bind_current_user() -> Result<Self, IpcError> {
        let current_pid = unsafe { GetCurrentProcessId() };
        let session_id = verify_interactive_session(current_pid)?;
        let user_sid = current_user_sid_string()?;
        let pipe_name = derive_scoped_pipe_name(&user_sid, session_id)?;
        let handle = Self::create_pipe_instance(&pipe_name, &user_sid, true)?;

        Ok(Self {
            pipe_name,
            user_sid,
            server_session_id: session_id,
            pending_handle: Some(handle),
        })
    }

    pub fn pipe_name(&self) -> &str {
        &self.pipe_name
    }

    /// Waits for a client connection, immediately prepares the next listening pipe instance
    /// (zero TOCTOU gap), verifies the peer PID via `GetNamedPipeClientProcessId`, and verifies
    /// the peer is in the same non-Session-0 interactive session.
    pub fn accept(&mut self) -> Result<WindowsPipeStream, IpcError> {
        let handle = match self.pending_handle.take() {
            Some(h) => h,
            None => Self::create_pipe_instance(&self.pipe_name, &self.user_sid, false)?,
        };

        // SAFETY: handle is a valid server pipe instance.
        let connected = unsafe { ConnectNamedPipe(handle.0, null_mut()) };
        if connected == 0 {
            let err = unsafe { GetLastError() };
            if err != ERROR_PIPE_CONNECTED {
                // Prepare a fresh listening instance before returning the transient error.
                self.pending_handle =
                    Self::create_pipe_instance(&self.pipe_name, &self.user_sid, false).ok();
                return Err(IpcError::Io(io::Error::from_raw_os_error(err as i32)));
            }
        }

        // Immediately create the next listening pipe instance BEFORE handing off the accepted
        // stream so there is zero pipe-squatting TOCTOU gap and concurrent clients (including
        // EmergencyStop preemption) are never starved by an already-connected peer.
        self.pending_handle =
            Self::create_pipe_instance(&self.pipe_name, &self.user_sid, false).ok();

        let mut client_pid: u32 = 0;
        // SAFETY: handle is connected.
        let ok = unsafe { GetNamedPipeClientProcessId(handle.0, &mut client_pid) };
        if ok == 0 || client_pid == 0 {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "GetNamedPipeClientProcessId failed: {}",
                    io::Error::last_os_error()
                ),
            });
        }

        let client_session_id = verify_interactive_session(client_pid)?;
        if client_session_id != self.server_session_id {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "peer session mismatch: server_session={}, client_session={}",
                    self.server_session_id, client_session_id
                ),
            });
        }

        Ok(WindowsPipeStream {
            handle,
            peer_pid: client_pid,
            is_server_side: true,
        })
    }
}

/// Windows Named Pipe client connecting to the current user's scoped device IPC pipe.
pub struct WindowsPipeClient;

impl WindowsPipeClient {
    /// Connects to the current user's interactive-session Named Pipe with `SECURITY_IDENTIFICATION`
    /// and verifies the server PID belongs to the same non-Session-0 interactive session.
    pub fn connect_current_user() -> Result<WindowsPipeStream, IpcError> {
        let current_pid = unsafe { GetCurrentProcessId() };
        let client_session_id = verify_interactive_session(current_pid)?;
        let user_sid = current_user_sid_string()?;
        let pipe_name = derive_scoped_pipe_name(&user_sid, client_session_id)?;
        let wide_name = to_wide_null(&pipe_name);

        // SAFETY: All parameters are valid for CreateFileW.
        let handle = unsafe {
            CreateFileW(
                wide_name.as_ptr(),
                GENERIC_READ | GENERIC_WRITE,
                0,
                null(),
                OPEN_EXISTING,
                SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION,
                0,
            )
        };
        if handle == INVALID_HANDLE_VALUE || handle == 0 {
            return Err(IpcError::Io(io::Error::last_os_error()));
        }
        let owned = OwnedHandle(handle);

        let mut server_pid: u32 = 0;
        // SAFETY: owned.0 is a valid connected client pipe handle.
        let ok = unsafe { GetNamedPipeServerProcessId(owned.0, &mut server_pid) };
        if ok == 0 || server_pid == 0 {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "GetNamedPipeServerProcessId failed: {}",
                    io::Error::last_os_error()
                ),
            });
        }
        let server_session_id = verify_interactive_session(server_pid)?;
        if server_session_id != client_session_id {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "server session mismatch: client_session={}, server_session={}",
                    client_session_id, server_session_id
                ),
            });
        }

        // Verify the pipe server process is owned by the exact same OS user SID (defense against
        // cross-user pipe squatting before sending any handshake or token material).
        let server_owner_sid = process_owner_sid_string(server_pid)?;
        if server_owner_sid != user_sid {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "server owner SID mismatch: expected current user SID, got different owner for pid={server_pid}"
                ),
            });
        }

        Ok(WindowsPipeStream {
            handle: owned,
            peer_pid: server_pid,
            is_server_side: false,
        })
    }
}
