//! R6 Windows Per-User Lifecycle Manager & Interactive Session Guard.
//!
//! Enforces:
//! - Default-off `LifecycleMode::UiOnly`: zero service process, zero Named Pipe, zero WSS, zero sidecar.
//! - `Unified` and `Headless` modes with explicit opt-in background persistence after GUI close.
//! - Explicit opt-in per-user login startup via Windows `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
//!   (explicitly user-removable; NEVER Session 0 / SYSTEM service / HKLM).
//! - `InteractiveSessionGuard`: rejects GUI automation when session is non-interactive (Session 0),
//!   locked, RDP-disconnected, or on the UAC secure desktop.
//! - Restart invariants: preserves `Stopped` and `Revoked` across restarts and NEVER auto-retries
//!   unresolved `UNKNOWN` side effects on restart.

use crate::dto::ServiceError;
use aiagent_device_ipc::LifecycleMode;
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::sync::{Arc, Mutex};

/// Windows HKCU Run registry subkey for per-user login startup (NEVER HKLM or SCM service).
pub const WINDOWS_HKCU_RUN_SUBKEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
/// Value name registered under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`.
pub const WINDOWS_HKCU_RUN_VALUE_NAME: &str = "AiAgentDeviceService";

/// Per-user lifecycle configuration persisted alongside service state.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LifecycleConfig {
    pub mode: LifecycleMode,
    /// Opt-in: keep device service running after the desktop UI shell closes (only applies in `Unified`).
    pub persist_in_background_on_ui_close: bool,
    /// Opt-in: register per-user HKCU Run entry at Windows login (explicitly user-removable).
    pub autostart_on_login: bool,
}

impl Default for LifecycleConfig {
    fn default() -> Self {
        Self {
            mode: LifecycleMode::UiOnly,
            persist_in_background_on_ui_close: false,
            autostart_on_login: false,
        }
    }
}

/// Action returned by `LifecycleManager::on_ui_closed`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LifecycleAction {
    /// Terminate the local device service and close Named Pipe + WSS connections.
    ShutdownService,
    /// Continue running in the background (headless or explicitly opted-in background persistence).
    KeepRunningInBackground,
}

/// Abstraction over per-user login autostart registration (Windows HKCU Run in production,
/// deterministic in-memory store for cross-platform tests).
pub trait AutostartBackend: Send + Sync {
    /// Registers a per-user login startup command (HKCU Run only; never Session 0 / SYSTEM).
    fn set_user_login_entry(
        &self,
        value_name: &str,
        command_line: &str,
    ) -> Result<(), ServiceError>;
    /// Explicitly removes the per-user login startup entry (idempotent if already absent).
    fn remove_user_login_entry(&self, value_name: &str) -> Result<(), ServiceError>;
    /// Returns the currently registered command line if present.
    fn query_user_login_entry(&self, value_name: &str) -> Result<Option<String>, ServiceError>;
}

/// Deterministic in-memory `AutostartBackend` for cross-platform unit/integration testing.
#[derive(Default)]
pub struct InMemoryAutostartBackend {
    entry: Mutex<Option<(String, String)>>,
}

impl InMemoryAutostartBackend {
    pub fn new() -> Self {
        Self::default()
    }
}

impl AutostartBackend for InMemoryAutostartBackend {
    fn set_user_login_entry(
        &self,
        value_name: &str,
        command_line: &str,
    ) -> Result<(), ServiceError> {
        let mut guard = self.entry.lock().map_err(|_| {
            ServiceError::fatal("AUTOSTART_LOCK_POISONED", "autostart mutex poisoned")
        })?;
        *guard = Some((value_name.to_owned(), command_line.to_owned()));
        Ok(())
    }

    fn remove_user_login_entry(&self, value_name: &str) -> Result<(), ServiceError> {
        let mut guard = self.entry.lock().map_err(|_| {
            ServiceError::fatal("AUTOSTART_LOCK_POISONED", "autostart mutex poisoned")
        })?;
        if guard.as_ref().is_some_and(|(k, _)| k == value_name) {
            *guard = None;
        }
        Ok(())
    }

    fn query_user_login_entry(&self, value_name: &str) -> Result<Option<String>, ServiceError> {
        let guard = self.entry.lock().map_err(|_| {
            ServiceError::fatal("AUTOSTART_LOCK_POISONED", "autostart mutex poisoned")
        })?;
        Ok(guard
            .as_ref()
            .filter(|(k, _)| k == value_name)
            .map(|(_, v)| v.clone()))
    }
}

