//! Runtime lifecycle supervisor: WSS connection epoch fencing, lock-free emergency stop
//! handle, policy-to-driver synchronization (RSK-03), and account/origin scope binding.

use crate::dto::{ScopeBindingKey, ServiceError};
use crate::store::{validate_ca_pin_sha256, validate_wss_endpoint, PersistedEnrollment};
use aiagent_device_core::protocol::Epoch;
use aiagent_device_core::LocalPolicy;
use aiagent_device_drivers::authority_gate::DriverScopeBinding;
use aiagent_device_drivers::chrome_driver::ChromeNativePolicy;
use aiagent_device_drivers::gateway_dispatch::GatewayControlHandle;
use aiagent_device_drivers::runtime::RealDriverContext;
use aiagent_device_drivers::win32_driver::Win32PermittedTargets;
use aiagent_device_drivers::wss_runtime::{
    next_connection_epoch, WssConnectionHandle, WssEndpointConfig,
};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

/// Validated WSS endpoint configuration bundled with its persisted `ca_pin_sha256` (RSK-03).
#[derive(Clone, Debug)]
pub struct BoundWssEndpoint {
    pub wss: WssEndpointConfig,
    pub ca_pin_sha256: Option<String>,
}

impl BoundWssEndpoint {
    pub fn build(
        connect_url: &str,
        pair_url: Option<&str>,
        ca_pin_sha256: Option<&str>,
    ) -> Result<Self, ServiceError> {
        let ep = validate_wss_endpoint(connect_url)?;
        let pin = match ca_pin_sha256 {
            Some(raw) => validate_ca_pin_sha256(raw)?,
            None => None,
        };
        let mut wss = WssEndpointConfig::production(ep)
            .map_err(|code| ServiceError::recoverable(code, "invalid WSS connect URL"))?;
        if let Some(p_url) = pair_url {
            wss = wss
                .with_pair_url(p_url.to_owned())
                .map_err(|code| ServiceError::recoverable(code, "invalid WSS pair URL"))?;
        }
        wss = wss
            .with_ca_pin_sha256(pin.clone())
            .map_err(|code| ServiceError::recoverable(code, "invalid CA pin SHA-256"))?;
        Ok(Self {
            wss,
            ca_pin_sha256: pin,
        })
    }

    pub fn with_auto_reconnect(mut self, auto_reconnect: bool) -> Self {
        self.wss = self.wss.with_auto_reconnect(auto_reconnect);
        self
    }
}

/// Lock-free emergency stop handle backed by an `AtomicBool`.
///
/// Calling `trigger()` NEVER blocks on `DeviceService` state mutexes, dispatch mutexes,
/// or server connectivity. It immediately latches the atomic emergency-stop flag, fences
/// the active WSS epoch, attempts non-blocking cancellation/teardown of `live_control`
/// and `wss_runtime`, and schedules background teardown on `tokio_rt` if any lock is
/// currently contended so live WSS cancellation is NEVER silently skipped.
#[derive(Clone)]
pub struct EmergencyStopHandle {
    emergency_stopped: Arc<AtomicBool>,
    live_control: Arc<RwLock<Option<GatewayControlHandle>>>,
    wss_runtime: Arc<Mutex<Option<WssConnectionHandle>>>,
    active_wss_epoch: Arc<AtomicU64>,
    tokio_rt: Arc<tokio::runtime::Runtime>,
}

impl EmergencyStopHandle {
    /// Immediately latches emergency stop without blocking on any mutex or network I/O.
    pub fn trigger(&self) {
        self.emergency_stopped.store(true, Ordering::SeqCst);
        self.active_wss_epoch.fetch_add(1, Ordering::SeqCst);

        let mut control_signaled = false;
        if let Ok(guard) = self.live_control.try_read() {
            if let Some(ctrl) = guard.as_ref() {
                ctrl.trigger_local_stop();
            }
            control_signaled = true;
        }

        let mut wss_torn_down = false;
        if let Ok(mut slot) = self.wss_runtime.try_lock() {
            if let Some(mut handle) = slot.take() {
                handle.shutdown_now();
            }
            wss_torn_down = true;
        }

        // If either lock was contended, guarantee cancellation & WSS teardown on a background task
        // without blocking the emergency-stop fast path.
        if !control_signaled || !wss_torn_down {
            let live_control = Arc::clone(&self.live_control);
            let wss_runtime = Arc::clone(&self.wss_runtime);
            self.tokio_rt.spawn_blocking(move || {
                if !control_signaled {
                    if let Ok(guard) = live_control.read() {
                        if let Some(ctrl) = guard.as_ref() {
                            ctrl.trigger_local_stop();
                        }
                    }
                }
                if !wss_torn_down {
                    if let Ok(mut slot) = wss_runtime.lock() {
                        if let Some(mut handle) = slot.take() {
                            handle.shutdown_now();
                        }
                    }
                }
            });
        }
    }

