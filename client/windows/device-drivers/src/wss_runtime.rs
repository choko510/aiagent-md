//! Production resident authenticated WSS connection loop, DPAPI identity provider,
//! pairing/enrollment helper, capability sync, remote/local Stop & Revoke handling,
//! reconnect with bounded backoff, old-connection invalidation, and clean shutdown.

use crate::authority_gate::{EffectFencePort, GateError};
use crate::gateway_dispatch::{
    execute_prepared_dispatch, DispatchPrepOutcome, GatewayControlHandle, GatewayDispatchHandler,
    PreparedDispatch,
};
use aiagent_device_core::identity::{DeviceIdentity, IdentityBinding, IdentityStore};
use aiagent_device_core::pairing_session::{PairingBootstrap, PairingSession};
use aiagent_device_core::session::{DeviceSession, InboundSessionMessage};
use aiagent_device_exec::CancelToken;
use aiagent_device_transport::{
    parse_ca_pin_sha256, validate_explicit_wss_endpoint, ServerVerifiedSocket,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::{mpsc, watch, OwnedSemaphorePermit, Semaphore};

const MIN_HEARTBEAT_INTERVAL: Duration = Duration::from_millis(100);
const MAX_HEARTBEAT_INTERVAL: Duration = Duration::from_secs(30);
const MIN_BACKOFF: Duration = Duration::from_millis(50);
/// Hard upper bound on concurrent in-flight DISPATCH execution workers per WSS session.
pub const MAX_INFLIGHT_DISPATCHES: usize = 4;
const WORKER_DRAIN_TIMEOUT: Duration = Duration::from_secs(2);

struct WorkerCompletion {
    generation: u64,
    prepared: Box<PreparedDispatch>,
    result: Result<Value, GateError>,
    _permit: OwnedSemaphorePermit,
}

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

/// Computes bounded equal-jitter backoff (`[base/2, base]` clamped to `[50ms, max_backoff]`)
/// to prevent thundering-herd reconnect storms on gateway restart.
pub fn compute_jittered_backoff(base: Duration, max_backoff: Duration, entropy: u64) -> Duration {
    let ceiling = max_backoff.max(MIN_BACKOFF);
    let clamped = base.clamp(MIN_BACKOFF, ceiling);
    let total_ms = u64::try_from(clamped.as_millis()).unwrap_or(u64::MAX);
    let half_ms = total_ms / 2;
    let spread = total_ms.saturating_sub(half_ms);
    let jitter_ms = if spread == 0 {
        0
    } else {
        entropy % (spread.saturating_add(1))
    };
    Duration::from_millis(half_ms.saturating_add(jitter_ms)).clamp(MIN_BACKOFF, ceiling)
}

fn backoff_entropy(epoch: u64, attempt: u32) -> u64 {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let mut hasher = Sha256::new();
    hasher.update(nanos.to_le_bytes());
    hasher.update(epoch.to_le_bytes());
    hasher.update(attempt.to_le_bytes());
    hasher.update(std::process::id().to_le_bytes());
    let digest = hasher.finalize();
    u64::from_le_bytes([
        digest[0], digest[1], digest[2], digest[3], digest[4], digest[5], digest[6], digest[7],
    ])
}

/// Endpoint and timing configuration for the authenticated WSS device connection.
#[derive(Clone, Debug)]
pub struct WssEndpointConfig {
    pub connect_url: String,
    pub pair_url: Option<String>,
    pub ca_pin_sha256: Option<String>,
    pub auto_reconnect: bool,
    pub heartbeat_interval: Duration,
    pub initial_backoff: Duration,
    pub max_backoff: Duration,
    #[cfg(all(feature = "integration-fixture", debug_assertions))]
    pub test_ca_der: Option<Vec<u8>>,
}

impl WssEndpointConfig {
    pub fn production(connect_url: String) -> Result<Self, &'static str> {
        let trimmed = validate_explicit_wss_endpoint(connect_url.trim())
            .map_err(|_| "INVALID_WSS_ENDPOINT")?;
        Ok(Self {
            connect_url: trimmed,
            pair_url: None,
            ca_pin_sha256: None,
            auto_reconnect: true,
            heartbeat_interval: Duration::from_secs(5),
            initial_backoff: Duration::from_millis(250),
            max_backoff: Duration::from_secs(30),
            #[cfg(all(feature = "integration-fixture", debug_assertions))]
            test_ca_der: None,
        })
    }

    pub fn with_pair_url(mut self, pair_url: String) -> Result<Self, &'static str> {
        let trimmed = validate_explicit_wss_endpoint(pair_url.trim())
            .map_err(|_| "INVALID_WSS_PAIR_ENDPOINT")?;
        self.pair_url = Some(trimmed);
        Ok(self)
    }

    pub fn with_auto_reconnect(mut self, auto_reconnect: bool) -> Self {
        self.auto_reconnect = auto_reconnect;
        self
    }

    pub fn with_ca_pin_sha256(mut self, pin: Option<String>) -> Result<Self, &'static str> {
        match pin {
            Some(raw) if !raw.trim().is_empty() => {
                let normalized = raw.trim().to_ascii_lowercase();
                parse_ca_pin_sha256(&normalized).map_err(|_| "INVALID_CA_PIN_SHA256")?;
                self.ca_pin_sha256 = Some(normalized);
            }
            _ => {
                self.ca_pin_sha256 = None;
            }
        }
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
            return ServerVerifiedSocket::connect_with_test_ca_and_pin(
                url,
                roots,
                self.ca_pin_sha256.as_deref(),
            )
            .await
            .map_err(|e| format!("WSS_CONNECT_FAILED:{e:?}"));
        }
        ServerVerifiedSocket::connect_with_pin(url, self.ca_pin_sha256.as_deref())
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
    DispatchStarted {
        epoch: u64,
        dispatch_id: String,
        tool_intent_id: String,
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
        if matches!(action, "STOP" | "REVOKE" | "DISCONNECT") {
            self.control.trigger_disconnect();
        }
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

struct InflightCleanupGuard<E: crate::authority_gate::EffectFencePort + Send + 'static> {
    handler: Arc<Mutex<GatewayDispatchHandler<E>>>,
    intents: HashMap<String, CancelToken>,
}

