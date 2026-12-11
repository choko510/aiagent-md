//! `DeviceIpcServer`: wires `DeviceService`, `LifecycleManager`, and `InteractiveSessionGuard`
//! to `aiagent-device-ipc` (`IpcTransport`, `LeaseManager`, `SessionFence`, `IpcCommand`, `IpcEvent`).
//!
//! Security invariants:
//! - Enforces versioned CSPRNG handshake, transport-verified peer PID, session ID, and strictly
//!   monotonic generation fencing on every command.
//! - Enforces single-controller lease exclusivity for all mutating commands.
//! - `EmergencyStop` triggers the lock-free `EmergencyStopHandle` immediately after session fence
//!   validation and preempts any competing controller lease.
//! - Pushes sequenced `IpcEventEnvelope` notifications (`SnapshotUpdated`, `AuditLogAppended`,
//!   `ConnectionStateChanged`, `LeaseChanged`, `PendingUnknownOpResolved`).

use crate::dto::{
    LocalPolicyInput, NativeExecConfigInput, PairingStartRequest, ScopeBindingKey, ServiceError,
    StartupPreferences,
};
use crate::lifecycle::{InteractiveSessionGuard, LifecycleManager};
use crate::service::DeviceService;
use crate::store::{constant_time_eq, validate_wss_endpoint, DEFAULT_UNCONNECTED_ENDPOINT};
use crate::supervisor::EmergencyStopHandle;
use aiagent_device_ipc::{
    accept_handshake, generate_random_id, AuditLogEntry, CommandAck, CommandErrorPayload,
    CommandRequest, CommandResponse, CommandResult, DeviceConnectionState, DeviceStatusSnapshot,
    IpcCommand, IpcError, IpcEvent, IpcEventEnvelope, IpcTransport, IpcWireMessage, LeaseManager,
    LocalPolicyConfig, NativeExecConfig, PairingState, PendingUnknownOp, ReconcileAction,
    DEFAULT_LEASE_TTL_MS, IPC_PROTOCOL_VERSION,
};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const PAIRING_TTL_MS: u64 = 300_000;

#[derive(Clone, Debug)]
struct PendingIpcPairing {
    pairing_id: String,
    verification_code: String,
    account_scope: String,
    expires_at_epoch_ms: u64,
}

fn now_epoch_ms() -> u64 {
    u64::try_from(
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis())
            .unwrap_or(0),
    )
    .unwrap_or(0)
}

fn ipc_error_code(err: &IpcError) -> &'static str {
    match err {
        IpcError::VersionMismatch { .. } => "VERSION_MISMATCH",
        IpcError::SessionMismatch { .. } => "SESSION_MISMATCH",
        IpcError::StaleGeneration { .. } => "STALE_GENERATION",
        IpcError::ReplayDetected { .. } => "REPLAY_DETECTED",
        IpcError::LeaseContention { .. } => "LEASE_CONTENTION",
        IpcError::LeaseExpired { .. } => "LEASE_EXPIRED",
        IpcError::LeaseOwnerMismatch { .. } => "LEASE_OWNER_MISMATCH",
        IpcError::UnauthorizedPeer { .. } => "UNAUTHORIZED_PEER",
        IpcError::InvalidScope(_) => "INVALID_SCOPE",
        _ => "IPC_ERROR",
    }
}

fn current_os_user() -> String {
    std::env::var("USERNAME")
        .or_else(|_| std::env::var("USER"))
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "local-user".to_owned())
}

/// Parses an IPC `account_scope` string into `(ScopeBindingKey, device_identity_id)`.
///
/// Accepts either:
/// - Structured 4- or 5-part pipe-delimited scope:
///   `https://origin|tenant_id|owner_id|device_id[|device_identity_id]`
/// - Simple scope label (e.g. `account-b`), mapped deterministically to a canonical local origin.
pub fn parse_ipc_account_scope(raw: &str) -> Result<(ScopeBindingKey, String), ServiceError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > 512 || trimmed.chars().any(char::is_control) {
        return Err(ServiceError::recoverable(
            "INVALID_ACCOUNT_SCOPE",
            "account_scope must be non-empty, <= 512 chars, and contain no control characters",
        ));
    }
    let os_user = current_os_user();
    if trimmed.contains('|') {
        let parts: Vec<&str> = trimmed.split('|').collect();
        if parts.len() != 4 && parts.len() != 5 {
            return Err(ServiceError::recoverable(
                "INVALID_ACCOUNT_SCOPE",
                "structured account_scope must have 4 or 5 pipe-delimited fields: origin|tenant|owner|device[|device_identity_id]",
            ));
        }
        let key = ScopeBindingKey::new(parts[0], &os_user, parts[1], parts[2], parts[3])?;
        let identity_id = if parts.len() == 5 && !parts[4].trim().is_empty() {
            parts[4].trim().to_owned()
        } else {
            format!("ipc-id-{}", parts[3])
        };
        Ok((key, identity_id))
    } else {
        let key = ScopeBindingKey::new(
            "https://local.aiagent.invalid",
            &os_user,
            trimmed,
            trimmed,
            "local-device",
        )?;
        Ok((key, format!("ipc-id-{trimmed}")))
    }
}

