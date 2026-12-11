//! Lazy-initialized background IPC worker owning `DeviceBridge<WindowsPipeStream>` on Windows.
//!
//! # Security Invariants
//! - Never spawned in `AgentLaunchMode::UiOnly` (`launch_mode.ensure_ipc_allowed()` fails closed).
//! - All mutating commands require a sealed `TrustedShellToken` minted on the trusted UI shell thread.
//! - `emergency_stop_blocking` returns `StopOutcome::Stopped` ONLY when the local device service
//!   explicitly replies with `CommandAck::Stopped`; any disconnect, timeout, or channel failure
//!   returns `StopOutcome::Unreachable`.
//! - UI event draining (`try_drain_events`) is strictly non-blocking so the egui render loop never stalls.

use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver, Sender, TryRecvError};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use aiagent_device_ipc::windows_pipe::{WindowsPipeClient, WindowsPipeStream};
use aiagent_device_ipc::{CommandAck, DeviceStatusSnapshot, IpcEvent};

use crate::bridge::{DeviceBridge, StopOutcome, DEFAULT_UI_EVENT_QUEUE_CAPACITY};
use crate::error::BridgeError;
use crate::lifecycle::AgentLaunchMode;
use crate::trusted_shell::{PrivilegedCommand, TrustedShellToken};

/// Events pushed from the background Windows Named Pipe IPC worker to the UI thread.
#[derive(Debug, Clone)]
pub enum WindowsWorkerEvent {
    Connected { snapshot: Box<DeviceStatusSnapshot> },
    Disconnected { reason: String },
    IpcEvent(IpcEvent),
    CommandSucceeded { label: String, ack: CommandAck },
    CommandFailed { label: String, error: String },
}

enum WorkerRequest {
    OpenSession {
        account_scope: String,
    },
    RefreshSnapshot,
    DispatchPrivileged {
        token: TrustedShellToken,
        command: PrivilegedCommand,
        label: String,
    },
    EmergencyStop {
        token: TrustedShellToken,
        reason: String,
        reply_tx: Sender<StopOutcome>,
    },
    Shutdown,
}

/// Handle to the background Windows Named Pipe IPC worker thread.
pub struct WindowsDeviceBridgeWorker {
    cmd_tx: Option<Sender<WorkerRequest>>,
    event_rx: Receiver<WindowsWorkerEvent>,
    join_handle: Option<JoinHandle<()>>,
}

impl WindowsDeviceBridgeWorker {
    /// Spawns the background IPC worker for `Unified` or `Headless` mode.
    ///
    /// Fails closed with `BridgeError::UiOnlyMode` if `launch_mode == AgentLaunchMode::UiOnly`
    /// without spawning any thread, opening any Named Pipe, or launching `aiagent-device.exe`.
    pub fn spawn(
        launch_mode: AgentLaunchMode,
        account_scope: impl Into<String>,
    ) -> Result<Self, BridgeError> {
        launch_mode.ensure_ipc_allowed()?;
        let initial_account_scope = account_scope.into();
        let (cmd_tx, cmd_rx) = mpsc::channel::<WorkerRequest>();
        let (event_tx, event_rx) = mpsc::channel::<WindowsWorkerEvent>();

        let join_handle = thread::Builder::new()
            .name("windows-device-bridge-ipc".to_string())
            .spawn(move || {
                run_worker_loop(launch_mode, initial_account_scope, cmd_rx, event_tx);
            })
            .map_err(|err| BridgeError::Ipc(aiagent_device_ipc::IpcError::Io(err)))?;

        Ok(Self {
            cmd_tx: Some(cmd_tx),
            event_rx,
            join_handle: Some(join_handle),
        })
    }

    /// Non-blocking drain of pending worker events for the egui render loop.
    pub fn try_drain_events(&self, max_batch: usize) -> Vec<WindowsWorkerEvent> {
        let limit = max_batch.max(1);
        let mut out = Vec::new();
        while out.len() < limit {
            match self.event_rx.try_recv() {
                Ok(ev) => out.push(ev),
                Err(TryRecvError::Empty | TryRecvError::Disconnected) => break,
            }
        }
        out
    }

    /// Requests the worker to open or reconnect the Named Pipe session.
    pub fn open_session(&self, account_scope: impl Into<String>) -> Result<(), String> {
        self.send_request(WorkerRequest::OpenSession {
            account_scope: account_scope.into(),
        })
    }

    /// Requests a fresh authoritative snapshot from the local device service.
    pub fn refresh_snapshot(&self) -> Result<(), String> {
        self.send_request(WorkerRequest::RefreshSnapshot)
    }

