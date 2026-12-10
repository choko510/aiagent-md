//! Cross-platform bounded process execution engine with Win32 Job Object + IOCP
//! (`CREATE_SUSPENDED` -> `AssignProcessToJobObject` -> `ResumeThread` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`)
//! on Windows and process-group-isolated concurrent pipe execution on Unix.

#[cfg(windows)]
pub(crate) mod runner;
#[cfg(not(windows))]
mod unix_runner;

use crate::config::{CancelToken, DEFAULT_PROCESS_OUTPUT_BYTES, HARD_MAX_OUTPUT_BYTES};
use crate::security::{
    verify_no_reparse_ancestors, ExecSecurityError, PinnedExecutable, VerifiedExecutableHandle,
};
use std::collections::HashMap;
use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Structured error returned by [`ProcessRunner`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProcessError {
    Security(ExecSecurityError),
    ForbiddenExecutable(String),
    InvalidArgument(&'static str),
    InvalidEnvironment(&'static str),
    SpawnFailed(String),
    JobObjectFailed(String),
    Timeout,
    Cancelled,
}

impl std::fmt::Display for ProcessError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Security(e) => write!(f, "{e}"),
            Self::ForbiddenExecutable(m) => write!(f, "FORBIDDEN_EXECUTABLE: {m}"),
            Self::InvalidArgument(c) => write!(f, "INVALID_ARGUMENT: {c}"),
            Self::InvalidEnvironment(c) => write!(f, "INVALID_ENVIRONMENT: {c}"),
            Self::SpawnFailed(m) => write!(f, "SPAWN_FAILED: {m}"),
            Self::JobObjectFailed(m) => write!(f, "JOB_OBJECT_FAILED: {m}"),
            Self::Timeout => write!(f, "EXECUTION_TIMEOUT"),
            Self::Cancelled => write!(f, "EXECUTION_CANCELLED"),
        }
    }
}

impl std::error::Error for ProcessError {}

impl From<ExecSecurityError> for ProcessError {
    fn from(err: ExecSecurityError) -> Self {
        Self::Security(err)
    }
}

/// Specification for executing a verified, pinned binary with explicit argv and allowlist env.
#[derive(Clone, Debug)]
pub struct ProcessSpec {
    pub executable: PinnedExecutable,
    pub args: Vec<OsString>,
    pub cwd: PathBuf,
    /// Explicit environment allowlist (child starts with an empty environment and receives ONLY these).
    pub env_allowlist: Vec<(OsString, OsString)>,
    /// On Windows, whether to forward `SystemRoot` from host env if present (required by Win32 loader/Winsock).
    pub include_windows_system_root: bool,
    pub timeout: Duration,
    pub max_stdout_bytes: usize,
    pub max_stderr_bytes: usize,
    pub cancel: Option<CancelToken>,
}

impl ProcessSpec {
    pub fn pinned(executable: PinnedExecutable, cwd: PathBuf) -> Self {
        Self {
            executable,
            args: Vec::new(),
            cwd,
            env_allowlist: Vec::new(),
            include_windows_system_root: true,
            timeout: Duration::from_secs(30),
            max_stdout_bytes: DEFAULT_PROCESS_OUTPUT_BYTES,
            max_stderr_bytes: DEFAULT_PROCESS_OUTPUT_BYTES,
            cancel: None,
        }
    }

    pub fn arg(mut self, arg: impl AsRef<OsStr>) -> Self {
        self.args.push(arg.as_ref().to_os_string());
        self
    }

    pub fn args<I, S>(mut self, args: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: AsRef<OsStr>,
    {
        for a in args {
            self.args.push(a.as_ref().to_os_string());
        }
        self
    }

    pub fn env(mut self, key: impl AsRef<OsStr>, val: impl AsRef<OsStr>) -> Self {
        self.env_allowlist
            .push((key.as_ref().to_os_string(), val.as_ref().to_os_string()));
        self
    }

    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    pub fn max_output_bytes(mut self, max_bytes: usize) -> Self {
        let clamped = max_bytes.clamp(1024, HARD_MAX_OUTPUT_BYTES);
        self.max_stdout_bytes = clamped;
        self.max_stderr_bytes = clamped;
        self
    }

    pub fn cancel_token(mut self, token: CancelToken) -> Self {
        self.cancel = Some(token);
        self
    }
}

/// Captured result from [`ProcessRunner::run`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProcessOutput {
    pub exit_code: Option<i32>,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub timed_out: bool,
    pub cancelled: bool,
    pub reaped_helpers: usize,
}

impl ProcessOutput {
    pub fn truncated(&self) -> bool {
        self.stdout_truncated || self.stderr_truncated
    }
}

