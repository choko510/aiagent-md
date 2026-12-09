//! Portable Unix process runner with dedicated process-group containment (`setsid` + `killpg`),
//! concurrent bounded stdout/stderr pipes, timeout, cancellation, and descendant pipe-holder reaping.

use super::{ProcessError, ProcessOutput};
use crate::config::CancelToken;
use std::collections::HashMap;
use std::ffi::OsString;
use std::io::Read;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

fn kill_process_group(pgid: u32) {
    if pgid > 0 && pgid <= i32::MAX as u32 {
        unsafe {
            let _ = libc::killpg(pgid as libc::pid_t, libc::SIGKILL);
        }
    }
}

fn spawn_bounded_reader<R: Read + Send + 'static>(
    pipe: Option<R>,
    max_bytes: usize,
) -> mpsc::Receiver<(Vec<u8>, bool)> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let Some(mut reader) = pipe else {
            let _ = tx.send((Vec::new(), false));
            return;
        };
        let mut buf = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut truncated = false;
        loop {
            match reader.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    let remain = max_bytes.saturating_sub(buf.len());
                    if remain == 0 {
                        truncated = true;
                        continue;
                    }
                    let take = remain.min(n);
                    buf.extend_from_slice(&chunk[..take]);
                    if take < n {
                        truncated = true;
                    }
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        let _ = tx.send((buf, truncated));
    });
    rx
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn run_pinned_unix(
    verified_exe: &Path,
    args: &[OsString],
    verified_cwd: &Path,
    env_map: &HashMap<OsString, OsString>,
    timeout: Duration,
    max_stdout_bytes: usize,
    max_stderr_bytes: usize,
    cancel: Option<&CancelToken>,
) -> Result<ProcessOutput, ProcessError> {
    let mut cmd = Command::new(verified_exe);
    cmd.args(args)
        .current_dir(verified_cwd)
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (k, v) in env_map {
        cmd.env(k, v);
    }

    // Isolate the child and all descendants in a dedicated session/process group.
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| ProcessError::SpawnFailed(e.to_string()))?;
    let pgid = child.id();

    let out_rx = spawn_bounded_reader(child.stdout.take(), max_stdout_bytes);
    let err_rx = spawn_bounded_reader(child.stderr.take(), max_stderr_bytes);

    let deadline = Instant::now() + timeout;
    let status = loop {
        if cancel.is_some_and(CancelToken::is_cancelled) {
            kill_process_group(pgid);
            let _ = child.kill();
            let _ = child.wait();
            return Err(ProcessError::Cancelled);
        }
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    kill_process_group(pgid);
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(ProcessError::Timeout);
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(e) => {
                kill_process_group(pgid);
                let _ = child.kill();
                let _ = child.wait();
                return Err(ProcessError::SpawnFailed(e.to_string()));
            }
        }
    };

    // Wait briefly for normal pipe EOF; if a lingering descendant holds stdout/stderr open,
    // reap the process group so pipes close cleanly without losing primary output.
    let mut reaped_helpers = 0usize;
    let (stdout, stdout_truncated) = match out_rx.recv_timeout(Duration::from_millis(50)) {
        Ok(res) => res,
        Err(_) => {
            kill_process_group(pgid);
            reaped_helpers = 1;
            out_rx
                .recv_timeout(Duration::from_millis(500))
                .unwrap_or_default()
        }
    };
    let (stderr, stderr_truncated) = match err_rx.recv_timeout(Duration::from_millis(50)) {
        Ok(res) => res,
        Err(_) => {
            kill_process_group(pgid);
            reaped_helpers = reaped_helpers.max(1);
            err_rx
                .recv_timeout(Duration::from_millis(500))
                .unwrap_or_default()
        }
    };

    Ok(ProcessOutput {
        exit_code: status.code(),
        stdout,
        stderr,
        stdout_truncated,
        stderr_truncated,
        timed_out: false,
        cancelled: false,
        reaped_helpers,
    })
}