/// Non-Windows production autostart backend that fails closed on enable and succeeds cleanly on remove.
#[cfg(not(target_os = "windows"))]
#[derive(Default)]
pub struct PlatformAutostartBackend;

#[cfg(not(target_os = "windows"))]
impl AutostartBackend for PlatformAutostartBackend {
    fn set_user_login_entry(
        &self,
        _value_name: &str,
        _command_line: &str,
    ) -> Result<(), ServiceError> {
        Err(ServiceError::recoverable(
            "AUTOSTART_WINDOWS_ONLY",
            "per-user HKCU login autostart is only supported on Windows",
        ))
    }

    fn remove_user_login_entry(&self, _value_name: &str) -> Result<(), ServiceError> {
        Ok(())
    }

    fn query_user_login_entry(&self, _value_name: &str) -> Result<Option<String>, ServiceError> {
        Ok(None)
    }
}

/// Production Windows per-user HKCU Run registry backend.
///
/// Strictly writes ONLY to `HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run`.
/// Refuses execution from Session 0 and NEVER touches `HKLM` or Windows Service Control Manager.
#[cfg(target_os = "windows")]
#[derive(Default)]
pub struct PlatformAutostartBackend;

#[cfg(target_os = "windows")]
impl PlatformAutostartBackend {
    fn to_wide_null(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn ensure_not_session_zero() -> Result<(), ServiceError> {
        use windows_sys::Win32::System::RemoteDesktop::ProcessIdToSessionId;
        use windows_sys::Win32::System::Threading::GetCurrentProcessId;

        let pid = unsafe { GetCurrentProcessId() };
        let mut session_id: u32 = 0;
        let ok = unsafe { ProcessIdToSessionId(pid, &mut session_id) };
        if ok == 0 || session_id == 0 {
            return Err(ServiceError::fatal(
                "SESSION_ZERO_FORBIDDEN",
                "aiagent-device must run in a per-user interactive session, never Session 0",
            ));
        }
        Ok(())
    }
}

#[cfg(target_os = "windows")]
impl AutostartBackend for PlatformAutostartBackend {
    fn set_user_login_entry(
        &self,
        value_name: &str,
        command_line: &str,
    ) -> Result<(), ServiceError> {
        use windows_sys::Win32::Foundation::ERROR_SUCCESS;
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegOpenKeyExW, RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_SET_VALUE,
            REG_SZ,
        };

