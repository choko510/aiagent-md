use aiagent_device_ipc::{
    CommandAck, CommandResult, DeviceStatusSnapshot, IpcClientSession, IpcCommand, IpcEvent,
    IpcTransport, LeaseSummary,
};

use crate::error::BridgeError;
use crate::event_queue::UiEventQueue;
use crate::lifecycle::AgentLaunchMode;
use crate::trusted_shell::{PrivilegedCommand, TrustedShellToken};

/// Default bounded event queue capacity for non-blocking egui rendering.
pub const DEFAULT_UI_EVENT_QUEUE_CAPACITY: usize = 64;

/// Fail-closed outcome of invoking `EmergencyStop`.
///
/// SECURITY INVARIANT:
/// `StopOutcome::Stopped` is returned **only** when the local device service explicitly
/// acknowledged the stop over IPC. If IPC is unreachable, disconnected, timed out, or errored,
/// `StopOutcome::Unreachable` is returned — NEVER `StopOutcome::Stopped`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StopOutcome {
    /// Device service received and acknowledged the emergency stop.
    Stopped {
        stopped_at_epoch_ms: u64,
        preempted_lease: bool,
    },
    /// Launch mode is `UiOnly`: no local device agent was spawned or connected.
    OfflineNotRunning,
    /// Local device service could not be reached or failed to acknowledge the stop.
    Unreachable { reason: String },
}

/// Ultra-thin IPC bridge connecting the trusted UI shell to the local device service.
pub struct DeviceBridge<T: IpcTransport> {
    launch_mode: AgentLaunchMode,
    session: Option<IpcClientSession<T>>,
    event_queue: UiEventQueue,
    next_request_seq: u64,
}

impl<T: IpcTransport> DeviceBridge<T> {
    /// Creates a bridge in the safe default `AgentLaunchMode::UiOnly` mode.
    /// In `UiOnly` mode, the bridge never spawns a local agent and refuses all IPC connections.
    pub fn new_ui_only() -> Self {
        Self::new(AgentLaunchMode::UiOnly, DEFAULT_UI_EVENT_QUEUE_CAPACITY)
    }

    /// Creates a bridge with the specified `AgentLaunchMode` and bounded UI event queue capacity.
    pub fn new(launch_mode: AgentLaunchMode, event_queue_capacity: usize) -> Self {
        Self {
            launch_mode,
            session: None,
            event_queue: UiEventQueue::new(event_queue_capacity),
            next_request_seq: 1,
        }
    }

    pub fn launch_mode(&self) -> AgentLaunchMode {
        self.launch_mode
    }

    pub fn is_connected(&self) -> bool {
        self.session.is_some()
    }

    pub fn active_lease(&self) -> Option<&LeaseSummary> {
        self.session.as_ref().and_then(IpcClientSession::lease)
    }

    pub fn cached_snapshot(&self) -> Option<&DeviceStatusSnapshot> {
        self.event_queue.latest_snapshot()
    }

    pub fn requires_resync(&self) -> bool {
        self.event_queue.requires_resync()
    }

    /// Connects to the local device service over `transport` and restores the initial snapshot.
    /// Fails closed with `BridgeError::UiOnlyMode` if `launch_mode == AgentLaunchMode::UiOnly`.
    pub fn connect(
        &mut self,
        transport: T,
        client_pid: u32,
        request_controller_lease: bool,
        account_scope: impl Into<String>,
    ) -> Result<&DeviceStatusSnapshot, BridgeError> {
        self.launch_mode.ensure_ipc_allowed()?;
        let session = IpcClientSession::connect(
            transport,
            client_pid,
            request_controller_lease,
            account_scope,
            self.event_queue
                .queued_len()
                .max(DEFAULT_UI_EVENT_QUEUE_CAPACITY),
        )?;
        let snapshot = session.latest_snapshot().clone();
        self.event_queue.set_snapshot(snapshot);
        self.session = Some(session);
        self.event_queue
            .latest_snapshot()
            .ok_or(BridgeError::NotConnected)
    }

    /// Requests a fresh authoritative snapshot from the device service (read-only; no shell token required).
    pub fn refresh_snapshot(&mut self) -> Result<DeviceStatusSnapshot, BridgeError> {
        let req_id = self.next_request_id();
        let session = self.session.as_mut().ok_or(BridgeError::NotConnected)?;
        let resp = session.send_command(req_id, IpcCommand::GetSnapshot)?;
        match resp.result {
            CommandResult::Ok(CommandAck::Snapshot(snap)) => {
                self.event_queue.set_snapshot((*snap).clone());
                Ok(*snap)
            }
            CommandResult::Err(err) => Err(BridgeError::CommandRejected {
                code: err.code,
                message: err.message,
            }),
            CommandResult::Ok(_) => Err(BridgeError::UnexpectedAck),
        }
    }