    /// Dispatches a privileged command authenticated with a sealed `TrustedShellToken`.
    pub fn dispatch_privileged(
        &self,
        token: TrustedShellToken,
        command: PrivilegedCommand,
        label: impl Into<String>,
    ) -> Result<(), String> {
        self.send_request(WorkerRequest::DispatchPrivileged {
            token,
            command,
            label: label.into(),
        })
    }

    /// Executes a bounded synchronous emergency stop over the Windows Named Pipe bridge.
    ///
    /// Fail-closed: returns `StopOutcome::Unreachable` if the worker channel is closed,
    /// the pipe is disconnected, or acknowledgement does not arrive within `timeout`.
    pub fn emergency_stop_blocking(
        &self,
        token: TrustedShellToken,
        reason: impl Into<String>,
        timeout: Duration,
    ) -> StopOutcome {
        let Some(tx) = self.cmd_tx.as_ref() else {
            return StopOutcome::Unreachable {
                reason: "Windows device IPC worker has been shut down".to_string(),
            };
        };
        let (reply_tx, reply_rx) = mpsc::channel();
        if tx
            .send(WorkerRequest::EmergencyStop {
                token,
                reason: reason.into(),
                reply_tx,
            })
            .is_err()
        {
            return StopOutcome::Unreachable {
                reason: "Windows device IPC worker channel is disconnected".to_string(),
            };
        }
        match reply_rx.recv_timeout(timeout) {
            Ok(outcome) => outcome,
            Err(mpsc::RecvTimeoutError::Timeout) => StopOutcome::Unreachable {
                reason: format!(
                    "emergency stop IPC acknowledgement timed out after {}ms",
                    timeout.as_millis()
                ),
            },
            Err(mpsc::RecvTimeoutError::Disconnected) => StopOutcome::Unreachable {
                reason: "Windows device IPC worker terminated before acknowledging stop"
                    .to_string(),
            },
        }
    }

    /// Shuts down the background worker and closes any active Named Pipe connection.
    pub fn shutdown(&mut self) {
        if let Some(tx) = self.cmd_tx.take() {
            let _ = tx.send(WorkerRequest::Shutdown);
        }
        if let Some(handle) = self.join_handle.take() {
            let _ = handle.join();
        }
    }

    fn send_request(&self, req: WorkerRequest) -> Result<(), String> {
        let Some(tx) = self.cmd_tx.as_ref() else {
            return Err("Windows device IPC worker is shut down".to_string());
        };
        tx.send(req)
            .map_err(|_| "Windows device IPC worker channel is disconnected".to_string())
    }
}

impl Drop for WindowsDeviceBridgeWorker {
    fn drop(&mut self) {
        if let Some(tx) = self.cmd_tx.take() {
            let _ = tx.send(WorkerRequest::Shutdown);
        }
        // Detach handle on drop so closing the UI never deadlocks on a stalled pipe.
        let _ = self.join_handle.take();
    }
}