        Self::ensure_not_session_zero()?;
        let subkey = Self::to_wide_null(WINDOWS_HKCU_RUN_SUBKEY);
        let mut hkey: HKEY = 0;
        let status = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                subkey.as_ptr(),
                0,
                KEY_SET_VALUE,
                &mut hkey,
            )
        };
        if status != ERROR_SUCCESS {
            return Err(ServiceError::recoverable(
                "HKCU_RUN_OPEN_FAILED",
                format!("failed to open HKCU Run key (win32 error {status})"),
            ));
        }

        let wide_name = Self::to_wide_null(value_name);
        let wide_val = Self::to_wide_null(command_line);
        let byte_len = (wide_val.len() * std::mem::size_of::<u16>()) as u32;
        let set_status = unsafe {
            RegSetValueExW(
                hkey,
                wide_name.as_ptr(),
                0,
                REG_SZ,
                wide_val.as_ptr().cast::<u8>(),
                byte_len,
            )
        };
        unsafe {
            RegCloseKey(hkey);
        }
        if set_status != ERROR_SUCCESS {
            return Err(ServiceError::recoverable(
                "HKCU_RUN_WRITE_FAILED",
                format!("failed to write HKCU Run value (win32 error {set_status})"),
            ));
        }
        Ok(())
    }

    fn remove_user_login_entry(&self, value_name: &str) -> Result<(), ServiceError> {
        use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegDeleteValueW, RegOpenKeyExW, HKEY, HKEY_CURRENT_USER, KEY_SET_VALUE,
        };

        let subkey = Self::to_wide_null(WINDOWS_HKCU_RUN_SUBKEY);
        let mut hkey: HKEY = 0;
        let status = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                subkey.as_ptr(),
                0,
                KEY_SET_VALUE,
                &mut hkey,
            )
        };
        if status == ERROR_FILE_NOT_FOUND {
            return Ok(());
        }
        if status != ERROR_SUCCESS {
            return Err(ServiceError::recoverable(
                "HKCU_RUN_OPEN_FAILED",
                format!("failed to open HKCU Run key for removal (win32 error {status})"),
            ));
        }

        let wide_name = Self::to_wide_null(value_name);
        let del_status = unsafe { RegDeleteValueW(hkey, wide_name.as_ptr()) };
        unsafe {
            RegCloseKey(hkey);
        }
        if del_status != ERROR_SUCCESS && del_status != ERROR_FILE_NOT_FOUND {
            return Err(ServiceError::recoverable(
                "HKCU_RUN_DELETE_FAILED",
                format!("failed to remove HKCU Run value (win32 error {del_status})"),
            ));
        }
        Ok(())
    }

    fn query_user_login_entry(&self, value_name: &str) -> Result<Option<String>, ServiceError> {
        use std::ffi::OsString;
        use std::os::windows::ffi::OsStringExt;
        use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE,
            REG_SZ,
        };

        let subkey = Self::to_wide_null(WINDOWS_HKCU_RUN_SUBKEY);
        let mut hkey: HKEY = 0;
        let status = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                subkey.as_ptr(),
                0,
                KEY_QUERY_VALUE,
                &mut hkey,
            )
        };
        if status == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        if status != ERROR_SUCCESS {
            return Err(ServiceError::recoverable(
                "HKCU_RUN_QUERY_FAILED",
                format!("failed to open HKCU Run key (win32 error {status})"),
            ));
        }

        let wide_name = Self::to_wide_null(value_name);
        let mut reg_type: u32 = 0;
        let mut byte_len: u32 = 0;
        let probe_status = unsafe {
            RegQueryValueExW(
                hkey,
                wide_name.as_ptr(),
                std::ptr::null_mut(),
                &mut reg_type,
                std::ptr::null_mut(),
                &mut byte_len,
            )
        };
        if probe_status == ERROR_FILE_NOT_FOUND {
            unsafe {
                RegCloseKey(hkey);
            }
            return Ok(None);
        }
        if probe_status != ERROR_SUCCESS || reg_type != REG_SZ || byte_len == 0 {
            unsafe {
                RegCloseKey(hkey);
            }
            return Ok(None);
        }

        let mut buf = vec![0u16; (byte_len as usize).div_ceil(2)];
        let read_status = unsafe {
            RegQueryValueExW(
                hkey,
                wide_name.as_ptr(),
                std::ptr::null_mut(),
                &mut reg_type,
                buf.as_mut_ptr().cast::<u8>(),
                &mut byte_len,
            )
        };
        unsafe {
            RegCloseKey(hkey);
        }
        if read_status != ERROR_SUCCESS {
            return Ok(None);
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let val = OsString::from_wide(&buf[..end])
            .to_string_lossy()
            .into_owned();
        Ok(Some(val))
    }
}

/// Manages per-user lifecycle mode (`UiOnly` default-off, `Unified`, `Headless`),
/// background persistence after UI close, and opt-in HKCU login autostart.
pub struct LifecycleManager {
    config: LifecycleConfig,
    autostart_backend: Arc<dyn AutostartBackend>,
    executable_path: Option<std::path::PathBuf>,
    ui_attached: bool,
}

impl LifecycleManager {
    /// Creates a `LifecycleManager` in the safe default-off `UiOnly` mode.
    pub fn new_default_platform() -> Self {
        Self::new(
            LifecycleConfig::default(),
            Arc::new(PlatformAutostartBackend),
            std::env::current_exe().ok(),
        )
    }

    pub fn new(
        config: LifecycleConfig,
        autostart_backend: Arc<dyn AutostartBackend>,
        executable_path: Option<std::path::PathBuf>,
    ) -> Self {
        Self {
            config,
            autostart_backend,
            executable_path,
            ui_attached: false,
        }
    }

    pub fn config(&self) -> &LifecycleConfig {
        &self.config
    }

    pub fn mode(&self) -> LifecycleMode {
        self.config.mode
    }

    /// Default-off invariant: `UiOnly` NEVER spawns a process, binds Named Pipe, opens WSS, or launches sidecars.
    pub fn should_spawn_service(&self) -> bool {
        !matches!(self.config.mode, LifecycleMode::UiOnly)
    }