/// Rejects implicit shell interpreters and batch scripts (`.cmd`, `.bat`, `cmd.exe`, `powershell`, `pwsh`, `sh`, `bash`).
fn reject_shell_executable(path: &Path) -> Result<(), ProcessError> {
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        let low = ext.to_ascii_lowercase();
        if matches!(low.as_str(), "cmd" | "bat" | "ps1" | "vbs" | "js") {
            return Err(ProcessError::ForbiddenExecutable(format!(
                "script extension '.{low}' is forbidden without explicit shell"
            )));
        }
    }
    if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
        let low = stem.to_ascii_lowercase();
        if matches!(
            low.as_str(),
            "cmd"
                | "powershell"
                | "pwsh"
                | "wscript"
                | "cscript"
                | "mshta"
                | "sh"
                | "bash"
                | "zsh"
                | "dash"
                | "ksh"
                | "fish"
                | "ash"
        ) {
            return Err(ProcessError::ForbiddenExecutable(format!(
                "shell interpreter '{stem}' is forbidden"
            )));
        }
    }
    Ok(())
}

fn has_embedded_nul(s: &OsStr) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        s.encode_wide().any(|u| u == 0)
    }
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        s.as_bytes().contains(&0)
    }
}

fn validate_and_prepare(
    spec: &ProcessSpec,
) -> Result<
    (
        VerifiedExecutableHandle,
        PathBuf,
        HashMap<OsString, OsString>,
    ),
    ProcessError,
> {
    if spec.cancel.as_ref().is_some_and(CancelToken::is_cancelled) {
        return Err(ProcessError::Cancelled);
    }
    // Reject forbidden shells/script interpreters before opening or sealing the binary,
    // and re-check the normalized path after pinning.
    reject_shell_executable(&spec.executable.path)?;
    // Verify pinned binary SHA-256 and no reparse/symlink ancestors (also enforces absolute path -> no PATH lookup).
    let verified_exe = spec.executable.verify_and_pin()?;
    reject_shell_executable(verified_exe.path())?;

    // Verify cwd has no reparse/symlink ancestors and is a directory.
    let verified_cwd = verify_no_reparse_ancestors(&spec.cwd)?;
    if !verified_cwd.is_dir() {
        return Err(ProcessError::Security(ExecSecurityError::InvalidPath(
            "CWD_NOT_DIRECTORY",
        )));
    }

    // Validate structured argv has no embedded NULs.
    for arg in &spec.args {
        if has_embedded_nul(arg) {
            return Err(ProcessError::InvalidArgument("EMBEDDED_NUL_IN_ARG"));
        }
    }

    // Build strict allowlist environment (never inherits host credentials or API keys).
    let mut env_map: HashMap<OsString, OsString> = HashMap::new();
    if spec.include_windows_system_root {
        if let Some(sys_root) = std::env::var_os("SystemRoot") {
            env_map.insert(OsString::from("SystemRoot"), sys_root);
        }
    }
    for (k, v) in &spec.env_allowlist {
        if k.is_empty() || has_embedded_nul(k) || has_embedded_nul(v) {
            return Err(ProcessError::InvalidEnvironment("INVALID_ENV_ENTRY"));
        }
        if k.to_string_lossy().contains('=') {
            return Err(ProcessError::InvalidEnvironment("EQUALS_IN_ENV_KEY"));
        }
        env_map.insert(k.clone(), v.clone());
    }

    Ok((verified_exe, verified_cwd, env_map))
}

/// Entry point for running verified, isolated, bounded child processes.
pub struct ProcessRunner;

