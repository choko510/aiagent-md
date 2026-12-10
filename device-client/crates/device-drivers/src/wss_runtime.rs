//! Production resident authenticated WSS connection loop, DPAPI identity provider,
//! pairing/enrollment helper, capability sync, remote/local Stop & Revoke handling,
//! reconnect with bounded backoff, old-connection invalidation, and clean shutdown.

use crate::authority_gate::EffectFencePort;
use crate::gateway_dispatch::{GatewayControlHandle, GatewayDispatchHandler};
use aiagent_device_core::identity::{DeviceIdentity, IdentityBinding, IdentityStore};
use aiagent_device_core::pairing_session::{PairingBootstrap, PairingSession};
use aiagent_device_core::session::{DeviceSession, InboundSessionMessage};
use aiagent_device_transport::ServerVerifiedSocket;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::{mpsc, watch};

const MIN_HEARTBEAT_INTERVAL: Duration = Duration::from_millis(100);
const MAX_HEARTBEAT_INTERVAL: Duration = Duration::from_secs(30);
const POLL_TICK: Duration = Duration::from_millis(100);

static NEXT_CONN_EPOCH: AtomicU64 = AtomicU64::new(1);

pub fn next_connection_epoch() -> u64 {
    NEXT_CONN_EPOCH.fetch_add(1, Ordering::SeqCst)
}

fn now_ms() -> u64 {
    u64::try_from(
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis())
            .unwrap_or(0),
    )
    .unwrap_or(0)
}

/// Endpoint and timing configuration for the authenticated WSS device connection.
#[derive(Clone, Debug)]
pub struct WssEndpointConfig {
    pub connect_url: String,
    pub pair_url: Option<String>,
    pub heartbeat_interval: Duration,
    pub initial_backoff: Duration,
    pub max_backoff: Duration,
    #[cfg(all(feature = "integration-fixture", debug_assertions))]
    pub test_ca_der: Option<Vec<u8>>,
}

impl WssEndpointConfig {
    pub fn production(connect_url: String) -> Result<Self, &'static str> {
        let trimmed = connect_url.trim().to_string();
        if !trimmed.starts_with("wss://")
            || trimmed.len() <= "wss://".len()
            || trimmed.chars().any(char::is_whitespace)
        {
            return Err("INVALID_WSS_ENDPOINT");
        }
        Ok(Self {
            connect_url: trimmed,
            pair_url: None,
            heartbeat_interval: Duration::from_secs(5),
            initial_backoff: Duration::from_millis(250),
            max_backoff: Duration::from_secs(30),
            #[cfg(all(feature = "integration-fixture", debug_assertions))]
            test_ca_der: None,
        })
    }

    pub fn with_pair_url(mut self, pair_url: String) -> Result<Self, &'static str> {
        let trimmed = pair_url.trim().to_string();
        if !trimmed.starts_with("wss://")
            || trimmed.len() <= "wss://".len()
            || trimmed.chars().any(char::is_whitespace)
        {
            return Err("INVALID_WSS_PAIR_ENDPOINT");
        }
        self.pair_url = Some(trimmed);
        Ok(self)
    }

    pub fn effective_heartbeat_interval(&self) -> Duration {
        self.heartbeat_interval
            .clamp(MIN_HEARTBEAT_INTERVAL, MAX_HEARTBEAT_INTERVAL)
    }

    pub async fn connect_socket(&self, url: &str) -> Result<ServerVerifiedSocket, String> {
        #[cfg(all(feature = "integration-fixture", debug_assertions))]
        if let Some(der) = self.test_ca_der.as_ref() {
            let mut roots = rustls::RootCertStore::empty();
            roots
                .add(rustls::pki_types::CertificateDer::from(der.clone()))
                .map_err(|_| "INVALID_TEST_CA_DER".to_string())?;
            return ServerVerifiedSocket::connect_with_test_ca(url, roots)
                .await
                .map_err(|e| format!("WSS_CONNECT_FAILED:{e:?}"));
        }
        ServerVerifiedSocket::connect(url)
            .await
            .map_err(|e| format!("WSS_CONNECT_FAILED:{e:?}"))
    }
}