    pub fn should_bind_ipc_pipe(&self) -> bool {
        !matches!(self.config.mode, LifecycleMode::UiOnly)
    }

    pub fn should_connect_wss(&self) -> bool {
        !matches!(self.config.mode, LifecycleMode::UiOnly)
    }

    pub fn should_launch_sidecar(&self) -> bool {
        !matches!(self.config.mode, LifecycleMode::UiOnly)
    }

    pub fn mark_ui_attached(&mut self) {
        self.ui_attached = true;
    }

    pub fn is_ui_attached(&self) -> bool {
        self.ui_attached
    }

    /// Determines whether the service should shut down or stay resident when the desktop GUI closes.
    pub fn on_ui_closed(&mut self) -> LifecycleAction {
        self.ui_attached = false;
        match self.config.mode {
            LifecycleMode::UiOnly => LifecycleAction::ShutdownService,
            LifecycleMode::Headless => LifecycleAction::KeepRunningInBackground,
            LifecycleMode::Unified => {
                if self.config.persist_in_background_on_ui_close {
                    LifecycleAction::KeepRunningInBackground
                } else {
                    LifecycleAction::ShutdownService
                }
            }
        }
    }

    /// Updates lifecycle mode and opt-in HKCU login startup.
    ///
    /// Security invariants:
    /// - `UiOnly` cannot enable `autostart_on_login` (rejected fail-closed).
    /// - Disabling `autostart_on_login` or switching to `UiOnly` explicitly removes the HKCU Run entry.
    pub fn configure(
        &mut self,
        mode: LifecycleMode,
        autostart_on_login: bool,
        persist_in_background_on_ui_close: bool,
    ) -> Result<LifecycleConfig, ServiceError> {
        if mode == LifecycleMode::UiOnly && autostart_on_login {
            return Err(ServiceError::recoverable(
                "AUTOSTART_DISALLOWED_IN_UI_ONLY",
                "login autostart cannot be enabled while lifecycle mode is ui_only",
            ));
        }

        if autostart_on_login {
            let exe = self.executable_path.as_deref().ok_or_else(|| {
                ServiceError::recoverable(
                    "EXECUTABLE_PATH_UNAVAILABLE",
                    "cannot register login autostart without a resolved executable path",
                )
            })?;
            let cmd = format_autostart_command(exe, mode)?;
            self.autostart_backend
                .set_user_login_entry(WINDOWS_HKCU_RUN_VALUE_NAME, &cmd)?;
        } else {
            self.autostart_backend
                .remove_user_login_entry(WINDOWS_HKCU_RUN_VALUE_NAME)?;
        }

        self.config = LifecycleConfig {
            mode,
            persist_in_background_on_ui_close: if mode == LifecycleMode::UiOnly {
                false
            } else {
                persist_in_background_on_ui_close
            },
            autostart_on_login,
        };
        Ok(self.config.clone())
    }

    pub fn query_registered_autostart(&self) -> Result<Option<String>, ServiceError> {
        self.autostart_backend
            .query_user_login_entry(WINDOWS_HKCU_RUN_VALUE_NAME)
    }
}

fn format_autostart_command(exe_path: &Path, mode: LifecycleMode) -> Result<String, ServiceError> {
    let exe_str = exe_path.to_str().ok_or_else(|| {
        ServiceError::recoverable(
            "INVALID_EXECUTABLE_PATH",
            "executable path is not valid UTF-8",
        )
    })?;
    if exe_str.trim().is_empty() || exe_str.chars().any(char::is_control) || exe_str.contains('"') {
        return Err(ServiceError::recoverable(
            "INVALID_EXECUTABLE_PATH",
            "executable path contains invalid characters",
        ));
    }
    let flag = match mode {
        LifecycleMode::Headless => "--mode headless",
        LifecycleMode::Unified => "--mode unified",
        LifecycleMode::UiOnly => {
            return Err(ServiceError::recoverable(
                "AUTOSTART_DISALLOWED_IN_UI_ONLY",
                "cannot format autostart command for ui_only mode",
            ))
        }
    };
    Ok(format!("\"{exe_str}\" {flag}"))
}