impl ProcessRunner {
    /// Verifies the pinned executable and cwd, spawns with strict handle/env isolation and
    /// Job Object / process-group containment, and returns bounded stdout/stderr.
    pub fn run(spec: &ProcessSpec) -> Result<ProcessOutput, ProcessError> {
        let (verified_exe, verified_cwd, env_map) = validate_and_prepare(spec)?;
        let max_out = spec.max_stdout_bytes.clamp(1024, HARD_MAX_OUTPUT_BYTES);
        let max_err = spec.max_stderr_bytes.clamp(1024, HARD_MAX_OUTPUT_BYTES);

        #[cfg(windows)]
        {
            runner::run_pinned_win32(
                &verified_exe,
                &spec.args,
                &verified_cwd,
                &env_map,
                spec.timeout,
                max_out,
                max_err,
                spec.cancel.as_ref(),
            )
        }

        #[cfg(not(windows))]
        {
            unix_runner::run_pinned_unix(
                &verified_exe,
                &spec.args,
                &verified_cwd,
                &env_map,
                spec.timeout,
                max_out,
                max_err,
                spec.cancel.as_ref(),
            )
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use tempfile::tempdir;

    /// Helper test invoked as a child process by the regression suite.
    #[test]
    fn process_runner_child_helper() {
        let Ok(mode) = std::env::var("AIAGENT_EXEC_HELPER_MODE") else {
            return;
        };
        match mode.as_str() {
            "ok" => {
                print!("stdout-ok");
                eprint!("stderr-ok");
                let _ = std::io::stdout().flush();
                let _ = std::io::stderr().flush();
            }
            "nonzero" => {
                eprint!("failing-as-requested");
                let _ = std::io::stderr().flush();
                std::process::exit(42);
            }
            "sleep" => {
                std::thread::sleep(Duration::from_secs(30));
            }
            "large" => {
                let chunk = vec![b'A'; 4096];
                for _ in 0..64 {
                    let _ = std::io::stdout().write_all(&chunk);
                }
                let err_chunk = vec![b'E'; 4096];
                for _ in 0..64 {
                    let _ = std::io::stderr().write_all(&err_chunk);
                }
                let _ = std::io::stdout().flush();
                let _ = std::io::stderr().flush();
            }
            "unicode" => {
                let val = std::env::var("AIAGENT_UNICODE_VAL").unwrap_or_default();
                let cwd = std::env::current_dir().unwrap();
                print!("{val}|{}", cwd.display());
                let _ = std::io::stdout().flush();
            }
            "env_check" => {
                let secret = std::env::var("AIAGENT_HOST_SECRET_SHOULD_NOT_LEAK").is_ok();
                let allowed = std::env::var("AIAGENT_ALLOWED_KEY").unwrap_or_default();
                print!("secret={secret}|allowed={allowed}");
                let _ = std::io::stdout().flush();
            }
            "descendant_pipe_holder" => {
                // Spawn a background grandchild inheriting stdout/stderr, then exit immediately!
                let exe = std::env::args_os()
                    .next()
                    .map(PathBuf::from)
                    .filter(|p| p.is_file())
                    .unwrap_or_else(|| std::env::current_exe().unwrap());
                let _grandchild = std::process::Command::new(exe)
                    .args([
                        "--exact",
                        "windows::tests::process_runner_child_helper",
                        "--nocapture",
                    ])
                    .env("AIAGENT_EXEC_HELPER_MODE", "sleep")
                    .stdout(std::process::Stdio::inherit())
                    .stderr(std::process::Stdio::inherit())
                    .spawn()
                    .unwrap();
                print!("primary-done");
                let _ = std::io::stdout().flush();
                std::process::exit(0);
            }
            _ => {}
        }
    }

    #[cfg(any(windows, target_os = "linux"))]
    fn self_pinned() -> PinnedExecutable {
        let exe = std::env::current_exe().unwrap().canonicalize().unwrap();
        PinnedExecutable::pin_for_test(exe).unwrap()
    }

    #[cfg(any(windows, target_os = "linux"))]
    fn helper_spec(cwd: PathBuf, mode: &str) -> ProcessSpec {
        ProcessSpec::pinned(self_pinned(), cwd)
            .args([
                "--exact",
                "windows::tests::process_runner_child_helper",
                "--nocapture",
            ])
            .env("AIAGENT_EXEC_HELPER_MODE", mode)
    }

    #[cfg(all(unix, not(target_os = "linux")))]
    #[test]
    fn non_linux_unix_process_runner_fails_closed_external_gate() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();
        let fake_bin = cwd.join("tool_bin");
        std::fs::write(&fake_bin, b"binary-placeholder").unwrap();
        let pin = PinnedExecutable::pin_for_test(fake_bin).unwrap();
        let err = ProcessRunner::run(&ProcessSpec::pinned(pin, cwd)).unwrap_err();
        assert_eq!(
            err,
            ProcessError::Security(ExecSecurityError::BinaryVerificationFailed(
                "NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE".into()
            ))
        );
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn normal_exit_and_nonzero_exit() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();

        let out = ProcessRunner::run(&helper_spec(cwd.clone(), "ok")).unwrap();
        assert_eq!(out.exit_code, Some(0));
        assert!(String::from_utf8_lossy(&out.stdout).contains("stdout-ok"));
        assert!(String::from_utf8_lossy(&out.stderr).contains("stderr-ok"));
        assert!(!out.truncated());
        assert!(!out.timed_out);
        assert!(!out.cancelled);

        let err_out = ProcessRunner::run(&helper_spec(cwd, "nonzero")).unwrap();
        assert_eq!(err_out.exit_code, Some(42));
        assert!(String::from_utf8_lossy(&err_out.stderr).contains("failing-as-requested"));
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn timeout_terminates_child_cleanly() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();
        let spec = helper_spec(cwd, "sleep").timeout(Duration::from_millis(120));
        let start = std::time::Instant::now();
        let err = ProcessRunner::run(&spec).unwrap_err();
        assert_eq!(err, ProcessError::Timeout);
        assert!(start.elapsed() < Duration::from_secs(3));
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn cancellation_aborts_running_child() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();
        let token = CancelToken::new();
        let trigger = token.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(80));
            trigger.cancel();
        });
        let spec = helper_spec(cwd, "sleep")
            .timeout(Duration::from_secs(10))
            .cancel_token(token);
        let start = std::time::Instant::now();
        let err = ProcessRunner::run(&spec).unwrap_err();
        assert_eq!(err, ProcessError::Cancelled);
        assert!(start.elapsed() < Duration::from_secs(3));
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn large_stdout_stderr_is_bounded_and_marked_truncated() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();
        let spec = helper_spec(cwd, "large").max_output_bytes(4096);
        let out = ProcessRunner::run(&spec).unwrap();
        assert_eq!(out.exit_code, Some(0));
        assert_eq!(out.stdout.len(), 4096);
        assert_eq!(out.stderr.len(), 4096);
        assert!(out.stdout_truncated);
        assert!(out.stderr_truncated);
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn descendant_holding_pipes_is_reaped_without_hanging() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();
        let spec = helper_spec(cwd, "descendant_pipe_holder").timeout(Duration::from_secs(5));
        let start = std::time::Instant::now();
        let out = ProcessRunner::run(&spec).unwrap();
        assert_eq!(out.exit_code, Some(0));
        assert!(String::from_utf8_lossy(&out.stdout).contains("primary-done"));
        assert!(
            start.elapsed() < Duration::from_secs(3),
            "descendant pipe holder should be reaped promptly"
        );
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn env_allowlist_blocks_host_secrets_and_supports_unicode_paths() {
        let dir = tempdir().unwrap();
        let jp_dir = dir
            .path()
            .canonicalize()
            .unwrap()
            .join("日本語_ワークスペース");
        std::fs::create_dir_all(&jp_dir).unwrap();

        let spec =
            helper_spec(jp_dir.clone(), "unicode").env("AIAGENT_UNICODE_VAL", "こんにちは世界");
        let out = ProcessRunner::run(&spec).unwrap();
        assert_eq!(out.exit_code, Some(0));
        let s = String::from_utf8_lossy(&out.stdout);
        assert!(s.contains("こんにちは世界"));
        assert!(s.contains("日本語_ワークスペース"));

        // Verify allowlist environment isolation
        let env_spec = helper_spec(jp_dir, "env_check").env("AIAGENT_ALLOWED_KEY", "yes");
        let env_out = ProcessRunner::run(&env_spec).unwrap();
        let es = String::from_utf8_lossy(&env_out.stdout);
        assert!(es.contains("secret=false|allowed=yes"), "got: {es}");
    }

    #[test]
    fn rejects_bad_binary_digest_relative_path_and_forbidden_shells() {
        let dir = tempdir().unwrap();
        let cwd = dir.path().canonicalize().unwrap();

        // Digest mismatch
        let bad_pin = PinnedExecutable::new(
            std::env::current_exe().unwrap().canonicalize().unwrap(),
            "0".repeat(64),
        );
        let err = ProcessRunner::run(&ProcessSpec::pinned(bad_pin, cwd.clone())).unwrap_err();
        assert!(matches!(
            err,
            ProcessError::Security(ExecSecurityError::BinaryVerificationFailed(_))
        ));

        // Relative path (no PATH search allowed)
        let rel_pin = PinnedExecutable::new(PathBuf::from("echo"), "a".repeat(64));
        let err_rel = ProcessRunner::run(&ProcessSpec::pinned(rel_pin, cwd.clone())).unwrap_err();
        assert!(matches!(
            err_rel,
            ProcessError::Security(ExecSecurityError::InvalidPath("ABSOLUTE_PATH_REQUIRED"))
        ));

        // Forbidden batch script extension
        let bat = cwd.join("run.bat");
        std::fs::write(&bat, "@echo off\r\n").unwrap();
        let bat_pin = PinnedExecutable::pin_for_test(bat).unwrap();
        let err_bat = ProcessRunner::run(&ProcessSpec::pinned(bat_pin, cwd)).unwrap_err();
        assert!(matches!(err_bat, ProcessError::ForbiddenExecutable(_)));
    }
}