/// Source of the bound `DeviceIdentity` used on each authenticated WSS connect/reconnect.
pub trait IdentityProvider: Send + Sync {
    fn load_identity(&self) -> Result<DeviceIdentity, String>;
}

/// Production Windows DPAPI-backed identity provider reusing `IdentityStore` and `IdentityBinding`.
/// Fails closed on non-Windows platforms (`SECURE_IDENTITY_STORE_UNSUPPORTED`).
#[derive(Clone, Debug)]
pub struct DpapiIdentityProvider {
    pub store_root: PathBuf,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub device_identity_id: String,
    pub device_id: String,
    pub server_origin: String,
    pub revocation_generation: u64,
}

impl DpapiIdentityProvider {
    pub fn create_identity(&self) -> Result<DeviceIdentity, String> {
        let binding = IdentityBinding::current_user(
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
            &self.server_origin,
            self.revocation_generation,
        )
        .map_err(str::to_string)?;
        let store = IdentityStore::open(&self.store_root).map_err(str::to_string)?;
        store.create(binding).map_err(str::to_string)
    }

    pub fn load_or_create_for_pairing(&self) -> Result<DeviceIdentity, String> {
        match self.load_identity() {
            Ok(id) => Ok(id),
            Err(err) if err == "IDENTITY_NOT_FOUND" => self.create_identity(),
            Err(err) => Err(err),
        }
    }
}

impl IdentityProvider for DpapiIdentityProvider {
    fn load_identity(&self) -> Result<DeviceIdentity, String> {
        let binding = IdentityBinding::current_user(
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
            &self.server_origin,
            self.revocation_generation,
        )
        .map_err(str::to_string)?;
        let store = IdentityStore::open(&self.store_root).map_err(str::to_string)?;
        store.load(binding).map_err(str::to_string)
    }
}

/// Debug-only in-memory identity provider for cross-platform integration tests.
#[cfg(all(feature = "integration-fixture", debug_assertions))]
#[derive(Clone)]
pub struct FixtureIdentityProvider {
    pub os_user_sid: String,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub device_identity_id: String,
    pub device_id: String,
    pub server_origin: String,
    pub revocation_generation: u64,
    pub signing_seed: [u8; 32],
}

#[cfg(all(feature = "integration-fixture", debug_assertions))]
impl IdentityProvider for FixtureIdentityProvider {
    fn load_identity(&self) -> Result<DeviceIdentity, String> {
        DeviceIdentity::from_integration_fixture(
            &self.os_user_sid,
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
            &self.server_origin,
            self.revocation_generation,
            self.signing_seed,
        )
        .map_err(str::to_string)
    }
}

/// Pairing/enrollment helper reusing `ServerVerifiedSocket` and `PairingSession`.
pub struct WssPairingClient;

impl WssPairingClient {
    pub async fn start_pairing(
        endpoint: &WssEndpointConfig,
        identity: DeviceIdentity,
        bootstrap: PairingBootstrap,
    ) -> Result<PairingSession, String> {
        let pair_url = endpoint
            .pair_url
            .as_deref()
            .ok_or_else(|| "PAIR_URL_NOT_CONFIGURED".to_string())?;
        let socket = endpoint.connect_socket(pair_url).await?;
        PairingSession::attach(socket, identity, bootstrap)
            .await
            .map_err(|e| format!("PAIRING_ATTACH_FAILED:{e:?}"))
    }

    pub async fn complete_pairing(session: PairingSession) -> Result<DeviceIdentity, String> {
        session
            .finish()
            .await
            .map_err(|e| format!("PAIRING_FINISH_FAILED:{e:?}"))
    }
}