/// Observed state of the current Windows desktop session.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InteractiveSessionState {
    /// Active, unlocked interactive user desktop (`Default`).
    Interactive,
    /// Non-interactive Session 0 (Windows service / headless daemon without desktop).
    NonInteractiveSessionZero,
    /// User workstation is locked or on Winlogon lock screen.
    SessionLocked,
    /// UAC elevation prompt secure desktop is active.
    UacSecureDesktop,
    /// Remote Desktop (RDP) session is disconnected/detached.
    RdpDisconnected,
}

/// Probe interface for inspecting whether the current OS desktop session is interactive and unlocked.
pub trait InteractiveSessionProbe: Send + Sync {
    fn probe_session_state(&self) -> InteractiveSessionState;
}

/// Mutable probe for deterministic cross-platform tests (e.g., simulating lock / UAC / RDP transitions).
pub struct AtomicSessionProbe {
    state: Mutex<InteractiveSessionState>,
}

impl AtomicSessionProbe {
    pub fn new(initial: InteractiveSessionState) -> Self {
        Self {
            state: Mutex::new(initial),
        }
    }

    pub fn set_state(&self, next: InteractiveSessionState) {
        if let Ok(mut g) = self.state.lock() {
            *g = next;
        }
    }
}

impl InteractiveSessionProbe for AtomicSessionProbe {
    fn probe_session_state(&self) -> InteractiveSessionState {
        self.state
            .lock()
            .map(|g| *g)
            .unwrap_or(InteractiveSessionState::NonInteractiveSessionZero)
    }
}

/// OS-native interactive session probe.
#[derive(Default)]
pub struct OsInteractiveSessionProbe;

#[cfg(not(target_os = "windows"))]
impl InteractiveSessionProbe for OsInteractiveSessionProbe {
    fn probe_session_state(&self) -> InteractiveSessionState {
        // Non-Windows platforms do not host a Windows interactive desktop session.
        InteractiveSessionState::NonInteractiveSessionZero
    }
}

#[cfg(target_os = "windows")]
impl InteractiveSessionProbe for OsInteractiveSessionProbe {
    fn probe_session_state(&self) -> InteractiveSessionState {
        use std::ffi::OsString;
        use std::os::windows::ffi::OsStringExt;
        use std::ptr::null_mut;
        use windows_sys::Win32::Foundation::{GetLastError, ERROR_ACCESS_DENIED};
        use windows_sys::Win32::System::RemoteDesktop::{
            ProcessIdToSessionId, WTSActive, WTSConnectState, WTSFreeMemory,
            WTSGetActiveConsoleSessionId, WTSQuerySessionInformationW, WTS_CONNECTSTATE_CLASS,
            WTS_CURRENT_SERVER_HANDLE,
        };
        use windows_sys::Win32::System::StationsAndDesktops::{
            CloseDesktop, GetUserObjectInformationW, OpenInputDesktop, UOI_NAME,
        };
        use windows_sys::Win32::System::Threading::GetCurrentProcessId;

        const DESKTOP_READOBJECTS: u32 = 0x0001;
        const NO_ACTIVE_CONSOLE_SESSION: u32 = 0xFFFF_FFFF;

        let pid = unsafe { GetCurrentProcessId() };
        let mut session_id: u32 = 0;
        let ok = unsafe { ProcessIdToSessionId(pid, &mut session_id) };
        if ok == 0 || session_id == 0 {
            return InteractiveSessionState::NonInteractiveSessionZero;
        }

        // Query WTSConnectState for the current session to detect disconnected RDP sessions
        // reliably (even when another console session is active).
        let mut wts_buf: *mut u16 = null_mut();
        let mut wts_bytes: u32 = 0;
        let wts_ok = unsafe {
            WTSQuerySessionInformationW(
                WTS_CURRENT_SERVER_HANDLE,
                session_id,
                WTSConnectState,
                &mut wts_buf,
                &mut wts_bytes,
            )
        };
        if wts_ok != 0 && !wts_buf.is_null() {
            let connect_state =
                if (wts_bytes as usize) >= std::mem::size_of::<WTS_CONNECTSTATE_CLASS>() {
                    Some(unsafe { *(wts_buf.cast::<WTS_CONNECTSTATE_CLASS>()) })
                } else {
                    None
                };
            unsafe {
                WTSFreeMemory(wts_buf.cast());
            }
            if let Some(state) = connect_state {
                if state != WTSActive {
                    return InteractiveSessionState::RdpDisconnected;
                }
            }
        } else {
            let active_console = unsafe { WTSGetActiveConsoleSessionId() };
            if active_console == NO_ACTIVE_CONSOLE_SESSION {
                return InteractiveSessionState::RdpDisconnected;
            }
        }

        let hdesk = unsafe { OpenInputDesktop(0, 0, DESKTOP_READOBJECTS) };
        if hdesk == 0 {
            let err = unsafe { GetLastError() };
            if err == ERROR_ACCESS_DENIED {
                return InteractiveSessionState::UacSecureDesktop;
            }
            return InteractiveSessionState::SessionLocked;
        }

        let mut buf = [0u16; 128];
        let mut needed: u32 = 0;
        let got_name = unsafe {
            GetUserObjectInformationW(
                hdesk,
                UOI_NAME,
                buf.as_mut_ptr().cast(),
                (buf.len() * std::mem::size_of::<u16>()) as u32,
                &mut needed,
            )
        };
        unsafe {
            CloseDesktop(hdesk);
        }
        if got_name == 0 {
            return InteractiveSessionState::SessionLocked;
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let name = OsString::from_wide(&buf[..end])
            .to_string_lossy()
            .to_ascii_lowercase();
        if name == "default" {
            InteractiveSessionState::Interactive
        } else if name.contains("winlogon") {
            InteractiveSessionState::SessionLocked
        } else {
            InteractiveSessionState::UacSecureDesktop
        }
    }
}

/// Guard enforcing interactive-session requirements for GUI automation and restart safety invariants.
pub struct InteractiveSessionGuard {
    probe: Arc<dyn InteractiveSessionProbe>,
}

impl InteractiveSessionGuard {
    pub fn os_default() -> Self {
        Self {
            probe: Arc::new(OsInteractiveSessionProbe),
        }
    }