/// IPC server bridging `aiagent-device-ipc` transports (`NamedPipeServer` or `InMemoryEndpoint`)
/// to `DeviceService`, `LifecycleManager`, and `InteractiveSessionGuard`.
pub struct DeviceIpcServer {
    service: Arc<DeviceService>,
    emergency_stop: EmergencyStopHandle,
    lifecycle: Arc<Mutex<LifecycleManager>>,
    session_guard: Arc<InteractiveSessionGuard>,
    lease_manager: Arc<Mutex<LeaseManager>>,
    server_pid: u32,
    snapshot_seq: Arc<AtomicU64>,
    event_seq: Arc<AtomicU64>,
    active_account_scope: Arc<Mutex<String>>,
    ipc_local_policy: Arc<Mutex<LocalPolicyConfig>>,
    ipc_native_exec: Arc<Mutex<NativeExecConfig>>,
    pending_pairing: Arc<Mutex<Option<PendingIpcPairing>>>,
    auto_reconnect: Arc<AtomicBool>,
}

impl DeviceIpcServer {
    pub fn new(
        service: Arc<DeviceService>,
        lifecycle: Arc<Mutex<LifecycleManager>>,
        session_guard: Arc<InteractiveSessionGuard>,
        server_pid: u32,
    ) -> Self {
        Self::with_lease_ttl(
            service,
            lifecycle,
            session_guard,
            server_pid,
            DEFAULT_LEASE_TTL_MS,
        )
    }