    /// Sends a read-only heartbeat ping and returns `(client_epoch_ms, server_epoch_ms)`.
    pub fn ping(&mut self, client_epoch_ms: u64) -> Result<(u64, u64), BridgeError> {
        let req_id = self.next_request_id();
        let session = self.session.as_mut().ok_or(BridgeError::NotConnected)?;
        let resp = session.send_command(req_id, IpcCommand::Ping { client_epoch_ms })?;
        match resp.result {
            CommandResult::Ok(CommandAck::Pong {
                client_epoch_ms,
                server_epoch_ms,
            }) => Ok((client_epoch_ms, server_epoch_ms)),
            CommandResult::Err(err) => Err(BridgeError::CommandRejected {
                code: err.code,
                message: err.message,
            }),
            CommandResult::Ok(_) => Err(BridgeError::UnexpectedAck),
        }
    }

    /// Non-blocking poll of pushed IPC events for egui frame rendering.
    /// Coalesces snapshots and surfaces `IpcEvent::EventGap` if backpressure dropped events.
    pub fn poll_ui_events(&mut self, max_batch: usize) -> Result<Vec<IpcEvent>, BridgeError> {
        if let Some(session) = self.session.as_mut() {
            let incoming = session.poll_events(max_batch.max(1) * 2)?;
            for env in incoming {
                self.event_queue.push_envelope(env);
            }
        }
        Ok(self.event_queue.drain_for_frame(max_batch))
    }

    /// Dispatches a privileged command. Requires a sealed `&TrustedShellToken`.
    pub fn dispatch_privileged(
        &mut self,
        _token: &TrustedShellToken,
        command: PrivilegedCommand,
    ) -> Result<CommandAck, BridgeError> {
        self.launch_mode.ensure_ipc_allowed()?;
        let req_id = self.next_request_id();
        let session = self.session.as_mut().ok_or(BridgeError::NotConnected)?;
        let resp = session.send_command(req_id, command.into_ipc_command())?;
        match resp.result {
            CommandResult::Ok(ack) => {
                if let CommandAck::Snapshot(ref snap) = ack {
                    self.event_queue.set_snapshot((**snap).clone());
                }
                Ok(ack)
            }
            CommandResult::Err(err) => Err(BridgeError::CommandRejected {
                code: err.code,
                message: err.message,
            }),
        }
    }

    /// Executes an emergency stop with fail-closed unreachable semantics.
    ///
    /// - In `AgentLaunchMode::UiOnly` (with no active IPC session): returns `StopOutcome::OfflineNotRunning`.
    /// - If IPC is not connected, closed, timed out, cancelled, or returns any error:
    ///   returns `StopOutcome::Unreachable { reason }` — NEVER `StopOutcome::Stopped`.
    /// - Only returns `StopOutcome::Stopped` when the device service explicitly replies with `CommandAck::Stopped`.
    pub fn emergency_stop(
        &mut self,
        _token: &TrustedShellToken,
        reason: impl Into<String>,
    ) -> StopOutcome {
        if self.launch_mode == AgentLaunchMode::UiOnly && self.session.is_none() {
            return StopOutcome::OfflineNotRunning;
        }
        let Some(session) = self.session.as_mut() else {
            return StopOutcome::Unreachable {
                reason: "device IPC session is not connected".to_string(),
            };
        };

        let req_id = format!("estop-{}", self.next_request_seq);
        self.next_request_seq = self.next_request_seq.saturating_add(1);

        match session.send_command(
            req_id,
            IpcCommand::EmergencyStop {
                reason: reason.into(),
            },
        ) {
            Ok(resp) => match resp.result {
                CommandResult::Ok(CommandAck::Stopped {
                    stopped_at_epoch_ms,
                    preempted_lease,
                }) => StopOutcome::Stopped {
                    stopped_at_epoch_ms,
                    preempted_lease,
                },
                CommandResult::Err(err) => StopOutcome::Unreachable {
                    reason: format!(
                        "device service rejected emergency stop [{}]: {}",
                        err.code, err.message
                    ),
                },
                CommandResult::Ok(_) => StopOutcome::Unreachable {
                    reason: "device service returned unexpected acknowledgement for emergency stop"
                        .to_string(),
                },
            },
            Err(ipc_err) => {
                // Transport is broken/unreachable; drop session so caller sees disconnected state.
                self.session = None;
                StopOutcome::Unreachable {
                    reason: ipc_err.to_string(),
                }
            }
        }
    }

    /// Explicitly disconnects the IPC session if connected.
    pub fn disconnect(&mut self) {
        if let Some(mut session) = self.session.take() {
            let _ = session.close();
        }
    }

    fn next_request_id(&mut self) -> String {
        let id = format!("req-{}", self.next_request_seq);
        self.next_request_seq = self.next_request_seq.saturating_add(1);
        id
    }
}