    pub fn with_probe(probe: Arc<dyn InteractiveSessionProbe>) -> Self {
        Self { probe }
    }

    pub fn current_state(&self) -> InteractiveSessionState {
        self.probe.probe_session_state()
    }

    /// Fails closed whenever the session is non-interactive, locked, RDP-disconnected, or on UAC secure desktop.
    pub fn ensure_gui_automation_allowed(&self) -> Result<(), ServiceError> {
        match self.current_state() {
            InteractiveSessionState::Interactive => Ok(()),
            InteractiveSessionState::NonInteractiveSessionZero => Err(ServiceError::recoverable(
                "INTERACTIVE_SESSION_REQUIRED",
                "GUI automation is refused in non-interactive Session 0",
            )),
            InteractiveSessionState::SessionLocked => Err(ServiceError::recoverable(
                "SESSION_LOCKED",
                "GUI automation is refused while the workstation session is locked",
            )),
            InteractiveSessionState::UacSecureDesktop => Err(ServiceError::recoverable(
                "UAC_SECURE_DESKTOP_ACTIVE",
                "GUI automation is refused while UAC secure desktop is active",
            )),
            InteractiveSessionState::RdpDisconnected => Err(ServiceError::recoverable(
                "RDP_SESSION_DISCONNECTED",
                "GUI automation is refused while the RDP session is disconnected",
            )),
        }
    }

    /// Verifies restart invariants before auto-connecting or resuming background work:
    /// - Preserves `Stopped` and `Revoked` across restarts (never clears them automatically).
    /// - Never auto-retries unresolved `UNKNOWN` side effects on restart.
    pub fn ensure_restart_autostart_safe(
        stopped: bool,
        revoked: bool,
        unresolved_unknown_count: usize,
    ) -> Result<(), ServiceError> {
        if revoked {
            return Err(ServiceError::fatal(
                "DEVICE_REVOKED_PERSISTED",
                "revoked state is preserved across restarts; re-pair is required",
            ));
        }
        if stopped {
            return Err(ServiceError::recoverable(
                "DEVICE_STOPPED_PERSISTED",
                "emergency stop state is preserved across restarts",
            ));
        }
        if unresolved_unknown_count > 0 {
            return Err(ServiceError::recoverable(
                "UNKNOWN_OPERATIONS_NO_AUTO_RETRY",
                format!(
                    "{unresolved_unknown_count} unresolved UNKNOWN operation(s) require explicit user reconciliation; auto-retry is forbidden"
                ),
            ));
        }
        Ok(())
    }
}