/// Lifecycle events emitted by the resident WSS runtime to synchronize host/UI state.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WssRuntimeEvent {
    Connected {
        epoch: u64,
        generation: u64,
    },
    Disconnected {
        epoch: u64,
        reason: String,
    },
    Reconnecting {
        epoch: u64,
        attempt: u32,
        backoff_ms: u64,
    },
    RemoteControl {
        epoch: u64,
        action: String,
    },
    CapabilityAcked {
        epoch: u64,
        revision: u64,
    },
    DispatchProcessed {
        epoch: u64,
        status: String,
    },
    Stopped {
        epoch: u64,
        reason: String,
    },
}

/// Outbound control signals sent into the resident WSS loop from Tauri/host commands.
#[derive(Clone, Debug)]
pub enum WssControlSignal {
    PushCapabilities {
        revision: u64,
        capabilities: Vec<&'static str>,
    },
    SendControlAndClose {
        action: &'static str,
    },
    Shutdown,
}

/// Handle to a running resident WSS connection loop.
/// Dropping this handle cancels the connection, triggers disconnect cleanup, and aborts the task.
pub struct WssConnectionHandle {
    epoch: u64,
    cmd_tx: mpsc::UnboundedSender<WssControlSignal>,
    shutdown_tx: watch::Sender<bool>,
    control: GatewayControlHandle,
    task: Option<tokio::task::JoinHandle<()>>,
}

impl WssConnectionHandle {
    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    pub fn push_capabilities(&self, revision: u64, capabilities: Vec<&'static str>) {
        let _ = self.cmd_tx.send(WssControlSignal::PushCapabilities {
            revision,
            capabilities,
        });
    }

    pub fn send_control_and_close(&self, action: &'static str) {
        let _ = self
            .cmd_tx
            .send(WssControlSignal::SendControlAndClose { action });
    }

    pub fn shutdown_now(&mut self) {
        let _ = self.cmd_tx.send(WssControlSignal::Shutdown);
        let _ = self.shutdown_tx.send(true);
        self.control.trigger_disconnect();
        if let Some(handle) = self.task.take() {
            handle.abort();
        }
    }

    pub async fn shutdown(mut self) {
        let _ = self.cmd_tx.send(WssControlSignal::Shutdown);
        let _ = self.shutdown_tx.send(true);
        self.control.trigger_disconnect();
        if let Some(mut handle) = self.task.take() {
            if tokio::time::timeout(Duration::from_secs(3), &mut handle)
                .await
                .is_err()
            {
                handle.abort();
            }
        }
    }

    /// Sends a terminal `CONTROL` frame (`STOP`/`REVOKE`/`DISCONNECT`) and waits up to
    /// `grace` for the runtime loop to flush the frame and close cleanly before aborting.
    pub async fn shutdown_after_control(mut self, action: &'static str, grace: Duration) {
        let _ = self
            .cmd_tx
            .send(WssControlSignal::SendControlAndClose { action });
        if let Some(mut handle) = self.task.take() {
            if tokio::time::timeout(grace, &mut handle).await.is_err() {
                let _ = self.shutdown_tx.send(true);
                handle.abort();
            }
        }
        self.control.trigger_disconnect();
    }

    pub fn is_finished(&self) -> bool {
        self.task.as_ref().is_none_or(|h| h.is_finished())
    }
}

impl Drop for WssConnectionHandle {
    fn drop(&mut self) {
        self.shutdown_now();
    }
}

fn run_handler_sync<R, F>(f: F) -> R
where
    F: FnOnce() -> R,
{
    match tokio::runtime::Handle::try_current() {
        Ok(handle) if handle.runtime_flavor() == tokio::runtime::RuntimeFlavor::MultiThread => {
            tokio::task::block_in_place(f)
        }
        _ => f(),
    }
}

/// Resident authenticated WSS runtime connecting `DeviceSession` to `GatewayDispatchHandler`.
pub struct GatewayWssRuntime;