    pub fn with_lease_ttl(
        service: Arc<DeviceService>,
        lifecycle: Arc<Mutex<LifecycleManager>>,
        session_guard: Arc<InteractiveSessionGuard>,
        server_pid: u32,
        lease_ttl_ms: u64,
    ) -> Self {
        let emergency_stop = service.emergency_stop_handle();
        Self {
            service,
            emergency_stop,
            lifecycle,
            session_guard,
            lease_manager: Arc::new(Mutex::new(LeaseManager::new(lease_ttl_ms))),
            server_pid,
            snapshot_seq: Arc::new(AtomicU64::new(1)),
            event_seq: Arc::new(AtomicU64::new(0)),
            active_account_scope: Arc::new(Mutex::new("default".to_owned())),
            ipc_local_policy: Arc::new(Mutex::new(LocalPolicyConfig::default())),
            ipc_native_exec: Arc::new(Mutex::new(NativeExecConfig::default())),
            pending_pairing: Arc::new(Mutex::new(None)),
            auto_reconnect: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn service(&self) -> &Arc<DeviceService> {
        &self.service
    }

    pub fn lifecycle(&self) -> &Arc<Mutex<LifecycleManager>> {
        &self.lifecycle
    }

    pub fn session_guard(&self) -> &Arc<InteractiveSessionGuard> {
        &self.session_guard
    }

    /// Builds an authoritative `DeviceStatusSnapshot` reflecting current `DeviceService`,
    /// `LifecycleManager`, `LeaseManager`, pending UNKNOWN ops, and audit log state.
    pub fn build_snapshot(&self, now_ms: u64) -> DeviceStatusSnapshot {
        let seq = self.snapshot_seq.fetch_add(1, Ordering::SeqCst);
        let svc_snap = self.service.snapshot().ok();
        let lifecycle_mode = self.lifecycle.lock().map(|l| l.mode()).unwrap_or_default();
        let active_lease = self
            .lease_manager
            .lock()
            .ok()
            .and_then(|mut lm| lm.active_summary(now_ms));
        let account_scope = self
            .active_account_scope
            .lock()
            .map(|s| s.clone())
            .unwrap_or_else(|_| "default".to_owned());
        let local_policy = self
            .ipc_local_policy
            .lock()
            .map(|p| p.clone())
            .unwrap_or_default();
        let native_exec = self
            .ipc_native_exec
            .lock()
            .map(|n| n.clone())
            .unwrap_or_default();
        let has_pending_pairing = self
            .pending_pairing
            .lock()
            .ok()
            .is_some_and(|p| p.is_some());

        match svc_snap {
            Some(snap) => {
                let connection_state =
                    if snap.stopped || snap.revoked || self.emergency_stop.is_triggered() {
                        DeviceConnectionState::Stopped
                    } else if snap.connection == "JOURNAL_UNAVAILABLE" {
                        DeviceConnectionState::Error
                    } else if snap.connection == "ONLINE_AUTHENTICATED"
                        || snap.connection == "ONLINE_MOCK"
                    {
                        if snap.paused {
                            DeviceConnectionState::Paused
                        } else {
                            DeviceConnectionState::Connected
                        }
                    } else if snap.paused && snap.server_endpoint != DEFAULT_UNCONNECTED_ENDPOINT {
                        DeviceConnectionState::Paused
                    } else {
                        DeviceConnectionState::Disconnected
                    };

                let pairing_state = if snap.revoked {
                    PairingState::Revoked
                } else if has_pending_pairing {
                    PairingState::PairingInProgress
                } else if snap.phase == "ONLINE_AUTHENTICATED"
                    || snap.phase == "ONLINE_MOCK"
                    || snap.phase == "PAIRED_OFFLINE"
                {
                    PairingState::Paired
                } else {
                    PairingState::Unpaired
                };

                let gateway_endpoint = if snap.server_endpoint == DEFAULT_UNCONNECTED_ENDPOINT {
                    None
                } else {
                    Some(snap.server_endpoint.clone())
                };

                let device_id = if snap.device_id == "unpaired-device" {
                    None
                } else {
                    Some(snap.device_id.clone())
                };

                let pending_unknown_ops = snap
                    .journal_history
                    .iter()
                    .filter(|j| j.requires_reconfirmation)
                    .map(|j| PendingUnknownOp {
                        op_id: j.intent_id.clone(),
                        description: format!("Journal effect {} in state {}", j.intent_id, j.state),
                        detected_at_epoch_ms: now_ms,
                        reconcilable: true,
                    })
                    .collect();

                let recent_audit_entries = snap
                    .audit
                    .iter()
                    .rev()
                    .take(20)
                    .enumerate()
                    .map(|(idx, line)| AuditLogEntry {
                        entry_id: format!("audit-{seq}-{idx}"),
                        timestamp_epoch_ms: now_ms,
                        action: line.split(':').next().unwrap_or("audit").trim().to_owned(),
                        outcome: "recorded".to_owned(),
                        actor: "device-service".to_owned(),
                        detail: line.clone(),
                    })
                    .collect();

                DeviceStatusSnapshot {
                    device_id,
                    account_scope,
                    connection_state,
                    pairing_state,
                    lifecycle_mode,
                    gateway_endpoint,
                    local_policy,
                    native_exec,
                    active_lease,
                    pending_unknown_ops,
                    recent_audit_entries,
                    snapshot_seq: seq,
                    updated_at_epoch_ms: now_ms,
                }
            }
            None => DeviceStatusSnapshot {
                account_scope,
                connection_state: DeviceConnectionState::Error,
                pairing_state: PairingState::Unpaired,
                lifecycle_mode,
                local_policy,
                native_exec,
                active_lease,
                snapshot_seq: seq,
                updated_at_epoch_ms: now_ms,
                ..DeviceStatusSnapshot::default()
            },
        }
    }

    /// Serves a single authenticated IPC client connection from handshake until close/error.
    pub fn serve_connection<T: IpcTransport>(&self, transport: &mut T) -> Result<(), IpcError> {
        let verified_peer_pid = transport.peer_pid()?;

        // 1. Versioned CSPRNG handshake.
        let hello = match transport.recv_message()? {
            IpcWireMessage::HandshakeHello(h) => h,
            other => {
                return Err(IpcError::HandshakeFailed(format!(
                    "expected HandshakeHello, got {:?}",
                    std::mem::discriminant(&other)
                )));
            }
        };

        let now_ms = now_epoch_ms();
        let initial_snapshot = self.build_snapshot(now_ms);
        let (ack, mut fence) = {
            let mut lm = self
                .lease_manager
                .lock()
                .map_err(|_| IpcError::HandshakeFailed("lease manager poisoned".to_owned()))?;
            accept_handshake(
                &hello,
                verified_peer_pid,
                self.server_pid,
                &mut lm,
                initial_snapshot,
                now_ms,
            )?
        };
        let session_id = ack.session_id.clone();
        transport.send_message(&IpcWireMessage::HandshakeAck(Box::new(ack)))?;

        // 2. Command dispatch loop.
        loop {
            let wire = match transport.recv_message() {
                Ok(msg) => msg,
                Err(IpcError::Closed | IpcError::Cancelled) => return Ok(()),
                Err(err) => return Err(err),
            };

            let req = match wire {
                IpcWireMessage::CommandRequest(req) => req,
                other => {
                    return Err(IpcError::MalformedJson(format!(
                        "unexpected wire message after handshake: {:?}",
                        std::mem::discriminant(&other)
                    )));
                }
            };

            let (response, events) =
                self.handle_command_request(&req, &mut fence, verified_peer_pid);
            // Push events produced by this command before sending the CommandResponse so that
            // clients receive all side-effect notifications deterministically before observing
            // the command acknowledgement (ClientSession buffers EventPush frames until CommandResponse).
            for event in events {
                let seq = self.event_seq.fetch_add(1, Ordering::SeqCst) + 1;
                let env = IpcEventEnvelope {
                    session_id: session_id.clone(),
                    seq,
                    event,
                };
                if let Err(IpcError::Closed | IpcError::Cancelled) =
                    transport.send_message(&IpcWireMessage::EventPush(env))
                {
                    return Ok(());
                }
            }
            transport.send_message(&IpcWireMessage::CommandResponse(response))?;
        }
    }

    fn handle_command_request(
        &self,
        req: &CommandRequest,
        fence: &mut aiagent_device_ipc::SessionFence,
        verified_peer_pid: u32,
    ) -> (CommandResponse, Vec<IpcEvent>) {
        // 1. Enforce protocol version, session ID, peer PID, and strictly monotonic generation.
        if let Err(err) = fence.validate_and_advance(req, verified_peer_pid) {
            return (
                CommandResponse {
                    protocol_version: IPC_PROTOCOL_VERSION,
                    session_id: fence.session_id.clone(),
                    generation: req.generation,
                    request_id: req.request_id.clone(),
                    result: CommandResult::Err(CommandErrorPayload {
                        code: ipc_error_code(&err).to_owned(),
                        message: err.to_string(),
                    }),
                },
                Vec::new(),
            );
        }

        // 2. LOCK-FREE IMMEDIATE EMERGENCY STOP PREEMPTION:
        //    As soon as session fence validates an EmergencyStop, latch the atomic kill-switch
        //    BEFORE acquiring LeaseManager or DeviceService mutexes.
        if matches!(req.command, IpcCommand::EmergencyStop { .. }) {
            self.emergency_stop.trigger();
        }

        let now_ms = now_epoch_ms();

        // 3. Authorize single-controller lease (EmergencyStop preempts competing leases).
        let preempted_lease = {
            let Ok(mut lm) = self.lease_manager.lock() else {
                return (
                    self.err_response(
                        req,
                        "LEASE_MANAGER_POISONED",
                        "lease manager mutex poisoned",
                    ),
                    Vec::new(),
                );
            };
            match lm.authorize_command(req, now_ms) {
                Ok(preempted) => preempted,
                Err(err) => {
                    return (
                        self.err_response(req, ipc_error_code(&err), err.to_string()),
                        Vec::new(),
                    );
                }
            }
        };

        // 4. Execute the typed IPC command.
        let (result, events) = self.execute_command(&req.command, preempted_lease, now_ms);
        (
            CommandResponse {
                protocol_version: IPC_PROTOCOL_VERSION,
                session_id: req.session_id.clone(),
                generation: req.generation,
                request_id: req.request_id.clone(),
                result,
            },
            events,
        )
    }

    fn execute_command(
        &self,
        command: &IpcCommand,
        preempted_lease: bool,
        now_ms: u64,
    ) -> (CommandResult, Vec<IpcEvent>) {
        match command {
            IpcCommand::GetSnapshot => {
                let snap = self.build_snapshot(now_ms);
                (
                    CommandResult::Ok(CommandAck::Snapshot(Box::new(snap))),
                    Vec::new(),
                )
            }

            IpcCommand::Ping { client_epoch_ms } => (
                CommandResult::Ok(CommandAck::Pong {
                    client_epoch_ms: *client_epoch_ms,
                    server_epoch_ms: now_ms,
                }),
                Vec::new(),
            ),

            IpcCommand::ConfigureConnection {
                gateway_url,
                tls_pin_sha256,
                auto_reconnect,
            } => {
                let pin = tls_pin_sha256.clone().unwrap_or_default();
                match self.service.configure_connection(gateway_url.clone(), pin) {
                    Ok(_) => {
                        self.auto_reconnect.store(*auto_reconnect, Ordering::SeqCst);
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            self.make_audit_event(
                                now_ms,
                                "configure_connection",
                                "ok",
                                gateway_url,
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "connection configured".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::StartPairing {
                gateway_url,
                account_scope,
            } => {
                if self.emergency_stop.is_triggered() {
                    return (
                        self.err_result(
                            "LOCAL_STOP_OR_REVOKED",
                            "cannot start pairing while stopped",
                        ),
                        Vec::new(),
                    );
                }
                let validated_url = match validate_wss_endpoint(gateway_url) {
                    Ok(u) => u,
                    Err(e) => return (self.svc_err(e), Vec::new()),
                };
                // Real pairing requires a structured PairingStartRequest bootstrap JSON payload
                // containing signed gateway bootstrap credentials (pair_url, connect_url, server key,
                // pairing_id_hex, nonce_hex, token_hex). Never fake local pairing without gateway/DPAPI.
                let mut pairing_req: PairingStartRequest = match serde_json::from_str(
                    account_scope.trim(),
                ) {
                    Ok(req) => req,
                    Err(_) => {
                        return (
                                self.err_result(
                                    "PAIRING_BOOTSTRAP_REQUIRED",
                                    "StartPairing requires a JSON-encoded PairingStartRequest bootstrap payload",
                                ),
                                Vec::new(),
                            );
                    }
                };
                if pairing_req.connect_url.trim().is_empty() {
                    pairing_req.connect_url = validated_url.clone();
                } else {
                    match validate_wss_endpoint(&pairing_req.connect_url) {
                        Ok(u) if u == validated_url => {
                            pairing_req.connect_url = u;
                        }
                        Ok(_) => {
                            return (
                                self.err_result(
                                    "PAIRING_URL_MISMATCH",
                                    "bootstrap connect_url does not match gateway_url",
                                ),
                                Vec::new(),
                            );
                        }
                        Err(e) => return (self.svc_err(e), Vec::new()),
                    }
                }
                if let Err(e) = validate_wss_endpoint(&pairing_req.pair_url) {
                    return (self.svc_err(e), Vec::new());
                }

                let scope_label = format!(
                    "{}|{}|{}|{}|{}",
                    pairing_req.connect_url,
                    pairing_req.tenant_id,
                    pairing_req.owner_user_id,
                    pairing_req.device_id,
                    pairing_req.device_identity_id
                );
                let expires_at_epoch_ms = if pairing_req.expires_ms > now_ms {
                    pairing_req.expires_ms
                } else {
                    now_ms.saturating_add(PAIRING_TTL_MS)
                };

                let challenge = match self
                    .service
                    .tokio_handle()
                    .block_on(self.service.start_device_pairing(pairing_req))
                {
                    Ok(ch) => ch,
                    Err(e) => return (self.svc_err(e), Vec::new()),
                };

                let pairing_id = match generate_random_id("pair") {
                    Ok(id) => id,
                    Err(e) => {
                        return (
                            self.err_result("CSPRNG_UNAVAILABLE", e.to_string()),
                            Vec::new(),
                        );
                    }
                };
                if let Ok(mut slot) = self.pending_pairing.lock() {
                    *slot = Some(PendingIpcPairing {
                        pairing_id: pairing_id.clone(),
                        verification_code: challenge.verification_code,
                        account_scope: scope_label,
                        expires_at_epoch_ms,
                    });
                }
                let snap = self.build_snapshot(now_ms);
                let events = vec![
                    self.make_audit_event(now_ms, "start_pairing", "ok", &pairing_id),
                    IpcEvent::SnapshotUpdated(Box::new(snap)),
                ];
                (
                    CommandResult::Ok(CommandAck::PairingStarted {
                        pairing_id,
                        expires_at_epoch_ms,
                    }),
                    events,
                )
            }

            IpcCommand::CompletePairing {
                pairing_id,
                confirmation_code,
            } => {
                if self.emergency_stop.is_triggered() {
                    return (
                        self.err_result(
                            "LOCAL_STOP_OR_REVOKED",
                            "cannot complete pairing while stopped",
                        ),
                        Vec::new(),
                    );
                }
                let pending = {
                    let Ok(mut slot) = self.pending_pairing.lock() else {
                        return (
                            self.err_result(
                                "PAIRING_STATE_LOCKED",
                                "pending pairing mutex poisoned",
                            ),
                            Vec::new(),
                        );
                    };
                    match slot.as_ref() {
                        Some(p) if p.pairing_id == *pairing_id => slot.take(),
                        Some(_) => {
                            return (
                                self.err_result(
                                    "PAIRING_ID_MISMATCH",
                                    "pairing_id does not match active pairing session",
                                ),
                                Vec::new(),
                            );
                        }
                        None => None,
                    }
                };
                let Some(pending) = pending else {
                    return (
                        self.err_result(
                            "NO_PENDING_PAIRING_SESSION",
                            "no active pairing session to complete",
                        ),
                        Vec::new(),
                    );
                };
                if now_ms > pending.expires_at_epoch_ms {
                    return (
                        self.err_result("PAIRING_EXPIRED", "pairing session has expired"),
                        Vec::new(),
                    );
                }
                if !constant_time_eq(
                    confirmation_code.as_str().trim(),
                    pending.verification_code.trim(),
                ) {
                    return (
                        self.err_result(
                            "INVALID_CONFIRMATION_CODE",
                            "confirmation code does not match gateway verification challenge",
                        ),
                        Vec::new(),
                    );
                }

                if let Err(e) = self
                    .service
                    .tokio_handle()
                    .block_on(self.service.complete_device_pairing())
                {
                    return (self.svc_err(e), Vec::new());
                }
                if let Ok(mut scope_slot) = self.active_account_scope.lock() {
                    *scope_slot = pending.account_scope.clone();
                }
                let snap = self.build_snapshot(now_ms);
                let events = vec![
                    self.make_audit_event(now_ms, "complete_pairing", "ok", &pending.pairing_id),
                    IpcEvent::SnapshotUpdated(Box::new(snap)),
                ];
                (
                    CommandResult::Ok(CommandAck::Accepted {
                        message: format!("pairing {} completed", pending.pairing_id),
                    }),
                    events,
                )
            }

            IpcCommand::ConnectGateway => match self.service.connect_gateway() {
                Ok(_) => {
                    let snap = self.build_snapshot(now_ms);
                    let events = vec![
                        IpcEvent::ConnectionStateChanged {
                            state: snap.connection_state,
                            reason: Some("gateway_connect_requested".to_owned()),
                        },
                        IpcEvent::SnapshotUpdated(Box::new(snap)),
                    ];
                    (
                        CommandResult::Ok(CommandAck::Accepted {
                            message: "gateway connection initiated".to_owned(),
                        }),
                        events,
                    )
                }
                Err(e) => (self.svc_err(e), Vec::new()),
            },

            IpcCommand::DisconnectGateway { reason } => match self.service.disconnect_local() {
                Ok(_) => {
                    let snap = self.build_snapshot(now_ms);
                    let events = vec![
                        IpcEvent::ConnectionStateChanged {
                            state: DeviceConnectionState::Disconnected,
                            reason: reason.clone(),
                        },
                        IpcEvent::SnapshotUpdated(Box::new(snap)),
                    ];
                    (
                        CommandResult::Ok(CommandAck::Accepted {
                            message: "gateway disconnected".to_owned(),
                        }),
                        events,
                    )
                }
                Err(e) => (self.svc_err(e), Vec::new()),
            },

            IpcCommand::ConfigureLocalPolicy(cfg) => {
                let input = LocalPolicyInput {
                    allowed_desktop_apps: cfg.allowed_desktop_apps.clone(),
                    allowed_browser_origins: cfg.allowed_browser_origins.clone(),
                    allow_mock_build: false,
                    allow_mock_android: false,
                };
                match self.service.configure_local_policy(input) {
                    Ok(_) => {
                        if let Ok(mut slot) = self.ipc_local_policy.lock() {
                            *slot = cfg.clone();
                        }
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            self.make_audit_event(
                                now_ms,
                                "configure_local_policy",
                                "ok",
                                "policy updated",
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "local policy updated".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::ConfigureNativeExec(cfg) => {
                let workspace_root = if cfg.enabled {
                    self.ipc_local_policy
                        .lock()
                        .ok()
                        .and_then(|p| p.allowed_workspace_roots.first().cloned())
                } else {
                    None
                };
                let input = NativeExecConfigInput {
                    enabled: cfg.enabled,
                    workspace_id: workspace_root.as_ref().map(|_| "ipc-workspace".to_owned()),
                    workspace_root,
                    cache_enabled: cfg.enabled,
                    max_cache_bytes: None,
                };
                match self.service.configure_native_exec(input) {
                    Ok(_) => {
                        if let Ok(mut slot) = self.ipc_native_exec.lock() {
                            *slot = cfg.clone();
                        }
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            self.make_audit_event(
                                now_ms,
                                "configure_native_exec",
                                "ok",
                                "native exec updated",
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "native exec configuration updated".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::Pause { reason } => match self.service.pause_local() {
                Ok(_) => {
                    let snap = self.build_snapshot(now_ms);
                    let events = vec![
                        IpcEvent::ConnectionStateChanged {
                            state: DeviceConnectionState::Paused,
                            reason: reason.clone(),
                        },
                        IpcEvent::SnapshotUpdated(Box::new(snap)),
                    ];
                    (
                        CommandResult::Ok(CommandAck::Accepted {
                            message: "device paused".to_owned(),
                        }),
                        events,
                    )
                }
                Err(e) => (self.svc_err(e), Vec::new()),
            },

            IpcCommand::Resume => match self.service.resume_local() {
                Ok(_) => {
                    let snap = self.build_snapshot(now_ms);
                    let events = vec![
                        IpcEvent::ConnectionStateChanged {
                            state: snap.connection_state,
                            reason: Some("resumed".to_owned()),
                        },
                        IpcEvent::SnapshotUpdated(Box::new(snap)),
                    ];
                    (
                        CommandResult::Ok(CommandAck::Accepted {
                            message: "device resumed".to_owned(),
                        }),
                        events,
                    )
                }
                Err(e) => (self.svc_err(e), Vec::new()),
            },

            IpcCommand::EmergencyStop { reason } => {
                // Lock-free atomic stop was already triggered before acquiring any mutex.
                if let Ok(mut pending) = self.pending_pairing.try_lock() {
                    *pending = None;
                }
                match self.service.try_stop_local_fast(reason) {
                    Ok(persisted_sync) => {
                        let mut events = Vec::new();
                        if preempted_lease {
                            events.push(IpcEvent::LeaseChanged(None));
                        }
                        events.push(IpcEvent::ConnectionStateChanged {
                            state: DeviceConnectionState::Stopped,
                            reason: Some(reason.clone()),
                        });
                        events.push(self.make_audit_event(
                            now_ms,
                            "emergency_stop",
                            "stopped",
                            reason,
                        ));
                        if persisted_sync {
                            let snap = self.build_snapshot(now_ms);
                            events.push(IpcEvent::SnapshotUpdated(Box::new(snap)));
                        } else {
                            // Core mutex was contended; emit a non-blocking Stopped snapshot
                            // immediately while background persistence completes.
                            let seq = self.snapshot_seq.fetch_add(1, Ordering::SeqCst);
                            let fallback_snap = DeviceStatusSnapshot {
                                connection_state: DeviceConnectionState::Stopped,
                                snapshot_seq: seq,
                                updated_at_epoch_ms: now_ms,
                                ..DeviceStatusSnapshot::default()
                            };
                            events.push(IpcEvent::SnapshotUpdated(Box::new(fallback_snap)));
                        }
                        (
                            CommandResult::Ok(CommandAck::Stopped {
                                stopped_at_epoch_ms: now_ms,
                                preempted_lease,
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::Unpair { reason } => {
                if let Ok(mut pending) = self.pending_pairing.lock() {
                    *pending = None;
                }
                match self.service.unpair_local() {
                    Ok(_) => {
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            IpcEvent::ConnectionStateChanged {
                                state: DeviceConnectionState::Disconnected,
                                reason: reason.clone().or_else(|| Some("unpaired".to_owned())),
                            },
                            self.make_audit_event(
                                now_ms,
                                "unpair",
                                "ok",
                                reason.as_deref().unwrap_or("unpaired"),
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "device unpaired".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::Revoke { reason } => {
                self.emergency_stop.trigger();
                if let Ok(mut pending) = self.pending_pairing.lock() {
                    *pending = None;
                }
                match self.service.revoke_local() {
                    Ok(_) => {
                        let _ = self.service.with_core(|c| {
                            c.audit.push(format!("IPC_REVOKE: reason={reason}"));
                            let _ = c.persist_control();
                        });
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            IpcEvent::ConnectionStateChanged {
                                state: DeviceConnectionState::Stopped,
                                reason: Some(reason.clone()),
                            },
                            self.make_audit_event(now_ms, "revoke", "revoked", reason),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "device permanently revoked".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::ReconcileUnknown { op_id, action } => {
                let confirmed_applied = matches!(action, ReconcileAction::MarkCompleted);
                match self
                    .service
                    .confirm_unknown_intent(op_id, confirmed_applied)
                {
                    Ok(_) => {
                        if matches!(action, ReconcileAction::AbortAndQuarantine) {
                            let _ = self.service.pause_local();
                        }
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            IpcEvent::PendingUnknownOpResolved {
                                op_id: op_id.clone(),
                                resolution: *action,
                            },
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: format!("reconciled unknown op {op_id}"),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::ConfigureLifecycle {
                mode,
                autostart_on_login,
            } => {
                let persist_bg = matches!(mode, aiagent_device_ipc::LifecycleMode::Headless);
                let configured = {
                    let Ok(mut lm) = self.lifecycle.lock() else {
                        return (
                            self.err_result("LIFECYCLE_LOCK_POISONED", "lifecycle mutex poisoned"),
                            Vec::new(),
                        );
                    };
                    lm.configure(*mode, *autostart_on_login, persist_bg)
                };
                match configured {
                    Ok(cfg) => {
                        let _ = self
                            .service
                            .configure_startup_preferences(StartupPreferences {
                                launch_at_login: cfg.autostart_on_login,
                                background_resident: cfg.persist_in_background_on_ui_close
                                    || matches!(
                                        cfg.mode,
                                        aiagent_device_ipc::LifecycleMode::Headless
                                    ),
                            });
                        if !matches!(cfg.mode, aiagent_device_ipc::LifecycleMode::UiOnly) {
                            // Allowed to operate.
                        } else {
                            // UiOnly stops any active WSS session immediately.
                            let _ = self.service.disconnect_local();
                        }
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            self.make_audit_event(
                                now_ms,
                                "configure_lifecycle",
                                "ok",
                                &format!(
                                    "mode={:?} autostart={}",
                                    cfg.mode, cfg.autostart_on_login
                                ),
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: "lifecycle updated".to_owned(),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }

            IpcCommand::SwitchAccountScope { account_scope } => {
                if self.emergency_stop.is_triggered() {
                    return (
                        self.err_result(
                            "LOCAL_STOP_OR_REVOKED",
                            "cannot switch account scope while emergency stop is active",
                        ),
                        Vec::new(),
                    );
                }
                let (scope_key, identity_id) = match parse_ipc_account_scope(account_scope) {
                    Ok(parsed) => parsed,
                    Err(e) => return (self.svc_err(e), Vec::new()),
                };
                if let Ok(mut pending) = self.pending_pairing.lock() {
                    *pending = None;
                }
                match self
                    .service
                    .switch_account_scope(scope_key, identity_id, false)
                {
                    Ok(svc_snap) => {
                        if let Ok(mut slot) = self.active_account_scope.lock() {
                            *slot = account_scope.clone();
                        }
                        // P2-4: Reload/reset cached IPC policy & native_exec from the target scope
                        // so outgoing account policies never leak into the incoming scope.
                        if let Ok(mut pol_slot) = self.ipc_local_policy.lock() {
                            *pol_slot = LocalPolicyConfig {
                                allow_file_read: false,
                                allow_file_write: false,
                                allow_browser_relay: !svc_snap
                                    .active_permissions
                                    .allowed_browser_origins
                                    .is_empty(),
                                require_confirmation_for_destructive: true,
                                allowed_workspace_roots: Vec::new(),
                                allowed_desktop_apps: svc_snap
                                    .active_permissions
                                    .allowed_desktop_apps
                                    .clone(),
                                allowed_browser_origins: svc_snap
                                    .active_permissions
                                    .allowed_browser_origins
                                    .clone(),
                            };
                        }
                        if let Ok(mut exec_slot) = self.ipc_native_exec.lock() {
                            *exec_slot = NativeExecConfig {
                                enabled: svc_snap.active_permissions.workspace_read_native,
                                ..NativeExecConfig::default()
                            };
                        }
                        let snap = self.build_snapshot(now_ms);
                        let events = vec![
                            IpcEvent::ConnectionStateChanged {
                                state: snap.connection_state,
                                reason: Some(format!("switched_scope:{account_scope}")),
                            },
                            self.make_audit_event(
                                now_ms,
                                "switch_account_scope",
                                "ok",
                                account_scope,
                            ),
                            IpcEvent::SnapshotUpdated(Box::new(snap)),
                        ];
                        (
                            CommandResult::Ok(CommandAck::Accepted {
                                message: format!("switched account scope to {account_scope}"),
                            }),
                            events,
                        )
                    }
                    Err(e) => (self.svc_err(e), Vec::new()),
                }
            }
        }
    }

    fn make_audit_event(&self, now_ms: u64, action: &str, outcome: &str, detail: &str) -> IpcEvent {
        let seq = self.snapshot_seq.load(Ordering::SeqCst);
        IpcEvent::AuditLogAppended(AuditLogEntry {
            entry_id: format!("ipc-{seq}-{now_ms}"),
            timestamp_epoch_ms: now_ms,
            action: action.to_owned(),
            outcome: outcome.to_owned(),
            actor: "ipc-server".to_owned(),
            detail: detail.to_owned(),
        })
    }

    fn err_result(&self, code: &str, message: impl Into<String>) -> CommandResult {
        CommandResult::Err(CommandErrorPayload {
            code: code.to_owned(),
            message: message.into(),
        })
    }

    fn svc_err(&self, err: ServiceError) -> CommandResult {
        CommandResult::Err(CommandErrorPayload {
            code: err.code,
            message: err.message,
        })
    }

    fn err_response(
        &self,
        req: &CommandRequest,
        code: &str,
        message: impl Into<String>,
    ) -> CommandResponse {
        CommandResponse {
            protocol_version: IPC_PROTOCOL_VERSION,
            session_id: req.session_id.clone(),
            generation: req.generation,
            request_id: req.request_id.clone(),
            result: self.err_result(code, message),
        }
    }
}