    pub fn is_triggered(&self) -> bool {
        self.emergency_stopped.load(Ordering::SeqCst)
    }
}

/// Synchronizes `LocalPolicy` (`desktop_apps` and `browser_origins`) into `RealDriverContext`
/// so Win32 and Chrome Native Messaging drivers enforce the exact persisted allowlists (RSK-03).
pub fn sync_policy_to_driver_context(
    policy: &LocalPolicy,
    driver_ctx: &mut RealDriverContext,
) -> Result<(), ServiceError> {
    let mut next_win32 = Win32PermittedTargets {
        allowed_process_names: Default::default(),
        allowed_window_generations: driver_ctx.win32_targets.allowed_window_generations.clone(),
    };
    for app in &policy.desktop_apps {
        next_win32
            .allow_process(app)
            .map_err(|e| ServiceError::recoverable("INVALID_DESKTOP_APP_POLICY", e.to_string()))?;
    }

    let mut next_chrome = ChromeNativePolicy {
        allowed_extension_ids: driver_ctx.chrome_policy.allowed_extension_ids.clone(),
        allowed_origins: Default::default(),
        allowed_tabs: Default::default(),
        user_cancelled: driver_ctx.chrome_policy.user_cancelled,
    };
    for origin in &policy.browser_origins {
        next_chrome.allow_origin(origin).map_err(|e| {
            ServiceError::recoverable("INVALID_BROWSER_ORIGIN_POLICY", e.to_string())
        })?;
    }
    for tab in &driver_ctx.chrome_policy.allowed_tabs {
        if next_chrome.allowed_origins.contains(&tab.origin) {
            next_chrome.allowed_tabs.insert(tab.clone());
        }
    }

    driver_ctx.win32_targets = next_win32;
    driver_ctx.chrome_policy = next_chrome;
    Ok(())
}

/// Builds a `DriverScopeBinding` from a persisted enrollment record and OS user identifier.
pub fn build_scope_from_enrollment(
    enr: &PersistedEnrollment,
    os_user: String,
) -> DriverScopeBinding {
    DriverScopeBinding {
        device_id: enr.device_id.clone(),
        user_id: enr.owner_user_id.clone(),
        tenant_id: enr.tenant_id.clone(),
        workspace_id: enr.workspace_id.clone(),
        device_identity_id: enr.device_identity_id.clone(),
        os_user,
        run_id: "pending".into(),
        task_id: enr.task_id.clone(),
        attempt_id: "pending".into(),
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
        revocation_generation: Epoch(enr.revocation_generation),
    }
}

/// Builds a canonical `ScopeBindingKey` from an enrollment record and OS user.
pub fn scope_binding_key_from_enrollment(
    enr: &PersistedEnrollment,
    os_user: &str,
) -> Result<ScopeBindingKey, ServiceError> {
    ScopeBindingKey::new(
        &enr.server_origin,
        os_user,
        &enr.tenant_id,
        &enr.owner_user_id,
        &enr.device_id,
    )
}

/// Owns the resident async runtime, WSS connection handle, epoch fence, live gateway
/// control handle, and lock-free emergency stop atomic flag.
pub struct RuntimeSupervisor {
    emergency_stopped: Arc<AtomicBool>,
    live_control: Arc<RwLock<Option<GatewayControlHandle>>>,
    wss_runtime: Arc<Mutex<Option<WssConnectionHandle>>>,
    active_wss_epoch: Arc<AtomicU64>,
    tokio_rt: Arc<tokio::runtime::Runtime>,
}

impl RuntimeSupervisor {
    pub fn new(initial_stopped: bool) -> Result<Self, ServiceError> {
        let tokio_rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .map_err(|e| {
                ServiceError::fatal(
                    "ASYNC_RUNTIME_INIT_FAILED",
                    format!("failed to initialize device service async runtime: {e}"),
                )
            })?;
        Ok(Self {
            emergency_stopped: Arc::new(AtomicBool::new(initial_stopped)),
            live_control: Arc::new(RwLock::new(None)),
            wss_runtime: Arc::new(Mutex::new(None)),
            active_wss_epoch: Arc::new(AtomicU64::new(0)),
            tokio_rt: Arc::new(tokio_rt),
        })
    }