impl GatewayWssRuntime {
    /// Spawns the resident WSS loop on the provided Tokio runtime handle.
    #[allow(clippy::too_many_arguments)]
    pub fn spawn<E, P, F>(
        rt: &tokio::runtime::Handle,
        epoch: u64,
        endpoint: WssEndpointConfig,
        identity_provider: Arc<P>,
        handler: Arc<Mutex<GatewayDispatchHandler<E>>>,
        control: GatewayControlHandle,
        initial_capability_revision: u64,
        on_event: F,
    ) -> WssConnectionHandle
    where
        E: EffectFencePort + Send + 'static,
        P: IdentityProvider + 'static,
        F: Fn(WssRuntimeEvent) + Send + Sync + 'static,
    {
        let (cmd_tx, mut cmd_rx) = mpsc::unbounded_channel::<WssControlSignal>();
        let (shutdown_tx, mut shutdown_rx) = watch::channel(false);
        let control_for_task = control.clone();
        let observer = Arc::new(on_event);

        let task = rt.spawn(async move {
            let mut attempt: u32 = 0;
            let mut backoff = endpoint.initial_backoff.max(Duration::from_millis(50));
            let max_backoff = endpoint.max_backoff.max(backoff);
            let mut cap_rev = initial_capability_revision;
            let mut latest_caps: Option<(u64, Vec<&'static str>)> = None;

            loop {
                if *shutdown_rx.borrow() || control_for_task.is_stopped_or_revoked() {
                    let reason = if control_for_task.is_revoked() {
                        "LOCAL_REVOKED"
                    } else if control_for_task.is_stopped() {
                        "LOCAL_STOPPED"
                    } else {
                        "SHUTDOWN"
                    };
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: reason.to_string(),
                    });
                    return;
                }

                // Drain any pending commands before connecting.
                let mut abort_before_connect = false;
                while let Ok(sig) = cmd_rx.try_recv() {
                    match sig {
                        WssControlSignal::PushCapabilities {
                            revision,
                            capabilities,
                        } => {
                            cap_rev = cap_rev.max(revision);
                            latest_caps = Some((revision, capabilities));
                        }
                        WssControlSignal::SendControlAndClose { action } => {
                            if matches!(action, "STOP" | "REVOKE" | "DISCONNECT") {
                                abort_before_connect = true;
                            }
                        }
                        WssControlSignal::Shutdown => {
                            abort_before_connect = true;
                        }
                    }
                }
                if abort_before_connect {
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: "SHUTDOWN_REQUESTED".to_string(),
                    });
                    return;
                }

                let identity = match identity_provider.load_identity() {
                    Ok(id) => id,
                    Err(err) => {
                        observer(WssRuntimeEvent::Disconnected {
                            epoch,
                            reason: format!("IDENTITY_LOAD_FAILED:{err}"),
                        });
                        if !sleep_backoff(
                            epoch,
                            &mut attempt,
                            &mut backoff,
                            max_backoff,
                            &mut shutdown_rx,
                            &mut cmd_rx,
                            &control_for_task,
                            &observer,
                        )
                        .await
                        {
                            return;
                        }
                        continue;
                    }
                };

                let socket = match endpoint.connect_socket(&endpoint.connect_url).await {
                    Ok(s) => s,
                    Err(err) => {
                        observer(WssRuntimeEvent::Disconnected { epoch, reason: err });
                        if !sleep_backoff(
                            epoch,
                            &mut attempt,
                            &mut backoff,
                            max_backoff,
                            &mut shutdown_rx,
                            &mut cmd_rx,
                            &control_for_task,
                            &observer,
                        )
                        .await
                        {
                            return;
                        }
                        continue;
                    }
                };

                let mut session = match DeviceSession::connect(socket, identity).await {
                    Ok(s) => s,
                    Err(err) => {
                        observer(WssRuntimeEvent::Disconnected {
                            epoch,
                            reason: format!("SESSION_AUTH_FAILED:{err:?}"),
                        });
                        if !sleep_backoff(
                            epoch,
                            &mut attempt,
                            &mut backoff,
                            max_backoff,
                            &mut shutdown_rx,
                            &mut cmd_rx,
                            &control_for_task,
                            &observer,
                        )
                        .await
                        {
                            return;
                        }
                        continue;
                    }
                };

                if let Err(err) = session.heartbeat().await {
                    session.close().await;
                    observer(WssRuntimeEvent::Disconnected {
                        epoch,
                        reason: format!("INITIAL_HEARTBEAT_FAILED:{err:?}"),
                    });
                    if !sleep_backoff(
                        epoch,
                        &mut attempt,
                        &mut backoff,
                        max_backoff,
                        &mut shutdown_rx,
                        &mut cmd_rx,
                        &control_for_task,
                        &observer,
                    )
                    .await
                    {
                        return;
                    }
                    continue;
                }

                let generation = session.generation();
                let (reconnected, initial_caps) = run_handler_sync(|| {
                    let Ok(mut h) = handler.lock() else {
                        return (false, Vec::new());
                    };
                    let ok = h.mark_reconnected(generation, !control_for_task.is_user_paused());
                    let caps = h.advertised_capabilities();
                    (ok, caps)
                });

                if !reconnected {
                    let _ = session.send_control("STOP").await;
                    session.close().await;
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: "HANDLER_STOPPED_OR_REVOKED".to_string(),
                    });
                    return;
                }

                // Reset backoff on a fully authenticated, heartbeat-verified session.
                attempt = 0;
                backoff = endpoint.initial_backoff.max(Duration::from_millis(50));

                // Push live capabilities immediately on connect/reconnect.
                cap_rev = cap_rev.saturating_add(1);
                let (send_rev, send_caps) = match latest_caps.take() {
                    Some((r, c)) => (r.max(cap_rev), c),
                    None => (cap_rev, initial_caps),
                };
                cap_rev = send_rev;
                if let Err(err) = session.send_capability_update(send_rev, &send_caps).await {
                    session.close().await;
                    control_for_task.trigger_disconnect();
                    observer(WssRuntimeEvent::Disconnected {
                        epoch,
                        reason: format!("CAPABILITY_UPDATE_FAILED:{err:?}"),
                    });
                    if !sleep_backoff(
                        epoch,
                        &mut attempt,
                        &mut backoff,
                        max_backoff,
                        &mut shutdown_rx,
                        &mut cmd_rx,
                        &control_for_task,
                        &observer,
                    )
                    .await
                    {
                        return;
                    }
                    continue;
                }

                observer(WssRuntimeEvent::Connected { epoch, generation });

                // Inner authenticated session loop.
                let hb_interval = endpoint.effective_heartbeat_interval();
                let mut last_hb = Instant::now();
                let mut hb_pending = false;
                let mut terminal_stop = false;
                let disconnect_reason: String;

                loop {
                    if *shutdown_rx.borrow() {
                        let _ = session.send_control("DISCONNECT").await;
                        terminal_stop = true;
                        disconnect_reason = "SHUTDOWN".to_string();
                        break;
                    }
                    if control_for_task.is_revoked() {
                        let _ = session.send_control("REVOKE").await;
                        terminal_stop = true;
                        disconnect_reason = "LOCAL_REVOKED".to_string();
                        break;
                    }
                    if control_for_task.is_stopped() {
                        let _ = session.send_control("STOP").await;
                        terminal_stop = true;
                        disconnect_reason = "LOCAL_STOPPED".to_string();
                        break;
                    }
                    if last_hb.elapsed() >= hb_interval {
                        if hb_pending {
                            disconnect_reason = "HEARTBEAT_TIMEOUT".to_string();
                            break;
                        }
                        if let Err(err) = session.send_heartbeat().await {
                            disconnect_reason = format!("HEARTBEAT_SEND_FAILED:{err:?}");
                            break;
                        }
                        hb_pending = true;
                        last_hb = Instant::now();
                    }

                    tokio::select! {
                        biased;
                        maybe_sig = cmd_rx.recv() => {
                            match maybe_sig {
                                Some(WssControlSignal::PushCapabilities { revision, capabilities }) => {
                                    cap_rev = cap_rev.max(revision);
                                    if let Err(err) = session.send_capability_update(cap_rev, &capabilities).await {
                                        disconnect_reason = format!("CAPABILITY_SEND_FAILED:{err:?}");
                                        break;
                                    }
                                }
                                Some(WssControlSignal::SendControlAndClose { action }) => {
                                    let _ = session.send_control(action).await;
                                    terminal_stop = matches!(action, "STOP" | "REVOKE" | "DISCONNECT");
                                    disconnect_reason = format!("LOCAL_CONTROL:{action}");
                                    break;
                                }
                                Some(WssControlSignal::Shutdown) | None => {
                                    let _ = session.send_control("DISCONNECT").await;
                                    terminal_stop = true;
                                    disconnect_reason = "SHUTDOWN".to_string();
                                    break;
                                }
                            }
                        }
                        _ = shutdown_rx.changed() => {
                            if *shutdown_rx.borrow() {
                                let (ctrl_action, reason) = if control_for_task.is_revoked() {
                                    ("REVOKE", "LOCAL_REVOKED")
                                } else if control_for_task.is_stopped() {
                                    ("STOP", "LOCAL_STOPPED")
                                } else {
                                    ("DISCONNECT", "SHUTDOWN")
                                };
                                let _ = session.send_control(ctrl_action).await;
                                terminal_stop = true;
                                disconnect_reason = reason.to_string();
                                break;
                            }
                        }
                        inbound = session.receive_inbound_with_timeout(POLL_TICK) => {
                            match inbound {
                                Ok(Some(InboundSessionMessage::Dispatch(env))) => {
                                    let res = run_handler_sync(|| {
                                        let Ok(mut h) = handler.lock() else {
                                            return serde_json::json!({
                                                "version": "1.2",
                                                "kind": "DISPATCH_RESULT",
                                                "dispatchId": env.get("dispatchId").and_then(|v| v.as_str()).unwrap_or(""),
                                                "toolIntentId": env.get("toolIntentId").and_then(|v| v.as_str()).unwrap_or(""),
                                                "status": "FAILED",
                                                "error": "DISPATCH_HANDLER_POISONED",
                                            });
                                        };
                                        h.handle_dispatch(session.identity(), &env, now_ms())
                                    });
                                    let status = res
                                        .get("status")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("UNKNOWN")
                                        .to_string();
                                    if let Err(err) = session.send_dispatch_result(&res).await {
                                        disconnect_reason = format!("DISPATCH_RESULT_SEND_FAILED:{err:?}");
                                        break;
                                    }
                                    observer(WssRuntimeEvent::DispatchProcessed { epoch, status });
                                }
                                Ok(Some(InboundSessionMessage::ReceiptQuery { tool_intent_id })) => {
                                    let res = run_handler_sync(|| {
                                        let Ok(h) = handler.lock() else {
                                            return serde_json::json!({
                                                "version": "1.2",
                                                "kind": "RECEIPT_RESULT",
                                                "toolIntentId": tool_intent_id,
                                                "sent": false,
                                            });
                                        };
                                        h.handle_receipt_query(&tool_intent_id)
                                    });
                                    if let Err(err) = session.send_receipt_result(&res).await {
                                        disconnect_reason = format!("RECEIPT_RESULT_SEND_FAILED:{err:?}");
                                        break;
                                    }
                                }
                                Ok(Some(InboundSessionMessage::HeartbeatAck { .. })) => {
                                    hb_pending = false;
                                }
                                Ok(Some(InboundSessionMessage::CapabilityAck { revision })) => {
                                    observer(WssRuntimeEvent::CapabilityAcked { epoch, revision });
                                }
                                Ok(Some(InboundSessionMessage::Control { action })) => {
                                    match action.as_str() {
                                        "REVOKE" => {
                                            control_for_task.trigger_revoke();
                                            run_handler_sync(|| {
                                                if let Ok(mut h) = handler.try_lock() {
                                                    h.trigger_revoke();
                                                }
                                            });
                                            observer(WssRuntimeEvent::RemoteControl {
                                                epoch,
                                                action: action.clone(),
                                            });
                                            terminal_stop = true;
                                            disconnect_reason = "REMOTE_REVOKE".to_string();
                                            break;
                                        }
                                        "STOP" => {
                                            control_for_task.trigger_local_stop();
                                            run_handler_sync(|| {
                                                if let Ok(mut h) = handler.try_lock() {
                                                    h.trigger_local_stop();
                                                }
                                            });
                                            observer(WssRuntimeEvent::RemoteControl {
                                                epoch,
                                                action: action.clone(),
                                            });
                                            terminal_stop = true;
                                            disconnect_reason = "REMOTE_STOP".to_string();
                                            break;
                                        }
                                        "PAUSE" => {
                                            control_for_task.set_paused(true);
                                            let caps = run_handler_sync(|| {
                                                if let Ok(mut h) = handler.try_lock() {
                                                    h.set_paused(true);
                                                    h.advertised_capabilities()
                                                } else {
                                                    Vec::new()
                                                }
                                            });
                                            observer(WssRuntimeEvent::RemoteControl {
                                                epoch,
                                                action: action.clone(),
                                            });
                                            cap_rev = cap_rev.saturating_add(1);
                                            let _ = session.send_capability_update(cap_rev, &caps).await;
                                        }
                                        _ => {}
                                    }
                                }
                                Ok(None) => {}
                                Err(err) => {
                                    disconnect_reason = format!("SESSION_RECV_ERROR:{err:?}");
                                    break;
                                }
                            }
                        }
                    }
                }

                // Always clean up socket & cancel in-flight native work on disconnect.
                session.close().await;
                control_for_task.trigger_disconnect();
                run_handler_sync(|| {
                    if let Ok(mut h) = handler.try_lock() {
                        h.trigger_disconnect();
                    }
                });
                observer(WssRuntimeEvent::Disconnected {
                    epoch,
                    reason: disconnect_reason.clone(),
                });

                if terminal_stop
                    || *shutdown_rx.borrow()
                    || control_for_task.is_stopped_or_revoked()
                {
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: disconnect_reason,
                    });
                    return;
                }

                if !sleep_backoff(
                    epoch,
                    &mut attempt,
                    &mut backoff,
                    max_backoff,
                    &mut shutdown_rx,
                    &mut cmd_rx,
                    &control_for_task,
                    &observer,
                )
                .await
                {
                    return;
                }
            }
        });

        WssConnectionHandle {
            epoch,
            cmd_tx,
            shutdown_tx,
            control,
            task: Some(task),
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn sleep_backoff<F>(
    epoch: u64,
    attempt: &mut u32,
    backoff: &mut Duration,
    max_backoff: Duration,
    shutdown_rx: &mut watch::Receiver<bool>,
    cmd_rx: &mut mpsc::UnboundedReceiver<WssControlSignal>,
    control: &GatewayControlHandle,
    observer: &Arc<F>,
) -> bool
where
    F: Fn(WssRuntimeEvent) + Send + Sync + 'static,
{
    if *shutdown_rx.borrow() || control.is_stopped_or_revoked() {
        observer(WssRuntimeEvent::Stopped {
            epoch,
            reason: "STOPPED_BEFORE_BACKOFF".to_string(),
        });
        return false;
    }
    *attempt = attempt.saturating_add(1);
    let wait = *backoff;
    *backoff = (*backoff * 2).min(max_backoff);
    observer(WssRuntimeEvent::Reconnecting {
        epoch,
        attempt: *attempt,
        backoff_ms: u64::try_from(wait.as_millis()).unwrap_or(u64::MAX),
    });

    let sleep = tokio::time::sleep(wait);
    tokio::pin!(sleep);
    loop {
        tokio::select! {
            biased;
            _ = shutdown_rx.changed() => {
                if *shutdown_rx.borrow() {
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: "SHUTDOWN_DURING_BACKOFF".to_string(),
                    });
                    return false;
                }
            }
            maybe_sig = cmd_rx.recv() => {
                match maybe_sig {
                    Some(WssControlSignal::Shutdown)
                    | Some(WssControlSignal::SendControlAndClose { action: "STOP" | "REVOKE" | "DISCONNECT" })
                    | None => {
                        observer(WssRuntimeEvent::Stopped {
                            epoch,
                            reason: "CONTROL_DURING_BACKOFF".to_string(),
                        });
                        return false;
                    }
                    Some(WssControlSignal::PushCapabilities { .. })
                    | Some(WssControlSignal::SendControlAndClose { .. }) => {}
                }
            }
            _ = &mut sleep => {
                return !control.is_stopped_or_revoked();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::authority_gate::{DriverRuntimeStatus, DriverScopeBinding, EffectFencePort};
    use crate::runtime::RealDriverContext;
    use aiagent_device_core::journal::{BeginResult, EffectState};
    use aiagent_device_core::protocol::Epoch;
    use std::sync::atomic::{AtomicBool, Ordering};

    struct NoopFence;
    impl EffectFencePort for NoopFence {
        fn precheck(
            &self,
            _intent_id: &str,
            _fingerprint: &str,
            _attempt_id: &str,
            _grant_nonce: &str,
        ) -> Result<Option<BeginResult>, String> {
            Ok(None)
        }
        fn begin(
            &mut self,
            _intent_id: &str,
            _fingerprint: &str,
            _attempt_id: &str,
            _grant_nonce: &str,
            _permit_nonce: &str,
        ) -> Result<BeginResult, String> {
            Ok(BeginResult::StartedNew)
        }
        fn check_before_delivery(&self, _intent_id: &str) -> Result<(), String> {
            Ok(())
        }
        fn finish(&mut self, _intent_id: &str, _state: EffectState) -> Result<(), String> {
            Ok(())
        }
        fn state(&self, _intent_id: &str) -> Result<Option<EffectState>, String> {
            Ok(None)
        }
    }

    struct FailingIdentityProvider;
    impl IdentityProvider for FailingIdentityProvider {
        fn load_identity(&self) -> Result<DeviceIdentity, String> {
            Err("NO_TEST_IDENTITY".to_string())
        }
    }

    #[test]
    fn connection_epoch_is_strictly_monotonic() {
        let a = next_connection_epoch();
        let b = next_connection_epoch();
        assert!(b > a);
    }

    #[test]
    fn wss_runtime_shutdown_stops_cleanly_during_backoff() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let stopped = Arc::new(AtomicBool::new(false));
        let stopped_obs = Arc::clone(&stopped);
        let status = DriverRuntimeStatus {
            real_drivers_enabled: true,
            online: false,
            paused: false,
            stopped: false,
            emergency_stopped: false,
            revoked: false,
            server_verifying_key: [0u8; 32],
            active_scope: DriverScopeBinding {
                device_id: "d".into(),
                user_id: "u".into(),
                tenant_id: "t".into(),
                workspace_id: "w".into(),
                device_identity_id: "i".into(),
                os_user: "o".into(),
                run_id: "r".into(),
                task_id: "k".into(),
                attempt_id: "a".into(),
                device_claim_epoch: Epoch(1),
                lease_epoch: Epoch(1),
                goal_revision: Epoch(1),
                restore_incarnation: Epoch(0),
                connection_generation: Epoch(1),
                policy_revision: Epoch(1),
                revocation_generation: Epoch(0),
            },
        };
        let handler = GatewayDispatchHandler::new(status, RealDriverContext::default(), NoopFence);
        let control = handler.control_handle();
        let shared = Arc::new(Mutex::new(handler));
        let mut endpoint =
            WssEndpointConfig::production("wss://127.0.0.1:1/v1/device/connect".into()).unwrap();
        endpoint.initial_backoff = Duration::from_secs(30);
        rt.block_on(async move {
            let handle = GatewayWssRuntime::spawn(
                &tokio::runtime::Handle::current(),
                next_connection_epoch(),
                endpoint,
                Arc::new(FailingIdentityProvider),
                shared,
                control,
                1,
                move |evt| {
                    if matches!(evt, WssRuntimeEvent::Stopped { .. }) {
                        stopped_obs.store(true, Ordering::SeqCst);
                    }
                },
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
            handle.shutdown().await;
        });
        assert!(stopped.load(Ordering::SeqCst));
    }
}