fn run_worker_loop(
    launch_mode: AgentLaunchMode,
    mut account_scope: String,
    cmd_rx: Receiver<WorkerRequest>,
    event_tx: Sender<WindowsWorkerEvent>,
) {
    let mut bridge =
        DeviceBridge::<WindowsPipeStream>::new(launch_mode, DEFAULT_UI_EVENT_QUEUE_CAPACITY);

    connect_or_spawn(&mut bridge, launch_mode, &account_scope, &event_tx);

    loop {
        match cmd_rx.recv_timeout(Duration::from_millis(50)) {
            Ok(WorkerRequest::OpenSession {
                account_scope: new_scope,
            }) => {
                account_scope = new_scope;
                bridge.disconnect();
                connect_or_spawn(&mut bridge, launch_mode, &account_scope, &event_tx);
            }
            Ok(WorkerRequest::RefreshSnapshot) => {
                if !bridge.is_connected() {
                    connect_or_spawn(&mut bridge, launch_mode, &account_scope, &event_tx);
                }
                match bridge.refresh_snapshot() {
                    Ok(snap) => {
                        let _ = event_tx.send(WindowsWorkerEvent::IpcEvent(
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ));
                    }
                    Err(err) => {
                        handle_transport_error_if_needed(&mut bridge, &err, &event_tx);
                        let _ = event_tx.send(WindowsWorkerEvent::CommandFailed {
                            label: "RefreshSnapshot".to_string(),
                            error: err.to_string(),
                        });
                    }
                }
            }
            Ok(WorkerRequest::DispatchPrivileged {
                token,
                command,
                label,
            }) => {
                if !bridge.is_connected() {
                    connect_or_spawn(&mut bridge, launch_mode, &account_scope, &event_tx);
                }
                match bridge.dispatch_privileged(&token, command) {
                    Ok(ack) => {
                        if let CommandAck::Snapshot(ref snap) = ack {
                            let _ = event_tx.send(WindowsWorkerEvent::IpcEvent(
                                IpcEvent::SnapshotUpdated(snap.clone()),
                            ));
                        }
                        let _ = event_tx.send(WindowsWorkerEvent::CommandSucceeded { label, ack });
                    }
                    Err(err) => {
                        handle_transport_error_if_needed(&mut bridge, &err, &event_tx);
                        let _ = event_tx.send(WindowsWorkerEvent::CommandFailed {
                            label,
                            error: err.to_string(),
                        });
                    }
                }
            }
            Ok(WorkerRequest::EmergencyStop {
                token,
                reason,
                reply_tx,
            }) => {
                let outcome = bridge.emergency_stop(&token, reason);
                if matches!(outcome, StopOutcome::Unreachable { .. }) && !bridge.is_connected() {
                    let _ = event_tx.send(WindowsWorkerEvent::Disconnected {
                        reason: "Named Pipe disconnected during emergency stop".to_string(),
                    });
                }
                let _ = reply_tx.send(outcome);
            }
            Ok(WorkerRequest::Shutdown) | Err(mpsc::RecvTimeoutError::Disconnected) => {
                bridge.disconnect();
                break;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }

        if bridge.is_connected() {
            match bridge.poll_ui_events(32) {
                Ok(events) => {
                    for ev in events {
                        let _ = event_tx.send(WindowsWorkerEvent::IpcEvent(ev));
                    }
                }
                Err(err) => {
                    bridge.disconnect();
                    let _ = event_tx.send(WindowsWorkerEvent::Disconnected {
                        reason: err.to_string(),
                    });
                }
            }
        }
    }
}

fn handle_transport_error_if_needed(
    bridge: &mut DeviceBridge<WindowsPipeStream>,
    err: &BridgeError,
    event_tx: &Sender<WindowsWorkerEvent>,
) {
    if matches!(err, BridgeError::Ipc(_)) {
        bridge.disconnect();
        let _ = event_tx.send(WindowsWorkerEvent::Disconnected {
            reason: err.to_string(),
        });
    }
}

fn connect_or_spawn(
    bridge: &mut DeviceBridge<WindowsPipeStream>,
    launch_mode: AgentLaunchMode,
    account_scope: &str,
    event_tx: &Sender<WindowsWorkerEvent>,
) {
    if !launch_mode.should_connect_ipc() {
        return;
    }

    let stream = match WindowsPipeClient::connect_current_user() {
        Ok(stream) => Ok(stream),
        Err(first_err) => {
            if launch_mode.should_spawn_local_agent() {
                let _ = try_spawn_sibling_device_agent(launch_mode);
                let mut last_err = first_err;
                let mut connected = None;
                for _ in 0..10 {
                    thread::sleep(Duration::from_millis(150));
                    match WindowsPipeClient::connect_current_user() {
                        Ok(s) => {
                            connected = Some(s);
                            break;
                        }
                        Err(err) => last_err = err,
                    }
                }
                connected.ok_or(last_err)
            } else {
                Err(first_err)
            }
        }
    };

    match stream {
        Ok(pipe) => match bridge.connect(pipe, std::process::id(), true, account_scope) {
            Ok(snapshot) => {
                let _ = event_tx.send(WindowsWorkerEvent::Connected {
                    snapshot: Box::new(snapshot.clone()),
                });
            }
            Err(err) => {
                let _ = event_tx.send(WindowsWorkerEvent::Disconnected {
                    reason: err.to_string(),
                });
            }
        },
        Err(err) => {
            let _ = event_tx.send(WindowsWorkerEvent::Disconnected {
                reason: err.to_string(),
            });
        }
    }
}

fn try_spawn_sibling_device_agent(launch_mode: AgentLaunchMode) -> Result<(), String> {
    if !launch_mode.should_spawn_local_agent() {
        return Ok(());
    }
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(PathBuf::from))
        .ok_or_else(|| "cannot resolve current executable directory".to_string())?;
    let agent_path = exe_dir.join("aiagent-device.exe");
    if !agent_path.exists() {
        return Err(format!(
            "local device agent binary not found at {}",
            agent_path.display()
        ));
    }
    let mode_arg = match launch_mode {
        AgentLaunchMode::Unified => "unified",
        AgentLaunchMode::Headless => "headless",
        AgentLaunchMode::UiOnly => return Ok(()),
    };
    Command::new(&agent_path)
        .arg("--mode")
        .arg(mode_arg)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|err| format!("failed to spawn aiagent-device.exe: {err}"))
}