    pub fn emergency_stop_handle(&self) -> EmergencyStopHandle {
        EmergencyStopHandle {
            emergency_stopped: Arc::clone(&self.emergency_stopped),
            live_control: Arc::clone(&self.live_control),
            wss_runtime: Arc::clone(&self.wss_runtime),
            active_wss_epoch: Arc::clone(&self.active_wss_epoch),
            tokio_rt: Arc::clone(&self.tokio_rt),
        }
    }

    pub fn emergency_stopped_arc(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.emergency_stopped)
    }

    pub fn is_emergency_stopped(&self) -> bool {
        self.emergency_stopped.load(Ordering::SeqCst)
    }

    pub fn trigger_emergency_stop(&self) {
        self.emergency_stop_handle().trigger();
    }

    pub fn set_emergency_stopped_flag(&self, val: bool) {
        self.emergency_stopped.store(val, Ordering::SeqCst);
    }

    pub fn live_control_handle(&self) -> Option<GatewayControlHandle> {
        self.live_control.read().ok().and_then(|g| g.clone())
    }

    pub fn live_control_arc(&self) -> Arc<RwLock<Option<GatewayControlHandle>>> {
        Arc::clone(&self.live_control)
    }

    pub fn active_wss_epoch_arc(&self) -> Arc<AtomicU64> {
        Arc::clone(&self.active_wss_epoch)
    }

    pub fn active_wss_epoch(&self) -> u64 {
        self.active_wss_epoch.load(Ordering::SeqCst)
    }

    pub fn set_live_control(&self, ctrl: GatewayControlHandle) {
        if self.emergency_stopped.load(Ordering::SeqCst) {
            ctrl.trigger_local_stop();
            return;
        }
        if let Ok(mut slot) = self.live_control.write() {
            if self.emergency_stopped.load(Ordering::SeqCst) {
                ctrl.trigger_local_stop();
                *slot = None;
            } else {
                *slot = Some(ctrl);
            }
        }
    }

    pub fn clear_live_control(&self) {
        if let Ok(mut slot) = self.live_control.write() {
            *slot = None;
        }
    }

    pub fn tokio_handle(&self) -> &tokio::runtime::Handle {
        self.tokio_rt.handle()
    }

    /// Advances the connection epoch and shuts down any prior WSS handle.
    pub fn advance_epoch_and_shutdown_prior(&self) -> u64 {
        let epoch = next_connection_epoch();
        self.active_wss_epoch.store(epoch, Ordering::SeqCst);
        if let Ok(mut slot) = self.wss_runtime.lock() {
            if let Some(mut old) = slot.take() {
                old.shutdown_now();
            }
        }
        epoch
    }

    /// Installs a newly spawned WSS handle if its epoch has not been superseded.
    pub fn install_wss_handle(
        &self,
        epoch: u64,
        mut handle: WssConnectionHandle,
    ) -> Result<(), ServiceError> {
        if let Ok(mut slot) = self.wss_runtime.lock() {
            if self.active_wss_epoch.load(Ordering::SeqCst) != epoch {
                handle.shutdown_now();
                return Err(ServiceError::recoverable(
                    "WSS_CONNECTION_SUPERSEDED",
                    "a newer WSS connection superseded this attempt",
                ));
            }
            *slot = Some(handle);
        }
        Ok(())
    }

    pub fn push_capabilities(&self, revision: u64, caps: Vec<&'static str>) {
        if let Ok(slot) = self.wss_runtime.lock() {
            if let Some(handle) = slot.as_ref() {
                handle.push_capabilities(revision, caps);
            }
        }
    }

    pub fn signal_control_and_shutdown(&self, action: &'static str) {
        self.active_wss_epoch.fetch_add(1, Ordering::SeqCst);
        let maybe_handle = self
            .wss_runtime
            .lock()
            .ok()
            .and_then(|mut slot| slot.take());
        if let Some(handle) = maybe_handle {
            self.tokio_rt.spawn(async move {
                handle
                    .shutdown_after_control(action, Duration::from_millis(300))
                    .await;
            });
        }
    }

    /// Cleanly shuts down all active WSS sessions and revokes the live control handle.
    pub fn shutdown_all(&self) {
        self.active_wss_epoch.fetch_add(1, Ordering::SeqCst);
        if let Some(ctrl) = self.live_control_handle() {
            ctrl.trigger_disconnect();
        }
        self.clear_live_control();
        if let Ok(mut slot) = self.wss_runtime.lock() {
            if let Some(mut handle) = slot.take() {
                handle.shutdown_now();
            }
        }
    }
}