impl<E: crate::authority_gate::EffectFencePort + Send + 'static> InflightCleanupGuard<E> {
    fn new(handler: Arc<Mutex<GatewayDispatchHandler<E>>>) -> Self {
        Self {
            handler,
            intents: HashMap::new(),
        }
    }

    fn cancel_all(&self) {
        for tok in self.intents.values() {
            tok.cancel();
        }
    }
}

impl<E: crate::authority_gate::EffectFencePort + Send + 'static> Drop for InflightCleanupGuard<E> {
    fn drop(&mut self) {
        if self.intents.is_empty() {
            return;
        }
        self.cancel_all();
        let remaining_ids: Vec<String> = self.intents.keys().cloned().collect();
        self.intents.clear();
        if let Ok(mut h) = self.handler.lock() {
            for intent_id in &remaining_ids {
                h.abandon_inflight_dispatch(intent_id);
            }
        }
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
            let worker_sem = Arc::new(Semaphore::new(MAX_INFLIGHT_DISPATCHES));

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
                        if !endpoint.auto_reconnect {
                            observer(WssRuntimeEvent::Stopped {
                                epoch,
                                reason: "AUTO_RECONNECT_DISABLED".to_string(),
                            });
                            break;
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
                        continue;
                    }
                };

                let socket = match endpoint.connect_socket(&endpoint.connect_url).await {
                    Ok(s) => s,
                    Err(err) => {
                        observer(WssRuntimeEvent::Disconnected { epoch, reason: err });
                        if !endpoint.auto_reconnect {
                            observer(WssRuntimeEvent::Stopped {
                                epoch,
                                reason: "AUTO_RECONNECT_DISABLED".to_string(),
                            });
                            break;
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
                        if !endpoint.auto_reconnect {
                            observer(WssRuntimeEvent::Stopped {
                                epoch,
                                reason: "AUTO_RECONNECT_DISABLED".to_string(),
                            });
                            break;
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
                        continue;
                    }
                };

                if let Err(err) = session.heartbeat().await {
                    session.close().await;
                    observer(WssRuntimeEvent::Disconnected {
                        epoch,
                        reason: format!("INITIAL_HEARTBEAT_FAILED:{err:?}"),
                    });
                    if !endpoint.auto_reconnect {
                        observer(WssRuntimeEvent::Stopped {
                            epoch,
                            reason: "AUTO_RECONNECT_DISABLED".to_string(),
                        });
                        break;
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
                    if !endpoint.auto_reconnect {
                        observer(WssRuntimeEvent::Stopped {
                            epoch,
                            reason: "AUTO_RECONNECT_DISABLED".to_string(),
                        });
                        break;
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
                    continue;
                }

                observer(WssRuntimeEvent::Connected { epoch, generation });

                // Inner authenticated session loop with separated bounded DISPATCH workers.
                // Receive loop NEVER blocks on dispatch execution, so STOP/REVOKE/PAUSE/Heartbeat/
                // RECEIPT_QUERY/Disconnect are always processed promptly.
                let hb_interval = endpoint.effective_heartbeat_interval();
                let mut last_hb = Instant::now();
                let mut hb_pending = false;
                let mut terminal_stop = false;
                let disconnect_reason: String;

                let (worker_done_tx, mut worker_done_rx) =
                    mpsc::channel::<WorkerCompletion>(MAX_INFLIGHT_DISPATCHES * 2);
                let mut inflight_guard = InflightCleanupGuard::new(Arc::clone(&handler));
                let control_notify = control_for_task.state_notify();

                loop {
                    // Register Notify waiter BEFORE checking atomic control flags to avoid missed wakeups.
                    let state_notified = control_notify.notified();
                    tokio::pin!(state_notified);
                    state_notified.as_mut().enable();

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

                    let recv_wait = hb_interval
                        .saturating_sub(last_hb.elapsed())
                        .max(Duration::from_millis(1));

                    tokio::select! {
                        biased;
                        _ = &mut state_notified => {
                            // Control state changed (stop/revoke/pause/disconnect); re-evaluate immediately.
                            continue;
                        }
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
                        Some(done) = worker_done_rx.recv() => {
                            inflight_guard.intents.remove(done.prepared.tool_intent_id());
                            if done.generation != generation {
                                let stale_id = done.prepared.tool_intent_id().to_owned();
                                run_handler_sync(|| {
                                    if let Ok(mut h) = handler.lock() {
                                        h.abandon_inflight_dispatch(&stale_id);
                                    }
                                });
                                continue;
                            }
                            let res = run_handler_sync(|| {
                                let Ok(mut h) = handler.lock() else {
                                    return serde_json::json!({
                                        "version": "1.2",
                                        "kind": "DISPATCH_RESULT",
                                        "dispatchId": done.prepared.dispatch_id(),
                                        "toolIntentId": done.prepared.tool_intent_id(),
                                        "status": "UNKNOWN",
                                        "error": "DISPATCH_HANDLER_POISONED",
                                    });
                                };
                                h.finalize_prepared_dispatch(
                                    session.identity(),
                                    *done.prepared,
                                    done.result,
                                    generation,
                                )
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
                        inbound = session.receive_inbound_with_timeout(recv_wait) => {
                            match inbound {
                                Ok(Some(InboundSessionMessage::Dispatch(env))) => {
                                    let dispatch_id = env
                                        .get("dispatchId")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("")
                                        .to_owned();
                                    let tool_intent_id = env
                                        .get("toolIntentId")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("")
                                        .to_owned();

                                    let Ok(permit) = Arc::clone(&worker_sem).try_acquire_owned() else {
                                        let busy = serde_json::json!({
                                            "version": "1.2",
                                            "kind": "DISPATCH_RESULT",
                                            "dispatchId": dispatch_id,
                                            "toolIntentId": tool_intent_id,
                                            "status": "REJECTED_PRE_SEND",
                                            "error": "DISPATCH_CONCURRENCY_LIMIT_EXCEEDED",
                                        });
                                        if let Err(err) = session.send_dispatch_result(&busy).await {
                                            disconnect_reason = format!("DISPATCH_RESULT_SEND_FAILED:{err:?}");
                                            break;
                                        }
                                        observer(WssRuntimeEvent::DispatchProcessed {
                                            epoch,
                                            status: "REJECTED_PRE_SEND".to_string(),
                                        });
                                        continue;
                                    };

                                    let prep = run_handler_sync(|| {
                                        let Ok(mut h) = handler.lock() else {
                                            return DispatchPrepOutcome::Immediate(serde_json::json!({
                                                "version": "1.2",
                                                "kind": "DISPATCH_RESULT",
                                                "dispatchId": dispatch_id,
                                                "toolIntentId": tool_intent_id,
                                                "status": "UNKNOWN",
                                                "error": "DISPATCH_HANDLER_POISONED",
                                            }));
                                        };
                                        h.prepare_dispatch(session.identity(), &env, now_ms())
                                    });

                                    match prep {
                                        DispatchPrepOutcome::Immediate(res) => {
                                            drop(permit);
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
                                        DispatchPrepOutcome::Admitted(prepared) => {
                                            let started_dispatch_id = prepared.dispatch_id().to_owned();
                                            let started_intent_id = prepared.tool_intent_id().to_owned();
                                            inflight_guard.intents.insert(
                                                started_intent_id.clone(),
                                                prepared.cancel_token(),
                                            );
                                            observer(WssRuntimeEvent::DispatchStarted {
                                                epoch,
                                                dispatch_id: started_dispatch_id,
                                                tool_intent_id: started_intent_id,
                                            });
                                            let tx = worker_done_tx.clone();
                                            tokio::task::spawn_blocking(move || {
                                                let result = std::panic::catch_unwind(
                                                    std::panic::AssertUnwindSafe(|| {
                                                        execute_prepared_dispatch(&prepared)
                                                    }),
                                                )
                                                .unwrap_or_else(|_| {
                                                    Err(crate::authority_gate::GateError::DriverUnknown(
                                                        "DISPATCH_WORKER_PANICKED".into(),
                                                    ))
                                                });
                                                let _ = tx.blocking_send(WorkerCompletion {
                                                    generation,
                                                    prepared,
                                                    result,
                                                    _permit: permit,
                                                });
                                            });
                                        }
                                    }
                                }
                                Ok(Some(InboundSessionMessage::ReceiptQuery { tool_intent_id })) => {
                                    let res = run_handler_sync(|| {
                                        let Ok(h) = handler.lock() else {
                                            return serde_json::json!({
                                                "version": "1.2",
                                                "kind": "RECEIPT_RESULT",
                                                "toolIntentId": tool_intent_id,
                                                "sent": false,
                                                "status": "UNKNOWN",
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
                                            for tok in inflight_guard.intents.values() {
                                                tok.cancel();
                                            }
                                            control_for_task.trigger_revoke();
                                            run_handler_sync(|| {
                                                if let Ok(mut h) = handler.lock() {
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
                                            for tok in inflight_guard.intents.values() {
                                                tok.cancel();
                                            }
                                            control_for_task.trigger_local_stop();
                                            run_handler_sync(|| {
                                                if let Ok(mut h) = handler.lock() {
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
                                            for tok in inflight_guard.intents.values() {
                                                tok.cancel();
                                            }
                                            control_for_task.set_paused(true);
                                            let caps = run_handler_sync(|| {
                                                if let Ok(mut h) = handler.lock() {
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

                // Always clean up socket, cancel all in-flight workers, and drain/reclaim them
                // so LocalJournal transitions every interrupted InFlight intent to Unknown.
                for tok in inflight_guard.intents.values() {
                    tok.cancel();
                }
                control_for_task.trigger_disconnect();
                session.close().await;
                run_handler_sync(|| {
                    if let Ok(mut h) = handler.lock() {
                        h.trigger_disconnect();
                    }
                });
                if !inflight_guard.intents.is_empty() {
                    let drain_deadline = tokio::time::Instant::now() + WORKER_DRAIN_TIMEOUT;
                    while !inflight_guard.intents.is_empty() {
                        let remaining = drain_deadline
                            .saturating_duration_since(tokio::time::Instant::now());
                        if remaining.is_zero() {
                            break;
                        }
                        match tokio::time::timeout(remaining, worker_done_rx.recv()).await {
                            Ok(Some(done)) => {
                                let intent_id = done.prepared.tool_intent_id().to_owned();
                                inflight_guard.intents.remove(&intent_id);
                                run_handler_sync(|| {
                                    if let Ok(mut h) = handler.lock() {
                                        h.abandon_inflight_dispatch(&intent_id);
                                    }
                                });
                            }
                            Ok(None) | Err(_) => break,
                        }
                    }
                    if !inflight_guard.intents.is_empty() {
                        let remaining_ids: Vec<String> = inflight_guard.intents.keys().cloned().collect();
                        run_handler_sync(|| {
                            if let Ok(mut h) = handler.lock() {
                                for intent_id in &remaining_ids {
                                    h.abandon_inflight_dispatch(intent_id);
                                }
                            }
                        });
                        inflight_guard.intents.clear();
                    }
                }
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
    let wait = compute_jittered_backoff(*backoff, max_backoff, backoff_entropy(epoch, *attempt));
    *backoff = (*backoff * 2).min(max_backoff);
    observer(WssRuntimeEvent::Reconnecting {
        epoch,
        attempt: *attempt,
        backoff_ms: u64::try_from(wait.as_millis()).unwrap_or(u64::MAX),
    });

    let control_notify = control.state_notify();
    let sleep = tokio::time::sleep(wait);
    tokio::pin!(sleep);
    loop {
        let state_notified = control_notify.notified();
        tokio::pin!(state_notified);
        state_notified.as_mut().enable();
        if control.is_stopped_or_revoked() {
            observer(WssRuntimeEvent::Stopped {
                epoch,
                reason: "STOPPED_DURING_BACKOFF".to_string(),
            });
            return false;
        }
        tokio::select! {
            biased;
            _ = &mut state_notified => {
                if control.is_stopped_or_revoked() {
                    observer(WssRuntimeEvent::Stopped {
                        epoch,
                        reason: "STOPPED_DURING_BACKOFF".to_string(),
                    });
                    return false;
                }
            }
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

    #[test]
    fn backoff_jitter_stays_within_bounds_and_varies_across_entropy() {
        let base = Duration::from_secs(4);
        let max_b = Duration::from_secs(30);
        let mut distinct = std::collections::HashSet::new();
        for seed in 0u64..32 {
            let d = compute_jittered_backoff(base, max_b, seed.wrapping_mul(137));
            assert!(d >= Duration::from_secs(2) && d <= Duration::from_secs(4));
            distinct.insert(d.as_millis());
        }
        assert!(distinct.len() > 8, "jitter should spread reconnect delays");
    }

    #[test]
    fn wss_runtime_notify_wakes_immediately_on_local_stop_during_backoff() {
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
        let control_trigger = control.clone();
        let shared = Arc::new(Mutex::new(handler));
        let mut endpoint =
            WssEndpointConfig::production("wss://127.0.0.1:1/v1/device/connect".into()).unwrap();
        endpoint.initial_backoff = Duration::from_secs(30);
        let start = Instant::now();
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
            tokio::time::sleep(Duration::from_millis(30)).await;
            // Trigger local E-stop via GatewayControlHandle; Notify must wake backoff immediately.
            control_trigger.trigger_local_stop();
            for _ in 0..40 {
                if handle.is_finished() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            assert!(
                handle.is_finished(),
                "runtime should exit promptly on Notify"
            );
        });
        assert!(stopped.load(Ordering::SeqCst));
        assert!(start.elapsed() < Duration::from_secs(2));
    }
}
