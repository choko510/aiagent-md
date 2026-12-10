//! Tauri desktop UI backed by `aiagent-device-core`'s persisted `LocalJournal`
//! and `aiagent-device-drivers` metadata projections.
//! Enforces single-claim per-window UI IPC authentication, immediate local Pause/Stop/Revoke
//! (working even while disconnected), fail-closed persistence checks, and explicit user
//! confirmation for UNKNOWN operations (never auto-retried).

use aiagent_device_core::journal::EffectState;
use aiagent_device_core::pairing_session::{PairingBootstrap, PairingSession};
use aiagent_device_core::protocol::{hex_digest, Epoch};
use aiagent_device_core::security::random_bytes;
use aiagent_device_core::{
    ActionRequest, Agent, CloudGrant, CloudPairingConfig, ConnectionPhase, ControlRecord, Decision,
    Fence, LocalAdapters, LocalJournal, LocalPolicy, Scope, StartPermit, TlsAuthenticatedChannel,
};
use aiagent_device_drivers::authority_gate::{
    DriverRuntimeStatus, DriverScopeBinding, LocalJournalFence,
};
use aiagent_device_drivers::gateway_dispatch::{
    DispatchIdentity, GatewayControlHandle, GatewayDispatchHandler,
};
use aiagent_device_drivers::project_adb::TrustedProjectRoot;
use aiagent_device_drivers::runtime::RealDriverContext;
use aiagent_device_drivers::wss_runtime::{
    next_connection_epoch, DpapiIdentityProvider, GatewayWssRuntime, IdentityProvider,
    WssConnectionHandle, WssEndpointConfig, WssPairingClient, WssRuntimeEvent,
};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock, TryLockError};
use tauri::Manager;

#[derive(Serialize, Clone, Default)]
#[serde(rename_all = "camelCase")]
struct UiPermissions {
    desktop_enumerate: bool,
    desktop_capture_roi: bool,
    desktop_ocr: bool,
    desktop_save: bool,
    desktop_cloud_send: bool,
    cua_action: bool,
    chrome_action: bool,
    build_recipe: bool,
    android_adb: bool,
    workspace_read_native: bool,
    native_workspace_id: Option<String>,
    native_cache_enabled: bool,
    native_cache_max_bytes: usize,
    allowed_desktop_apps: Vec<String>,
    allowed_browser_origins: Vec<String>,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
struct UiTargetWindow {
    window_identity: String,
    window_generation: String,
    process_name: String,
    title: String,
    expires_at_ms: String,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
struct UiJournalEntry {
    intent_id: String,
    state: &'static str,
    requires_reconfirmation: bool,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
struct UiSnapshot {
    mode: &'static str,
    build_channel: &'static str,
    connection: &'static str,
    phase: &'static str,
    server_endpoint: String,
    device_id: String,
    device_identity_id: String,
    tenant_id: String,
    owner_user_id: String,
    capabilities: Vec<&'static str>,
    capability_revision: u64,
    active_permissions: UiPermissions,
    target_windows: Vec<UiTargetWindow>,
    grant_expires_at_ms: Option<String>,
    journal_history: Vec<UiJournalEntry>,
    unknown_count: usize,
    pending_action: &'static str,
    paused: bool,
    revoked: bool,
    stopped: bool,
    persisted: bool,
    audit: Vec<String>,
    cloud_authorized: bool,
    real_device_io_enabled: bool,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
struct UiSessionBootstrap {
    ipc_token: String,
    snapshot: UiSnapshot,
}

/// Live authenticated Gateway Dispatch runtime binding connecting `UiState` to
/// `GatewayDispatchHandler<LocalJournalFence>` + `RealDriverContext` + `aiagent-device-exec`.
///
/// The `control` handle is lock-free so `Local Stop`, `Revoke`, `Disconnect`, and `Pause`
/// cancel in-flight native executions immediately without waiting on `handler`.
pub type SharedGatewayHandler = Arc<Mutex<GatewayDispatchHandler<LocalJournalFence>>>;

struct GatewayRuntimeBinding {
    handler: SharedGatewayHandler,
    control: GatewayControlHandle,
    real_drivers_enabled: bool,
}

impl GatewayRuntimeBinding {
    fn is_online_and_active(&self) -> bool {
        self.real_drivers_enabled && self.control.is_online_and_active()
    }
}

struct UiState {
    scope: Scope,
    server_endpoint: String,
    ca_pin_sha256: Option<String>,
    journal_path: PathBuf,
    phase: ConnectionPhase,
    policy: LocalPolicy,
    driver_ctx: RealDriverContext,
    gateway_runtime: Option<GatewayRuntimeBinding>,
    capability_revision: u64,
    last_advertised_capabilities: Vec<&'static str>,
    target_windows: Vec<UiTargetWindow>,
    grant_expires_at_ms: Option<String>,
    journal_history: Vec<UiJournalEntry>,
    journal: Option<LocalJournal>,
    agent: Option<Agent<TlsAuthenticatedChannel, LocalAdapters>>,
    pending_admitted: Option<(ActionRequest, CloudGrant, StartPermit, u64)>,
    paused: bool,
    stopped: bool,
    revoked: bool,
    audit: Vec<String>,
    init_error: Option<String>,
    control_persisted: bool,
    ipc_token: String,
    ipc_session_claimed: bool,
}

fn default_audit() -> Vec<String> {
    vec!["SIMULATOR: 実デバイス未登録 / 外部操作は無効".into()]
}

fn generate_ipc_token() -> String {
    match random_bytes::<32>() {
        Ok(bytes) => hex_digest(&bytes),
        Err(_) => format!("fallback-locked-{:016x}", std::process::id()),
    }
}

fn constant_time_eq(a: &str, b: &str) -> bool {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    if ab.len() != bb.len() || ab.is_empty() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in ab.iter().zip(bb.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn effect_label(state: EffectState) -> &'static str {
    match state {
        EffectState::Started => "STARTED",
        EffectState::CompletedLocal => "COMPLETED_LOCAL",
        EffectState::Failed => "FAILED",
        EffectState::Unknown => "UNKNOWN",
    }
}

fn simulator_scope() -> Scope {
    let os_user = std::env::var("USERNAME")
        .or_else(|_| std::env::var("USER"))
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "local-user".into());
    Scope {
        os_user,
        tenant_id: "local-mock-tenant".into(),
        owner_user_id: "local-mock-owner".into(),
        device_identity_id: "unpaired-device-identity".into(),
        device_id: "unpaired-device".into(),
    }
}

fn default_journal_path() -> Result<PathBuf, &'static str> {
    if let Some(explicit) = std::env::var_os("AIAGENT_DEVICE_JOURNAL_PATH") {
        if !explicit.is_empty() {
            return Ok(PathBuf::from(explicit));
        }
    }
    let base = std::env::var_os("LOCALAPPDATA")
        .or_else(|| std::env::var_os("XDG_DATA_HOME"))
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".local/share")))
        .ok_or("JOURNAL_DIR_UNAVAILABLE")?;
    Ok(base.join("aiagent-device-mock").join("journal.db"))
}

fn phase_label(phase: ConnectionPhase) -> &'static str {
    match phase {
        ConnectionPhase::Unpaired => "UNPAIRED",
        ConnectionPhase::PairedOffline => "PAIRED_OFFLINE",
        ConnectionPhase::OnlineMock => "ONLINE_MOCK",
        ConnectionPhase::Stale => "STALE",
        ConnectionPhase::Revoked => "REVOKED",
    }
}

impl UiState {
    fn open_default() -> Self {
        match default_journal_path() {
            Ok(path) => Self::open_in(&path),
            Err(err) => Self {
                scope: simulator_scope(),
                server_endpoint: "未接続".into(),
                ca_pin_sha256: None,
                journal_path: PathBuf::new(),
                phase: ConnectionPhase::Unpaired,
                policy: LocalPolicy::default(),
                driver_ctx: RealDriverContext::default(),
                gateway_runtime: None,
                capability_revision: 0,
                last_advertised_capabilities: Vec::new(),
                target_windows: Vec::new(),
                grant_expires_at_ms: None,
                journal_history: Vec::new(),
                journal: None,
                agent: None,
                pending_admitted: None,
                paused: true,
                stopped: true,
                revoked: false,
                audit: vec![format!("JOURNAL_UNAVAILABLE: fail-closed ({err})")],
                init_error: Some(err.into()),
                control_persisted: false,
                ipc_token: generate_ipc_token(),
                ipc_session_claimed: false,
            }
            .with_synced_initial_capabilities(),
        }
    }

    fn with_synced_initial_capabilities(mut self) -> Self {
        self.last_advertised_capabilities = self.capabilities();
        self
    }

    fn open_in(path: &Path) -> Self {
        let scope = simulator_scope();
        let policy = LocalPolicy::default();
        let ipc_token = generate_ipc_token();
        match LocalJournal::open(path, &scope).and_then(|j| {
            let rec = j.load_control(default_audit())?;
            let effects = j.list_effects()?;
            Ok((j, rec, effects))
        }) {
            Ok((journal, rec, effects)) => {
                let journal_history: Vec<UiJournalEntry> = effects
                    .into_iter()
                    .map(|(intent_id, state)| UiJournalEntry {
                        intent_id,
                        state: effect_label(state),
                        requires_reconfirmation: matches!(
                            state,
                            EffectState::Unknown | EffectState::Started
                        ),
                    })
                    .collect();
                let has_unknown = journal_history.iter().any(|e| e.requires_reconfirmation);
                Self {
                    scope,
                    server_endpoint: "未接続".into(),
                    ca_pin_sha256: None,
                    journal_path: path.to_path_buf(),
                    phase: if rec.revoked {
                        ConnectionPhase::Revoked
                    } else {
                        ConnectionPhase::Unpaired
                    },
                    policy,
                    driver_ctx: RealDriverContext::default(),
                    gateway_runtime: None,
                    capability_revision: 0,
                    last_advertised_capabilities: Vec::new(),
                    target_windows: Vec::new(),
                    grant_expires_at_ms: None,
                    journal_history,
                    journal: Some(journal),
                    agent: None,
                    pending_admitted: None,
                    paused: rec.stopped || rec.revoked || has_unknown,
                    stopped: rec.stopped || rec.revoked,
                    revoked: rec.revoked,
                    audit: rec.audit,
                    init_error: None,
                    control_persisted: false,
                    ipc_token,
                    ipc_session_claimed: false,
                }
                .with_synced_initial_capabilities()
            }
            Err(err) => {
                // Fail closed if persisted journal cannot be opened: lock down local UI controls.
                Self {
                    scope,
                    server_endpoint: "未接続".into(),
                    ca_pin_sha256: None,
                    journal_path: path.to_path_buf(),
                    phase: ConnectionPhase::Unpaired,
                    policy,
                    driver_ctx: RealDriverContext::default(),
                    gateway_runtime: None,
                    capability_revision: 0,
                    last_advertised_capabilities: Vec::new(),
                    target_windows: Vec::new(),
                    grant_expires_at_ms: None,
                    journal_history: Vec::new(),
                    journal: None,
                    agent: None,
                    pending_admitted: None,
                    paused: true,
                    stopped: true,
                    revoked: false,
                    audit: vec![format!("JOURNAL_UNAVAILABLE: fail-closed ({err})")],
                    init_error: Some(err),
                    control_persisted: false,
                    ipc_token,
                    ipc_session_claimed: false,
                }
                .with_synced_initial_capabilities()
            }
        }
    }

    fn claim_ipc_session(&mut self, window_label: &str) -> Result<UiSessionBootstrap, String> {
        if window_label != "main" {
            return Err("IPC_INVALID_WINDOW".into());
        }
        if self.ipc_session_claimed {
            return Err("IPC_SESSION_ALREADY_CLAIMED".into());
        }
        self.ipc_session_claimed = true;
        Ok(UiSessionBootstrap {
            ipc_token: self.ipc_token.clone(),
            snapshot: self.snapshot(),
        })
    }

    fn authorize_ipc(&self, window_label: &str, token: &str) -> Result<(), String> {
        if window_label != "main" {
            return Err("IPC_INVALID_WINDOW".into());
        }
        if !self.ipc_session_claimed || !constant_time_eq(&self.ipc_token, token) {
            return Err("IPC_UNAUTHORIZED".into());
        }
        Ok(())
    }

    fn refresh_journal_history(&mut self) {
        if let Some(journal) = self.journal.as_ref() {
            if let Ok(effects) = journal.list_effects() {
                self.journal_history = effects
                    .into_iter()
                    .map(|(intent_id, state)| UiJournalEntry {
                        intent_id,
                        state: effect_label(state),
                        requires_reconfirmation: matches!(
                            state,
                            EffectState::Unknown | EffectState::Started
                        ),
                    })
                    .collect();
            }
        }
    }

    fn has_unresolved_unknown(&self) -> bool {
        self.journal_history
            .iter()
            .any(|entry| entry.requires_reconfirmation)
    }

    fn pause_local(&mut self) -> Result<(), String> {
        self.paused = true;
        self.driver_ctx.trigger_local_stop();
        if let Some(rt) = self.gateway_runtime.as_ref() {
            rt.control.set_paused(true);
            if let Ok(mut h) = rt.handler.try_lock() {
                h.set_paused(true);
            }
        }
        self.sync_capabilities();
        self.audit
            .push("LOCAL_PAUSE: 新規ローカル操作を一時停止".into());
        if let Err(err) = self.persist_control() {
            self.stopped = true;
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
            if let Some(rt) = self.gateway_runtime.as_ref() {
                rt.control.trigger_revoke();
            }
            self.sync_capabilities();
            return Err(err);
        }
        Ok(())
    }

    fn resume_local(&mut self) -> Result<(), String> {
        if self.stopped || self.revoked || self.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        if !self.control_persisted {
            return Err("CONTROL_NOT_PERSISTED".into());
        }
        self.refresh_journal_history();
        if self.has_unresolved_unknown() {
            return Err("UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION".into());
        }
        if let Some(rt) = self.gateway_runtime.as_ref() {
            match rt.handler.try_lock() {
                Ok(mut h) => {
                    h.set_paused(false);
                    if h.status.paused || h.status.stopped || h.status.revoked || !h.status.online {
                        return Err("GATEWAY_RUNTIME_NOT_RESUMABLE".into());
                    }
                    self.driver_ctx.cancel_token = h.context.cancel_token.clone();
                }
                Err(TryLockError::WouldBlock) => {
                    return Err("DISPATCH_IN_FLIGHT_RETRY".into());
                }
                Err(TryLockError::Poisoned(_)) => {
                    return Err("DISPATCH_HANDLER_POISONED".into());
                }
            }
        } else {
            self.driver_ctx.reset_cancel_token();
        }
        self.paused = false;
        self.sync_capabilities();
        self.audit.push("LOCAL_RESUME: 一時停止を解除".into());
        self.persist_control()
    }

    fn stop_local_emergency(&mut self) -> Result<(), String> {
        // Signal live cancellation immediately without blocking on any in-flight dispatch.
        self.driver_ctx.trigger_local_stop();
        if let Some(rt) = self.gateway_runtime.as_ref() {
            rt.control.trigger_local_stop();
            if let Ok(mut h) = rt.handler.try_lock() {
                h.trigger_local_stop();
            }
        }
        if !self.stopped {
            self.control_persisted = false;
            self.paused = true;
            self.stopped = true;
            if let Some(agent) = self.agent.as_mut() {
                if let Err(err) = agent.stop() {
                    self.revoked = true;
                    self.phase = ConnectionPhase::Revoked;
                    if let Some(rt) = self.gateway_runtime.as_ref() {
                        rt.control.trigger_revoke();
                    }
                    self.sync_capabilities();
                    return Err(err);
                }
            }
            self.sync_capabilities();
            self.audit
                .push("LOCAL_STOP: 緊急停止により新規操作を遮断".into());
        }
        if let Err(err) = self.persist_control() {
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
            if let Some(rt) = self.gateway_runtime.as_ref() {
                rt.control.trigger_revoke();
            }
            self.sync_capabilities();
            return Err(err);
        }
        Ok(())
    }

    fn revoke_local_device(&mut self) -> Result<(), String> {
        // Signal permanent revocation and abort in-flight work immediately without blocking.
        self.driver_ctx.trigger_local_stop();
        if let Some(rt) = self.gateway_runtime.as_ref() {
            rt.control.trigger_revoke();
            if let Ok(mut h) = rt.handler.try_lock() {
                h.trigger_revoke();
            }
        }
        if !self.revoked {
            self.control_persisted = false;
            self.paused = true;
            self.stopped = true;
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
            self.sync_capabilities();
            if let Some(agent) = self.agent.as_mut() {
                agent.revoke()?;
            }
            self.audit
                .push("LOCAL_REVOKE: 端末ペアリング・ローカル操作を恒久無効化".into());
        }
        self.persist_control()
    }

    fn confirm_unknown_intent(
        &mut self,
        intent_id: &str,
        confirmed_applied: bool,
    ) -> Result<(), String> {
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
        let target_state = if confirmed_applied {
            EffectState::CompletedLocal
        } else {
            EffectState::Failed
        };
        let Some(journal) = self.journal.as_mut() else {
            return Err("JOURNAL_UNAVAILABLE".into());
        };
        journal.confirm_unknown_effect(intent_id, target_state)?;
        self.refresh_journal_history();
        self.sync_capabilities();
        self.audit.push(format!(
            "UNKNOWN_CONFIRMED: intent={} resolution={}",
            intent_id,
            if confirmed_applied {
                "APPLIED"
            } else {
                "NOT_APPLIED"
            }
        ));
        self.persist_control()
    }

    fn configure_connection(
        &mut self,
        endpoint: String,
        ca_pin_sha256: String,
    ) -> Result<(), String> {
        if self.revoked || self.init_error.is_some() {
            return Err("DEVICE_REVOKED_OR_UNAVAILABLE".into());
        }
        let ep = endpoint.trim().to_string();
        if !ep.starts_with("wss://")
            || ep.len() <= "wss://".len()
            || ep.chars().any(char::is_whitespace)
        {
            return Err("INVALID_WSS_ENDPOINT".into());
        }
        let pin = ca_pin_sha256.trim().to_ascii_lowercase();
        let parsed_pin = if pin.is_empty() {
            None
        } else if pin.len() == 64 && pin.bytes().all(|b| b.is_ascii_hexdigit()) {
            Some(pin)
        } else {
            return Err("INVALID_CA_PIN_SHA256".into());
        };
        self.server_endpoint = ep.clone();
        self.ca_pin_sha256 = parsed_pin;
        self.audit
            .push(format!("DEV_CONNECTION_CONFIGURED: endpoint={ep}"));
        self.persist_control()
    }

    fn configure_local_policy(
        &mut self,
        allowed_desktop_apps: Vec<String>,
        allowed_browser_origins: Vec<String>,
        allow_mock_build: bool,
        allow_mock_android: bool,
    ) -> Result<(), String> {
        if self.stopped || self.revoked || self.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        let mut next_policy = LocalPolicy::default();
        for app in allowed_desktop_apps {
            let trimmed = app.trim();
            if !trimmed.is_empty() {
                next_policy.allow_desktop(trimmed).map_err(str::to_string)?;
            }
        }
        for origin in allowed_browser_origins {
            let trimmed = origin.trim();
            if !trimmed.is_empty() {
                next_policy
                    .allow_browser_origin(trimmed)
                    .map_err(str::to_string)?;
            }
        }
        next_policy.allow_mock_build = allow_mock_build;
        next_policy.allow_mock_android = allow_mock_android;
        self.policy = next_policy;
        self.sync_capabilities();
        self.audit.push(format!(
            "LOCAL_POLICY_UPDATED: apps={} origins={} build={} android={}",
            self.policy.desktop_apps.len(),
            self.policy.browser_origins.len(),
            self.policy.allow_mock_build,
            self.policy.allow_mock_android
        ));
        self.persist_control()
    }

    /// Configures typed read-only native workspace execution, permitted workspace root, and
    /// in-memory cache settings. Defaults remain fail-closed (`enabled: false`).
    fn configure_native_exec(
        &mut self,
        enabled: bool,
        workspace_id: Option<String>,
        workspace_root: Option<String>,
        cache_enabled: bool,
        max_cache_bytes: Option<usize>,
    ) -> Result<(), String> {
        if self.stopped || self.revoked || self.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        let next_workspace = match (workspace_id, workspace_root) {
            (Some(ws_id), Some(root_str))
                if !ws_id.trim().is_empty() && !root_str.trim().is_empty() =>
            {
                let trusted = TrustedProjectRoot::open_permitted(
                    ws_id.trim().to_owned(),
                    Path::new(root_str.trim()),
                    false,
                )
                .map_err(|e| e.to_string())?;
                Some(trusted)
            }
            (None, None) => None,
            _ => return Err("NATIVE_WORKSPACE_ID_AND_ROOT_REQUIRED".into()),
        };
        if enabled && next_workspace.is_none() {
            return Err("NATIVE_WORKSPACE_REQUIRED_WHEN_ENABLED".into());
        }
        let rt_workspace = next_workspace
            .as_ref()
            .map(|ws| {
                TrustedProjectRoot::open_permitted(ws.workspace_id.clone(), &ws.root_path, false)
            })
            .transpose()
            .map_err(|e| e.to_string())?;
        if let Some(rt) = self.gateway_runtime.as_ref() {
            match rt.handler.try_lock() {
                Ok(mut h) => {
                    h.update_native_exec_config(
                        enabled,
                        rt_workspace,
                        cache_enabled,
                        max_cache_bytes,
                    );
                }
                Err(TryLockError::WouldBlock) => {
                    return Err("DISPATCH_IN_FLIGHT_RETRY".into());
                }
                Err(TryLockError::Poisoned(_)) => {
                    return Err("DISPATCH_HANDLER_POISONED".into());
                }
            }
        }
        self.driver_ctx.build_workspace = next_workspace;
        self.driver_ctx.config.native_exec.enabled = enabled;
        self.driver_ctx.config.native_exec.cache_enabled = cache_enabled;
        if let Some(cap) = max_cache_bytes {
            self.driver_ctx.config.native_exec.max_cache_bytes = cap;
        }
        self.driver_ctx.rebuild_workspace_cache();
        self.sync_capabilities();
        self.audit.push(format!(
            "NATIVE_EXEC_CONFIGURED: enabled={} cache={} max_bytes={} workspace={}",
            self.driver_ctx.config.native_exec.enabled,
            self.driver_ctx.config.native_exec.cache_enabled,
            self.driver_ctx
                .config
                .native_exec
                .effective_max_cache_bytes(),
            self.driver_ctx
                .build_workspace
                .as_ref()
                .map_or("none", |w| w.workspace_id.as_str())
        ));
        self.persist_control()
    }

    fn disconnect_local(&mut self) -> Result<(), String> {
        self.driver_ctx.trigger_disconnect();
        if let Some(rt) = self.gateway_runtime.as_ref() {
            rt.control.trigger_disconnect();
            if let Ok(mut h) = rt.handler.try_lock() {
                h.trigger_disconnect();
            }
        }
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
        self.gateway_runtime = None;
        self.agent = None;
        self.pending_admitted = None;
        self.paused = true;
        if !self.revoked {
            self.phase = if self.server_endpoint == "未接続" {
                ConnectionPhase::Unpaired
            } else {
                ConnectionPhase::PairedOffline
            };
        }
        self.sync_capabilities();
        self.audit
            .push("LOCAL_DISCONNECT: ゲートウェイセッション切断".into());
        self.persist_control()
    }

    fn unpair_local(&mut self) -> Result<(), String> {
        self.driver_ctx.trigger_disconnect();
        if let Some(rt) = self.gateway_runtime.as_ref() {
            rt.control.trigger_disconnect();
            if let Ok(mut h) = rt.handler.try_lock() {
                h.trigger_disconnect();
            }
        }
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
        self.gateway_runtime = None;
        self.agent = None;
        self.pending_admitted = None;
        self.target_windows.clear();
        self.grant_expires_at_ms = None;
        self.server_endpoint = "未接続".into();
        self.ca_pin_sha256 = None;
        self.paused = true;
        if !self.revoked {
            self.phase = ConnectionPhase::Unpaired;
        }
        self.sync_capabilities();
        self.audit
            .push("LOCAL_UNPAIR: デバイスペアリング解除".into());
        self.persist_control()
    }

    /// Attaches an authenticated product Gateway Dispatch runtime backed by `RealDriverContext`,
    /// SQLite `LocalJournalFence`, and `GatewayDispatchHandler` (replacing `OnlineMock`/`LocalAdapters`
    /// for real product execution).
    fn attach_gateway_runtime(
        &mut self,
        server_endpoint: String,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
    ) -> Result<(SharedGatewayHandler, GatewayControlHandle), String> {
        self.attach_gateway_runtime_with_online(
            server_endpoint,
            server_verifying_key,
            active_scope,
            real_drivers_enabled,
            true,
        )
    }

    fn attach_gateway_runtime_with_online(
        &mut self,
        server_endpoint: String,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
        initial_online: bool,
    ) -> Result<(SharedGatewayHandler, GatewayControlHandle), String> {
        if self.stopped || self.revoked || self.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        self.refresh_journal_history();
        if self.has_unresolved_unknown() {
            return Err("UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION".into());
        }
        let ep = server_endpoint.trim().to_string();
        if !ep.starts_with("wss://")
            || ep.len() <= "wss://".len()
            || ep.chars().any(char::is_whitespace)
        {
            return Err("INVALID_WSS_ENDPOINT".into());
        }
        // Share the single SQLite journal file (`self.journal_path`) under `core_scope`
        // so UNKNOWN effects, crash recovery, and durable stop/revoke state stay unified.
        let core_scope = active_scope.to_core_scope();
        let scoped_ui_journal = LocalJournal::open(&self.journal_path, &core_scope)?;
        let scoped_effects = scoped_ui_journal.list_effects()?;
        if scoped_effects
            .iter()
            .any(|(_, s)| matches!(s, EffectState::Unknown | EffectState::Started))
        {
            return Err("UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION".into());
        }
        let dispatch_journal = LocalJournal::open(&self.journal_path, &core_scope)?;

        let mut rt_config = self.driver_ctx.config.clone();
        rt_config.enabled = real_drivers_enabled;
        let mut rt_ctx = RealDriverContext {
            config: rt_config,
            build_workspace: self
                .driver_ctx
                .build_workspace
                .as_ref()
                .map(|ws| {
                    TrustedProjectRoot::open_permitted(
                        ws.workspace_id.clone(),
                        &ws.root_path,
                        false,
                    )
                })
                .transpose()
                .map_err(|e| e.to_string())?,
            ..Default::default()
        };
        rt_ctx.reset_cancel_token();
        let fresh_cancel = rt_ctx.cancel_token.clone();
        rt_ctx.rebuild_workspace_cache();

        let status = DriverRuntimeStatus {
            real_drivers_enabled,
            online: initial_online,
            paused: self.paused,
            stopped: self.stopped,
            emergency_stopped: false,
            revoked: self.revoked,
            server_verifying_key,
            active_scope,
        };
        let handler =
            GatewayDispatchHandler::new(status, rt_ctx, LocalJournalFence::new(dispatch_journal));
        let control = handler.control_handle();
        let shared = Arc::new(Mutex::new(handler));

        // Disconnect any previous attached runtime before replacing it.
        if let Some(old_rt) = self.gateway_runtime.take() {
            old_rt.control.trigger_disconnect();
        }

        let prev_scope = std::mem::replace(&mut self.scope, core_scope);
        let prev_journal = self.journal.replace(scoped_ui_journal);
        let prev_endpoint = std::mem::replace(&mut self.server_endpoint, ep);
        let prev_enabled = self.driver_ctx.config.enabled;
        let prev_cancel = std::mem::replace(&mut self.driver_ctx.cancel_token, fresh_cancel);
        let prev_audit_len = self.audit.len();

        self.driver_ctx.config.enabled = real_drivers_enabled;
        self.gateway_runtime = Some(GatewayRuntimeBinding {
            handler: Arc::clone(&shared),
            control: control.clone(),
            real_drivers_enabled,
        });
        self.refresh_journal_history();
        self.sync_capabilities();
        self.audit
            .push("GATEWAY_RUNTIME_ATTACHED: 実Gateway Dispatch経路を接続".into());
        if let Err(err) = self.persist_control() {
            // Roll back completely on persistence failure (fail closed).
            control.trigger_disconnect();
            self.gateway_runtime = None;
            self.scope = prev_scope;
            self.journal = prev_journal;
            self.server_endpoint = prev_endpoint;
            self.driver_ctx.config.enabled = prev_enabled;
            self.driver_ctx.cancel_token = prev_cancel;
            self.audit.truncate(prev_audit_len);
            self.refresh_journal_history();
            self.sync_capabilities();
            return Err(err);
        }
        Ok((shared, control))
    }

    fn gateway_dispatch_handle(&self) -> Option<SharedGatewayHandler> {
        self.gateway_runtime
            .as_ref()
            .map(|rt| Arc::clone(&rt.handler))
    }

    fn pair_cloud(
        &mut self,
        config: CloudPairingConfig,
        fence: Fence,
        adapters: LocalAdapters,
    ) -> Result<(), &'static str> {
        if self.stopped || self.revoked || self.paused || self.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED");
        }
        self.server_endpoint = config.endpoint.clone();
        let mut channel = TlsAuthenticatedChannel::unpaired();
        channel.pair(config)?;
        let journal = LocalJournal::open(&self.journal_path, &self.scope)
            .map_err(|_| "JOURNAL_UNAVAILABLE")?;
        let mut policy = LocalPolicy::default();
        for app in &self.policy.desktop_apps {
            let _ = policy.allow_desktop(app);
        }
        for origin in &self.policy.browser_origins {
            let _ = policy.allow_browser_origin(origin);
        }
        policy.allow_mock_build = self.policy.allow_mock_build;
        policy.allow_mock_android = self.policy.allow_mock_android;
        self.agent = Some(Agent::new(
            self.scope.clone(),
            fence,
            channel,
            adapters,
            policy,
            journal,
        ));
        self.phase = ConnectionPhase::OnlineMock;
        self.audit
            .push("CLOUD_PAIR: 開発用シミュレータ接続確立（実デバイス操作無効）".into());
        let _ = self.persist_control();
        Ok(())
    }

    fn execute_admitted_action(
        &mut self,
        request: &ActionRequest,
        grant: &CloudGrant,
        permit: Option<StartPermit>,
        now_ms: u64,
    ) -> Decision {
        if self.stopped || self.revoked || self.paused {
            return Decision::Denied("LOCAL_STOP_OR_REVOKED");
        }
        if self.has_unresolved_unknown() {
            return Decision::Denied("UNKNOWN_EFFECT_REQUIRES_CONFIRMATION");
        }
        let Some(agent) = self.agent.as_mut() else {
            return Decision::Denied("UNPAIRED");
        };
        if let Some(p) = permit {
            agent.channel.active_permit = Some(p);
        }
        let dec = agent.execute(request, grant, now_ms);
        self.audit
            .push(format!("AGENT_EXEC: {:?} ({:?})", request.operation, dec));
        let _ = self.persist_control();
        dec
    }

    fn persist_control(&mut self) -> Result<(), String> {
        self.control_persisted = false;
        let Some(journal) = self.journal.as_mut() else {
            return Err("JOURNAL_UNAVAILABLE".into());
        };
        journal.save_control(&ControlRecord {
            stopped: self.stopped,
            revoked: self.revoked,
            audit: self.audit.clone(),
        })?;
        self.control_persisted = true;
        Ok(())
    }

    fn is_gateway_online_and_authorized(&self) -> bool {
        self.gateway_runtime
            .as_ref()
            .is_some_and(GatewayRuntimeBinding::is_online_and_active)
    }

    /// True ONLY when connection, authorization, permitted workspace, and the native execution
    /// engine are ALL live and unblocked. Unavailable capabilities are never advertised.
    fn workspace_read_native_available(&self) -> bool {
        self.init_error.is_none()
            && !self.stopped
            && !self.revoked
            && !self.paused
            && !self.has_unresolved_unknown()
            && self.is_gateway_online_and_authorized()
            && self.driver_ctx.config.is_active()
            && self.driver_ctx.config.native_exec.enabled
            && self.driver_ctx.build_workspace.is_some()
            && !self.driver_ctx.cancel_token.is_cancelled()
    }

    fn sync_capabilities(&mut self) {
        let current = self.capabilities();
        if current != self.last_advertised_capabilities {
            self.capability_revision = self.capability_revision.saturating_add(1);
            self.last_advertised_capabilities = current.clone();
            self.audit.push(format!(
                "CAPABILITIES_UPDATED: rev={} caps={}",
                self.capability_revision,
                current.join(",")
            ));
        }
    }

    fn runtime_execution_ready(&self) -> bool {
        self.init_error.is_none()
            && !self.stopped
            && !self.revoked
            && !self.paused
            && !self.has_unresolved_unknown()
            && self.is_gateway_online_and_authorized()
            && self.driver_ctx.config.is_active()
            && !self.driver_ctx.cancel_token.is_cancelled()
    }

    fn build_recipe_available(&self) -> bool {
        self.policy.allow_mock_build
            && self.runtime_execution_ready()
            && self
                .driver_ctx
                .build_workspace
                .as_ref()
                .is_some_and(|w| w.trusted_for_build)
    }

    fn android_adb_available(&self) -> bool {
        self.policy.allow_mock_android
            && self.runtime_execution_ready()
            && self.driver_ctx.adb_adapter.is_some()
    }

    fn capabilities(&self) -> Vec<&'static str> {
        let mut caps = vec!["Local Journal", "Local Policy", "Local Stop", "Local Pause"];
        if self.build_recipe_available() {
            caps.push("Build Recipe");
        }
        if self.android_adb_available() {
            caps.push("Android ADB");
        }
        if self.workspace_read_native_available() {
            caps.push("workspace_read_native");
        }
        caps
    }

    fn active_permissions(&self) -> UiPermissions {
        let mut desktop_apps: Vec<String> = self.policy.desktop_apps.iter().cloned().collect();
        desktop_apps.sort();
        let mut origins: Vec<String> = self.policy.browser_origins.iter().cloned().collect();
        origins.sort();
        let native_ready = self.workspace_read_native_available();
        UiPermissions {
            desktop_enumerate: false,
            desktop_capture_roi: false,
            desktop_ocr: false,
            desktop_save: false,
            desktop_cloud_send: false,
            cua_action: false,
            chrome_action: false,
            build_recipe: self.build_recipe_available(),
            android_adb: self.android_adb_available(),
            workspace_read_native: native_ready,
            native_workspace_id: self
                .driver_ctx
                .build_workspace
                .as_ref()
                .map(|w| w.workspace_id.clone()),
            native_cache_enabled: self.driver_ctx.config.native_exec.cache_enabled,
            native_cache_max_bytes: self
                .driver_ctx
                .config
                .native_exec
                .effective_max_cache_bytes(),
            allowed_desktop_apps: desktop_apps,
            allowed_browser_origins: origins,
        }
    }

    fn snapshot(&self) -> UiSnapshot {
        let gateway_online = self.is_gateway_online_and_authorized();
        let paired_legacy = self
            .agent
            .as_ref()
            .is_some_and(|a| !a.stopped() && !a.revoked());
        let unknown_count = self
            .journal_history
            .iter()
            .filter(|e| e.requires_reconfirmation)
            .count();
        UiSnapshot {
            mode: if self.gateway_runtime.is_some() {
                "REAL_GATEWAY_RUNTIME"
            } else {
                "LOCAL_MOCK_ONLY"
            },
            build_channel: "DEVELOPMENT_UNSIGNED",
            connection: if self.revoked {
                "REVOKED"
            } else if self.init_error.is_some() {
                "JOURNAL_UNAVAILABLE"
            } else if gateway_online {
                "ONLINE_AUTHENTICATED"
            } else if paired_legacy {
                "ONLINE_MOCK"
            } else {
                "UNPAIRED_OFFLINE"
            },
            phase: if gateway_online {
                "ONLINE_AUTHENTICATED"
            } else {
                phase_label(self.phase)
            },
            server_endpoint: self.server_endpoint.clone(),
            device_id: self.scope.device_id.clone(),
            device_identity_id: self.scope.device_identity_id.clone(),
            tenant_id: self.scope.tenant_id.clone(),
            owner_user_id: self.scope.owner_user_id.clone(),
            capabilities: self.capabilities(),
            capability_revision: self.capability_revision,
            active_permissions: self.active_permissions(),
            target_windows: self.target_windows.clone(),
            grant_expires_at_ms: self.grant_expires_at_ms.clone(),
            journal_history: self.journal_history.clone(),
            unknown_count,
            pending_action: if unknown_count > 0 {
                "UNKNOWN 操作の確認待ち（自動再試行は停止）"
            } else {
                "なし"
            },
            paused: self.paused,
            revoked: self.revoked,
            stopped: self.stopped,
            persisted: self.control_persisted,
            audit: self.audit.clone(),
            cloud_authorized: gateway_online,
            real_device_io_enabled: gateway_online && self.driver_ctx.config.is_active(),
        }
    }
}

/// Non-secret device enrollment metadata persisted alongside `journal.db`.
/// Private keys are NEVER stored here; they remain strictly in the OS DPAPI `IdentityStore`.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PersistedEnrollment {
    pub connect_url: String,
    pub server_origin: String,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub device_identity_id: String,
    pub device_id: String,
    pub workspace_id: String,
    pub task_id: String,
    pub server_verifying_key_hex: String,
    pub revocation_generation: u64,
    pub real_drivers_enabled: bool,
    pub identity_store_root: PathBuf,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
struct UiPairingChallenge {
    verification_code: String,
    snapshot: UiSnapshot,
}

struct PendingPairingState {
    session: PairingSession,
    enrollment: PersistedEnrollment,
}

fn decode_hex_exact<const N: usize>(hex_str: &str) -> Result<[u8; N], String> {
    let trimmed = hex_str.trim();
    if trimmed.len() != N * 2 || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("INVALID_HEX_ENCODING".into());
    }
    let mut out = [0u8; N];
    for (i, b) in out.iter_mut().enumerate() {
        *b = u8::from_str_radix(&trimmed[i * 2..i * 2 + 2], 16)
            .map_err(|_| "INVALID_HEX_ENCODING".to_string())?;
    }
    Ok(out)
}

fn derive_https_origin(wss_url: &str) -> Result<String, String> {
    let mut parsed =
        url::Url::parse(wss_url.trim()).map_err(|_| "INVALID_WSS_ENDPOINT".to_string())?;
    if parsed.scheme() != "wss" || parsed.host_str().is_none() {
        return Err("INVALID_WSS_ENDPOINT".into());
    }
    parsed
        .set_scheme("https")
        .map_err(|_| "INVALID_WSS_ENDPOINT".to_string())?;
    Ok(parsed.origin().ascii_serialization())
}

fn enrollment_file_path(journal_path: &Path) -> PathBuf {
    if let Some(explicit) = std::env::var_os("AIAGENT_DEVICE_ENROLLMENT_PATH") {
        if !explicit.is_empty() {
            return PathBuf::from(explicit);
        }
    }
    journal_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join("enrollment.json")
}

fn default_identity_store_root(journal_path: &Path) -> PathBuf {
    journal_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .to_path_buf()
}

fn build_scope_from_enrollment(enr: &PersistedEnrollment, os_user: String) -> DriverScopeBinding {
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

/// Managed desktop application state separating the UI state mutex from the lock-free
/// gateway control handle and the resident authenticated WSS connection runtime so
/// emergency `Local Stop`, `Revoke`, `Disconnect`, and `Pause` abort in-flight native
/// work and close the live WSS link without blocking on dispatch execution.
pub struct AppState {
    ui: Arc<Mutex<UiState>>,
    live_control: Arc<RwLock<Option<GatewayControlHandle>>>,
    wss_runtime: Arc<Mutex<Option<WssConnectionHandle>>>,
    active_wss_epoch: Arc<AtomicU64>,
    pending_pairing: Mutex<Option<PendingPairingState>>,
    tokio_rt: Arc<tokio::runtime::Runtime>,
}

impl AppState {
    fn new(ui: UiState) -> Self {
        let tokio_rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("failed to initialize desktop async runtime");
        Self {
            ui: Arc::new(Mutex::new(ui)),
            live_control: Arc::new(RwLock::new(None)),
            wss_runtime: Arc::new(Mutex::new(None)),
            active_wss_epoch: Arc::new(AtomicU64::new(0)),
            pending_pairing: Mutex::new(None),
            tokio_rt: Arc::new(tokio_rt),
        }
    }

    /// Attaches an authenticated product Gateway Dispatch runtime (`RealDriverContext` +
    /// shared SQLite `LocalJournalFence` + `GatewayDispatchHandler`) to the desktop host.
    pub fn attach_gateway_runtime(
        &self,
        server_endpoint: String,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
    ) -> Result<SharedGatewayHandler, String> {
        let mut guard = self.ui.lock().map_err(|_| "STATE_LOCKED".to_string())?;
        let (handler, control) = guard.attach_gateway_runtime(
            server_endpoint,
            server_verifying_key,
            active_scope,
            real_drivers_enabled,
        )?;
        if let Ok(mut slot) = self.live_control.write() {
            *slot = Some(control);
        }
        Ok(handler)
    }

    /// Starts (or replaces) the resident authenticated WSS connection loop using the
    /// provided `IdentityProvider` (DPAPI in production), invalidating any previous WSS
    /// connection before spawning the new one.
    pub fn start_wss_connection_with_provider<P: IdentityProvider + 'static>(
        &self,
        endpoint: WssEndpointConfig,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
        identity_provider: Arc<P>,
    ) -> Result<u64, String> {
        // Invalidate and shut down any prior WSS connection before starting the new one.
        let epoch = next_connection_epoch();
        self.active_wss_epoch.store(epoch, Ordering::SeqCst);
        if let Ok(mut slot) = self.wss_runtime.lock() {
            if let Some(mut old) = slot.take() {
                old.shutdown_now();
            }
        }

        let (handler, control, initial_cap_rev) = {
            let mut guard = self.ui.lock().map_err(|_| "STATE_LOCKED".to_string())?;
            let (h, c) = guard.attach_gateway_runtime_with_online(
                endpoint.connect_url.clone(),
                server_verifying_key,
                active_scope,
                real_drivers_enabled,
                false,
            )?;
            if !guard.revoked {
                guard.phase = ConnectionPhase::PairedOffline;
            }
            guard.sync_capabilities();
            let rev = guard.capability_revision;
            (h, c, rev)
        };
        if let Ok(mut slot) = self.live_control.write() {
            *slot = Some(control.clone());
        }

        let ui_obs = Arc::clone(&self.ui);
        let live_ctrl_obs = Arc::clone(&self.live_control);
        let epoch_obs = Arc::clone(&self.active_wss_epoch);
        let control_obs = control.clone();

        let wss_handle = GatewayWssRuntime::spawn(
            self.tokio_rt.handle(),
            epoch,
            endpoint,
            identity_provider,
            handler,
            control,
            initial_cap_rev,
            move |event| {
                // Fence out stale events from superseded connections.
                if epoch_obs.load(Ordering::SeqCst) != epoch {
                    return;
                }
                match event {
                    WssRuntimeEvent::Connected { generation, .. } => {
                        if let Ok(mut guard) = ui_obs.lock() {
                            if !guard.stopped && !guard.revoked {
                                let keep_paused =
                                    control_obs.is_user_paused() || guard.has_unresolved_unknown();
                                guard.paused = keep_paused;
                                guard.driver_ctx.cancel_token = control_obs.live_cancel_token();
                                guard.phase = ConnectionPhase::OnlineMock;
                                guard.sync_capabilities();
                                guard.audit.push(format!(
                                    "WSS_CONNECTED: generation={generation} epoch={epoch}"
                                ));
                                let _ = guard.persist_control();
                            }
                        }
                    }
                    WssRuntimeEvent::Disconnected { reason, .. } => {
                        if let Ok(mut guard) = ui_obs.lock() {
                            guard.paused = true;
                            if !guard.revoked {
                                guard.phase = ConnectionPhase::PairedOffline;
                            }
                            guard.sync_capabilities();
                            guard
                                .audit
                                .push(format!("WSS_DISCONNECTED: reason={reason}"));
                            let _ = guard.persist_control();
                        }
                    }
                    WssRuntimeEvent::RemoteControl { action, .. } => {
                        if let Ok(mut guard) = ui_obs.lock() {
                            match action.as_str() {
                                "REVOKE" => {
                                    let _ = guard.revoke_local_device();
                                }
                                "STOP" => {
                                    let _ = guard.stop_local_emergency();
                                }
                                "PAUSE" => {
                                    let _ = guard.pause_local();
                                }
                                _ => {}
                            }
                        }
                    }
                    WssRuntimeEvent::DispatchProcessed { .. } => {
                        if let Ok(mut guard) = ui_obs.lock() {
                            guard.refresh_journal_history();
                            guard.sync_capabilities();
                        }
                    }
                    WssRuntimeEvent::Stopped { reason, .. } => {
                        if epoch_obs.load(Ordering::SeqCst) == epoch {
                            if let Ok(mut slot) = live_ctrl_obs.write() {
                                *slot = None;
                            }
                            if let Ok(mut guard) = ui_obs.lock() {
                                guard.sync_capabilities();
                                guard
                                    .audit
                                    .push(format!("WSS_RUNTIME_STOPPED: reason={reason}"));
                                let _ = guard.persist_control();
                            }
                        }
                    }
                    WssRuntimeEvent::Reconnecting { .. }
                    | WssRuntimeEvent::CapabilityAcked { .. }
                    | WssRuntimeEvent::DispatchStarted { .. } => {}
                }
            },
        );

        if let Ok(mut slot) = self.wss_runtime.lock() {
            if self.active_wss_epoch.load(Ordering::SeqCst) != epoch {
                let mut stale = wss_handle;
                stale.shutdown_now();
                return Err("WSS_CONNECTION_SUPERSEDED".into());
            }
            *slot = Some(wss_handle);
        }
        Ok(epoch)
    }

    /// Connects using a `PersistedEnrollment` and the production Windows DPAPI `IdentityStore`.
    pub fn connect_enrolled_dpapi(&self, enr: &PersistedEnrollment) -> Result<u64, String> {
        let server_verifying_key = decode_hex_exact::<32>(&enr.server_verifying_key_hex)?;
        let endpoint =
            WssEndpointConfig::production(enr.connect_url.clone()).map_err(str::to_string)?;
        let provider = Arc::new(DpapiIdentityProvider {
            store_root: enr.identity_store_root.clone(),
            tenant_id: enr.tenant_id.clone(),
            owner_user_id: enr.owner_user_id.clone(),
            device_identity_id: enr.device_identity_id.clone(),
            device_id: enr.device_id.clone(),
            server_origin: enr.server_origin.clone(),
            revocation_generation: enr.revocation_generation,
        });
        // Verify DPAPI identity is loadable (fail-closed on non-Windows or missing key).
        let id = provider.load_identity()?;
        let scope = build_scope_from_enrollment(enr, id.os_user_sid().to_owned());
        self.start_wss_connection_with_provider(
            endpoint,
            server_verifying_key,
            scope,
            enr.real_drivers_enabled,
            provider,
        )
    }

    /// Startup hook: automatically resumes the resident WSS connection when a valid
    /// non-secret `enrollment.json` exists and the device is not stopped/revoked.
    pub fn try_autostart_enrolled_wss(&self) {
        let journal_path = {
            let Ok(guard) = self.ui.lock() else {
                return;
            };
            if guard.stopped
                || guard.revoked
                || guard.init_error.is_some()
                || guard.has_unresolved_unknown()
            {
                return;
            }
            guard.journal_path.clone()
        };
        if journal_path.as_os_str().is_empty() {
            return;
        }
        let enr_path = enrollment_file_path(&journal_path);
        let Ok(raw) = std::fs::read_to_string(&enr_path) else {
            return;
        };
        let Ok(enr) = serde_json::from_str::<PersistedEnrollment>(&raw) else {
            if let Ok(mut guard) = self.ui.lock() {
                guard
                    .audit
                    .push("ENROLLMENT_METADATA_INVALID: fail-closed offline".into());
            }
            return;
        };
        if let Err(err) = self.connect_enrolled_dpapi(&enr) {
            if let Ok(mut guard) = self.ui.lock() {
                guard.audit.push(format!("WSS_AUTOSTART_SKIPPED: {err}"));
            }
        }
    }

    fn push_live_capabilities_to_wss(&self, ui: &UiState) {
        if let Ok(slot) = self.wss_runtime.lock() {
            if let Some(handle) = slot.as_ref() {
                handle.push_capabilities(ui.capability_revision, ui.capabilities());
            }
        }
    }

    fn signal_wss_control_and_shutdown(&self, action: &'static str) {
        self.active_wss_epoch.fetch_add(1, Ordering::SeqCst);
        let maybe_handle = self
            .wss_runtime
            .lock()
            .ok()
            .and_then(|mut slot| slot.take());
        if let Some(handle) = maybe_handle {
            self.tokio_rt.spawn(async move {
                handle
                    .shutdown_after_control(action, std::time::Duration::from_millis(300))
                    .await;
            });
        }
    }

    /// Cleanly shuts down the resident WSS runtime, cancels in-flight work, and clears
    /// pending pairing sessions (invoked on Tauri app exit and `Drop`).
    pub fn shutdown_wss_runtime(&self) {
        self.active_wss_epoch.fetch_add(1, Ordering::SeqCst);
        if let Some(ctrl) = self.live_control_handle() {
            ctrl.trigger_disconnect();
        }
        self.clear_live_control();
        if let Ok(mut pairing) = self.pending_pairing.lock() {
            *pairing = None;
        }
        if let Ok(mut slot) = self.wss_runtime.lock() {
            if let Some(mut handle) = slot.take() {
                handle.shutdown_now();
            }
        }
    }

    /// Executes an authenticated `DISPATCH` JSON frame on the attached `GatewayDispatchHandler`
    /// WITHOUT holding `AppState::ui` during execution, so concurrent `Local Stop`/`Revoke`/
    /// `Disconnect` commands remain non-blocking.
    pub fn dispatch_gateway_envelope<I: DispatchIdentity>(
        &self,
        identity: &I,
        envelope_json: &str,
        now_ms: u64,
    ) -> Result<String, String> {
        let handler = {
            let guard = self.ui.lock().map_err(|_| "STATE_LOCKED".to_string())?;
            guard
                .gateway_dispatch_handle()
                .ok_or_else(|| "GATEWAY_RUNTIME_NOT_ATTACHED".to_string())?
        };
        let envelope: serde_json::Value = serde_json::from_str(envelope_json)
            .map_err(|_| "INVALID_DISPATCH_ENVELOPE_JSON".to_string())?;
        let prep = {
            let mut h = handler
                .lock()
                .map_err(|_| "DISPATCH_HANDLER_POISONED".to_string())?;
            h.prepare_dispatch(identity, &envelope, now_ms)
        };
        let response_val = match prep {
            aiagent_device_drivers::gateway_dispatch::DispatchPrepOutcome::Immediate(v) => v,
            aiagent_device_drivers::gateway_dispatch::DispatchPrepOutcome::Admitted(prepared) => {
                let active_gen = prepared.session_generation();
                let exec_res =
                    aiagent_device_drivers::gateway_dispatch::execute_prepared_dispatch(&prepared);
                let mut h = handler
                    .lock()
                    .map_err(|_| "DISPATCH_HANDLER_POISONED".to_string())?;
                h.finalize_prepared_dispatch(identity, *prepared, exec_res, active_gen)
            }
        };
        let response = serde_json::to_string(&response_val)
            .map_err(|_| "DISPATCH_RESPONSE_SERIALIZE_FAILED".to_string())?;
        if let Ok(mut guard) = self.ui.lock() {
            guard.refresh_journal_history();
            guard.sync_capabilities();
        }
        Ok(response)
    }

    /// Queries a cached signed receipt (`RECEIPT_QUERY`) from the attached gateway runtime.
    pub fn query_gateway_receipt(&self, tool_intent_id: &str) -> Result<String, String> {
        let handler = {
            let guard = self.ui.lock().map_err(|_| "STATE_LOCKED".to_string())?;
            guard
                .gateway_dispatch_handle()
                .ok_or_else(|| "GATEWAY_RUNTIME_NOT_ATTACHED".to_string())?
        };
        let h = handler
            .lock()
            .map_err(|_| "DISPATCH_HANDLER_POISONED".to_string())?;
        Ok(h.handle_receipt_query_json_str(tool_intent_id))
    }

    /// Returns the lock-free control handle for the currently attached gateway runtime.
    pub fn live_control_handle(&self) -> Option<GatewayControlHandle> {
        self.live_control.read().ok().and_then(|g| g.clone())
    }

    fn clear_live_control(&self) {
        if let Ok(mut slot) = self.live_control.write() {
            *slot = None;
        }
    }
}

impl Drop for AppState {
    fn drop(&mut self) {
        self.shutdown_wss_runtime();
    }
}

#[tauri::command]
fn init_ui_session(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
) -> Result<UiSessionBootstrap, String> {
    state
        .ui
        .lock()
        .map_err(|_| "STATE_LOCKED".to_string())?
        .claim_ipc_session(window.label())
}

#[tauri::command]
fn snapshot(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.refresh_journal_history();
    guard.sync_capabilities();
    Ok(guard.snapshot())
}

#[tauri::command]
fn pause_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if let Some(ctrl) = state.live_control_handle() {
        ctrl.set_paused(true);
    }
    guard.pause_local()?;
    state.push_live_capabilities_to_wss(&guard);
    Ok(guard.snapshot())
}

#[tauri::command]
fn resume_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.resume_local()?;
    state.push_live_capabilities_to_wss(&guard);
    Ok(guard.snapshot())
}

#[tauri::command]
fn stop_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if let Some(ctrl) = state.live_control_handle() {
        ctrl.trigger_local_stop();
    }
    guard.stop_local_emergency()?;
    state.signal_wss_control_and_shutdown("STOP");
    state.clear_live_control();
    Ok(guard.snapshot())
}

#[tauri::command]
fn revoke_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if let Some(ctrl) = state.live_control_handle() {
        ctrl.trigger_revoke();
    }
    guard.revoke_local_device()?;
    let enr_path = enrollment_file_path(&guard.journal_path);
    let _ = std::fs::remove_file(enr_path);
    state.signal_wss_control_and_shutdown("REVOKE");
    state.clear_live_control();
    Ok(guard.snapshot())
}

#[tauri::command]
fn confirm_unknown_intent(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    intent_id: String,
    confirmed_applied: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.confirm_unknown_intent(&intent_id, confirmed_applied)?;
    state.push_live_capabilities_to_wss(&guard);
    Ok(guard.snapshot())
}

#[cfg(test)]
impl UiState {
    fn recover_legacy_stop_internal(&mut self, confirmation: &str) -> Result<(), String> {
        self.control_persisted = false;
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
        if self.revoked {
            return Err("CANNOT_RECOVER_REVOKED_DEVICE".into());
        }
        let Some(journal) = self.journal.as_mut() else {
            return Err("JOURNAL_UNAVAILABLE".into());
        };
        let rec = journal.owner_confirm_clear_legacy_stop(confirmation)?;
        self.stopped = rec.stopped;
        self.revoked = rec.revoked;
        self.audit = rec.audit;
        self.control_persisted = true;
        self.sync_capabilities();
        Ok(())
    }
}

#[tauri::command]
fn recover_legacy_stop(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    _confirmation: String,
) -> Result<UiSnapshot, String> {
    let guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    Err("OWNER_AUTHENTICATED_RECOVERY_UNAVAILABLE".into())
}

#[tauri::command]
fn pair_cloud(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
    client_cert_present: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    let cfg = CloudPairingConfig {
        endpoint,
        ca_pin_sha256,
        client_cert_present,
        tls_handshake_verified: false, // UI alone may never fabricate a verified mTLS handshake
    };
    let fence = Fence {
        device_claim_epoch: aiagent_device_core::Epoch(1),
        lease_epoch: aiagent_device_core::Epoch(1),
        restore_incarnation: aiagent_device_core::Epoch(1),
        connection_generation: aiagent_device_core::Epoch(1),
        goal_revision: aiagent_device_core::Epoch(1),
        policy_revision: aiagent_device_core::Epoch(1),
    };
    guard
        .pair_cloud(cfg, fence, LocalAdapters::default())
        .map_err(|e| e.to_string())?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn perform_local_action(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if guard.stopped || guard.revoked || guard.paused {
        return Err("LOCAL_STOP_OR_REVOKED".into());
    }
    if guard.has_unresolved_unknown() {
        return Err("UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION".into());
    }
    let Some((req, grant, permit, now_ms)) = guard.pending_admitted.take() else {
        return Err(if guard.agent.is_none() {
            "UNPAIRED"
        } else {
            "NO_ADMITTED_CLOUD_GRANT"
        }
        .into());
    };
    let dec = guard.execute_admitted_action(&req, &grant, Some(permit), now_ms);
    if let Decision::Denied(reason) = dec {
        return Err(reason.into());
    }
    Ok(guard.snapshot())
}

#[tauri::command]
fn configure_connection(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_connection(endpoint, ca_pin_sha256)?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn configure_local_policy(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    allowed_desktop_apps: Vec<String>,
    allowed_browser_origins: Vec<String>,
    allow_mock_build: bool,
    allow_mock_android: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_local_policy(
        allowed_desktop_apps,
        allowed_browser_origins,
        allow_mock_build,
        allow_mock_android,
    )?;
    state.push_live_capabilities_to_wss(&guard);
    Ok(guard.snapshot())
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
fn configure_native_exec(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    enabled: bool,
    workspace_id: Option<String>,
    workspace_root: Option<String>,
    cache_enabled: bool,
    max_cache_bytes: Option<usize>,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_native_exec(
        enabled,
        workspace_id,
        workspace_root,
        cache_enabled,
        max_cache_bytes,
    )?;
    state.push_live_capabilities_to_wss(&guard);
    Ok(guard.snapshot())
}

#[tauri::command]
fn disconnect_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if let Some(ctrl) = state.live_control_handle() {
        ctrl.trigger_disconnect();
    }
    guard.disconnect_local()?;
    state.signal_wss_control_and_shutdown("DISCONNECT");
    state.clear_live_control();
    Ok(guard.snapshot())
}

#[tauri::command]
fn unpair_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    if let Some(ctrl) = state.live_control_handle() {
        ctrl.trigger_disconnect();
    }
    guard.unpair_local()?;
    let enr_path = enrollment_file_path(&guard.journal_path);
    let _ = std::fs::remove_file(enr_path);
    state.signal_wss_control_and_shutdown("DISCONNECT");
    state.clear_live_control();
    Ok(guard.snapshot())
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
async fn start_device_pairing(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    pair_url: String,
    connect_url: String,
    tenant_id: String,
    owner_user_id: String,
    device_identity_id: String,
    device_id: String,
    workspace_id: String,
    task_id: String,
    server_verifying_key_hex: String,
    pairing_id_hex: String,
    nonce_hex: String,
    issued_ms: u64,
    expires_ms: u64,
    token_hex: String,
    real_drivers_enabled: bool,
) -> Result<UiPairingChallenge, String> {
    let journal_path = {
        let guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
        guard.authorize_ipc(window.label(), &ipc_token)?;
        if guard.stopped || guard.revoked || guard.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        guard.journal_path.clone()
    };

    let _ = decode_hex_exact::<32>(&server_verifying_key_hex)?;
    let server_origin = derive_https_origin(&connect_url)?;
    let endpoint = WssEndpointConfig::production(connect_url.clone())
        .map_err(str::to_string)?
        .with_pair_url(pair_url)
        .map_err(str::to_string)?;
    let bootstrap = PairingBootstrap::new(
        decode_hex_exact::<16>(&pairing_id_hex)?,
        decode_hex_exact::<32>(&nonce_hex)?,
        issued_ms,
        expires_ms,
        decode_hex_exact::<32>(&token_hex)?,
    )
    .map_err(|e| format!("INVALID_PAIRING_BOOTSTRAP:{e:?}"))?;

    let store_root = default_identity_store_root(&journal_path);
    let dpapi = DpapiIdentityProvider {
        store_root: store_root.clone(),
        tenant_id: tenant_id.clone(),
        owner_user_id: owner_user_id.clone(),
        device_identity_id: device_identity_id.clone(),
        device_id: device_id.clone(),
        server_origin: server_origin.clone(),
        revocation_generation: 0,
    };
    let identity = dpapi.load_or_create_for_pairing()?;
    let session = WssPairingClient::start_pairing(&endpoint, identity, bootstrap).await?;
    let verification_code = session.verification_code().to_owned();

    let enrollment = PersistedEnrollment {
        connect_url: endpoint.connect_url,
        server_origin,
        tenant_id,
        owner_user_id,
        device_identity_id,
        device_id,
        workspace_id,
        task_id,
        server_verifying_key_hex,
        revocation_generation: 0,
        real_drivers_enabled,
        identity_store_root: store_root,
    };
    {
        let mut slot = state
            .pending_pairing
            .lock()
            .map_err(|_| "PAIRING_STATE_LOCKED".to_string())?;
        *slot = Some(PendingPairingState {
            session,
            enrollment,
        });
    }
    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard
        .audit
        .push("DEVICE_PAIRING_ATTACHED: オーナー承認コードを発行".into());
    let _ = guard.persist_control();
    Ok(UiPairingChallenge {
        verification_code,
        snapshot: guard.snapshot(),
    })
}

#[tauri::command]
async fn complete_device_pairing(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let journal_path = {
        let guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
        guard.authorize_ipc(window.label(), &ipc_token)?;
        if guard.stopped || guard.revoked || guard.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        guard.journal_path.clone()
    };

    let pending = {
        let mut slot = state
            .pending_pairing
            .lock()
            .map_err(|_| "PAIRING_STATE_LOCKED".to_string())?;
        slot.take()
            .ok_or_else(|| "NO_PENDING_PAIRING_SESSION".to_string())?
    };

    let _identity = WssPairingClient::complete_pairing(pending.session).await?;
    let enr_path = enrollment_file_path(&journal_path);
    let serialized = serde_json::to_string_pretty(&pending.enrollment)
        .map_err(|_| "ENROLLMENT_SERIALIZE_FAILED".to_string())?;
    std::fs::write(&enr_path, serialized).map_err(|_| "ENROLLMENT_PERSIST_FAILED".to_string())?;
    state.connect_enrolled_dpapi(&pending.enrollment)?;

    let mut guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    guard
        .audit
        .push("DEVICE_PAIRING_COMPLETED: 実WSS常駐接続を開始".into());
    let _ = guard.persist_control();
    Ok(guard.snapshot())
}

#[tauri::command]
fn connect_gateway(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let journal_path = {
        let guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
        guard.authorize_ipc(window.label(), &ipc_token)?;
        if guard.stopped || guard.revoked || guard.init_error.is_some() {
            return Err("LOCAL_STOP_OR_REVOKED".into());
        }
        guard.journal_path.clone()
    };
    let enr_path = enrollment_file_path(&journal_path);
    let raw = std::fs::read_to_string(&enr_path)
        .map_err(|_| "DEVICE_ENROLLMENT_NOT_FOUND".to_string())?;
    let enr: PersistedEnrollment =
        serde_json::from_str(&raw).map_err(|_| "ENROLLMENT_METADATA_INVALID".to_string())?;
    state.connect_enrolled_dpapi(&enr)?;
    let guard = state.ui.lock().map_err(|_| "STATE_LOCKED")?;
    Ok(guard.snapshot())
}

pub fn run() {
    let app = tauri::Builder::default()
        .manage(AppState::new(UiState::open_default()))
        .setup(|app| {
            app.state::<AppState>().try_autostart_enrolled_wss();
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            init_ui_session,
            snapshot,
            pause_local,
            resume_local,
            stop_local,
            revoke_local,
            confirm_unknown_intent,
            recover_legacy_stop,
            configure_connection,
            configure_local_policy,
            configure_native_exec,
            disconnect_local,
            unpair_local,
            pair_cloud,
            perform_local_action,
            start_device_pairing,
            complete_device_pairing,
            connect_gateway
        ])
        .build(tauri::generate_context!())
        .expect("failed to build desktop UI");

    app.run(|app_handle, event| {
        if matches!(
            event,
            tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit
        ) {
            app_handle.state::<AppState>().shutdown_wss_runtime();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct TempDir(PathBuf);
    impl TempDir {
        fn new() -> Self {
            static COUNTER: AtomicU64 = AtomicU64::new(0);
            let id = COUNTER.fetch_add(1, Ordering::Relaxed);
            let dir = std::env::temp_dir().join(format!(
                "aiagent-device-tauri-test-{}-{id}",
                std::process::id()
            ));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
        fn path(&self) -> &Path {
            &self.0
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn unpaired_never_authorizes_device_actions() {
        let dir = TempDir::new();
        let s = UiState::open_in(&dir.path().join("journal.db")).snapshot();
        assert!(!s.cloud_authorized);
        assert!(!s.real_device_io_enabled);
        assert_eq!(s.connection, "UNPAIRED_OFFLINE");
        assert_eq!(s.phase, "UNPAIRED");
        assert!(!s.persisted);
        assert_eq!(s.server_endpoint, "未接続");
        assert_eq!(s.device_id, "unpaired-device");
    }

    #[test]
    fn ipc_session_requires_main_window_single_claim_and_valid_token() {
        let dir = TempDir::new();
        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        assert_eq!(
            state.claim_ipc_session("secondary").err().as_deref(),
            Some("IPC_INVALID_WINDOW")
        );
        let boot = state.claim_ipc_session("main").unwrap();
        assert_eq!(boot.ipc_token.len(), 64);
        assert_eq!(
            state.claim_ipc_session("main").err().as_deref(),
            Some("IPC_SESSION_ALREADY_CLAIMED")
        );
        assert!(state.authorize_ipc("main", &boot.ipc_token).is_ok());
        assert_eq!(
            state.authorize_ipc("main", &"0".repeat(64)).unwrap_err(),
            "IPC_UNAUTHORIZED"
        );
        assert_eq!(
            state.authorize_ipc("popup", &boot.ipc_token).unwrap_err(),
            "IPC_INVALID_WINDOW"
        );
    }

    #[test]
    fn persistence_status_tracks_last_write_attempt() {
        let dir = TempDir::new();
        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        state.persist_control().unwrap();
        assert!(state.snapshot().persisted);
        state.journal = None;
        assert!(state.persist_control().is_err());
        let snapshot = state.snapshot();
        assert!(!snapshot.persisted);
        assert!(!snapshot.cloud_authorized && !snapshot.real_device_io_enabled);

        // Emergency stop fails closed and latches revoked if persistence fails while disconnected.
        assert!(state.stop_local_emergency().is_err());
        assert!(state.stopped && state.revoked);
    }

    #[test]
    fn stop_and_revoke_persist_across_reopen() {
        let dir = TempDir::new();
        let path = dir.path().join("journal.db");
        {
            let mut state = UiState::open_in(&path);
            state.stopped = true;
            state.revoked = true;
            state.phase = ConnectionPhase::Revoked;
            state.audit.push("LOCAL_REVOKE".into());
            state.persist_control().unwrap();
        }
        let reloaded = UiState::open_in(&path).snapshot();
        assert!(reloaded.stopped);
        assert!(reloaded.revoked);
        assert_eq!(reloaded.phase, "REVOKED");
        assert_eq!(reloaded.connection, "REVOKED");
        assert!(reloaded.audit.iter().any(|entry| entry == "LOCAL_REVOKE"));
    }

    #[test]
    fn pause_works_when_disconnected_and_unknown_blocks_resume_until_confirmed() {
        let dir = TempDir::new();
        let path = dir.path().join("journal.db");
        {
            let mut state = UiState::open_in(&path);
            state.persist_control().unwrap();
            let j = state.journal.as_mut().unwrap();
            j.begin("intent-in-flight", "fp-1", "1", "g-1", "p-1")
                .unwrap();
        }
        // Reopening detects STARTED row from previous process as UNKNOWN requiring confirmation.
        let mut reopened = UiState::open_in(&path);
        reopened.persist_control().unwrap();
        let snap = reopened.snapshot();
        assert_eq!(snap.unknown_count, 1);
        assert!(snap.paused);
        assert_eq!(
            reopened.resume_local().unwrap_err(),
            "UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION"
        );
        // Pause works offline.
        reopened.pause_local().unwrap();
        assert!(reopened.snapshot().paused);
        // Explicit user confirmation clears UNKNOWN without retrying.
        reopened
            .confirm_unknown_intent("intent-in-flight", false)
            .unwrap();
        assert_eq!(reopened.snapshot().unknown_count, 0);
        reopened.resume_local().unwrap();
        assert!(!reopened.snapshot().paused);
    }

    #[test]
    fn corrupted_journal_path_fails_closed() {
        let dir = TempDir::new();
        let state = UiState::open_in(dir.path());
        let snap = state.snapshot();
        assert!(snap.stopped);
        assert!(snap.paused);
        assert!(!snap.persisted);
        assert!(!snap.cloud_authorized);
        assert!(!snap.real_device_io_enabled);
        assert_eq!(snap.connection, "JOURNAL_UNAVAILABLE");
    }

    #[test]
    fn ui_config_and_html_start_hardened_and_fail_closed() {
        let conf = include_str!("../tauri.conf.json");
        assert!(conf.contains("\"withGlobalTauri\": false"));
        let html = include_str!("../../app/ui/index.html");
        assert!(html.contains("<button id=\"stop\" class=\"danger\" disabled>"));
        assert!(html.contains("<button id=\"revoke\" class=\"secondary\" disabled>"));
        let js = include_str!("../../app/ui/app.js");
        assert!(js.contains("__TAURI_INTERNALS__"));
    }

    #[test]
    fn tauri_state_routes_admitted_action_through_agent_execute_and_enforces_stop() {
        use aiagent_device_core::mock::mock_grant;
        use aiagent_device_core::{make_start_permit, Epoch, Operation, Target};

        let dir = TempDir::new();
        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        let fence = Fence {
            device_claim_epoch: Epoch(1),
            lease_epoch: Epoch(1),
            restore_incarnation: Epoch(1),
            connection_generation: Epoch(1),
            goal_revision: Epoch(1),
            policy_revision: Epoch(1),
        };
        let ws = dir.path().join("ws-1");
        std::fs::create_dir_all(&ws).unwrap();
        let req = ActionRequest::new(
            state.scope.clone(),
            fence.clone(),
            "intent-tauri-1".into(),
            Epoch(1),
            Operation::BuildRun,
            Target::Build {
                workspace_id: "ws-1".into(),
            },
            b"cargo check".to_vec(),
        );
        let grant = mock_grant(&req, "g-1", 200);
        // Unpaired refuses execution cleanly
        assert_eq!(
            state.execute_admitted_action(&req, &grant, None, 100),
            Decision::Denied("UNPAIRED")
        );

        state.policy.allow_mock_build = true;
        let cfg = CloudPairingConfig {
            endpoint: "wss://control.aiagent.example/ws".into(),
            ca_pin_sha256: "c".repeat(64),
            client_cert_present: true,
            tls_handshake_verified: true,
        };
        let adapters = LocalAdapters {
            build_root: Some(dir.path().to_path_buf()),
            ..Default::default()
        };
        assert_eq!(
            state.pair_cloud(cfg, fence, adapters),
            Err("AUTHENTICATED_TRANSPORT_UNAVAILABLE")
        );
        let permit = make_start_permit(&req, &grant, "p-1", 200);
        assert_eq!(
            state.execute_admitted_action(&req, &grant, Some(permit), 100),
            Decision::Denied("UNPAIRED")
        );
        state.stopped = true;
        if let Some(a) = state.agent.as_mut() {
            a.stop().unwrap();
        }
        assert_eq!(
            state.execute_admitted_action(&req, &grant, None, 100),
            Decision::Denied("LOCAL_STOP_OR_REVOKED")
        );
    }

    #[test]
    fn recover_legacy_stop_enforces_confirmation_and_permanent_revoke() {
        let dir = TempDir::new();
        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        assert_eq!(
            state.recover_legacy_stop_internal("WRONG").unwrap_err(),
            "OWNER_CONFIRMATION_REQUIRED"
        );
        assert_eq!(
            state
                .recover_legacy_stop_internal(LocalJournal::OWNER_RECOVERY_PHRASE)
                .unwrap_err(),
            "NOT_A_LEGACY_MIGRATED_STOP"
        );
        state.revoked = true;
        assert_eq!(
            state
                .recover_legacy_stop_internal(LocalJournal::OWNER_RECOVERY_PHRASE)
                .unwrap_err(),
            "CANNOT_RECOVER_REVOKED_DEVICE"
        );
    }

    #[test]
    fn dev_connection_policy_disconnect_and_unpair_maintain_fail_closed_guarantees() {
        let dir = TempDir::new();
        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        let initial = state.snapshot();
        assert_eq!(initial.build_channel, "DEVELOPMENT_UNSIGNED");

        assert_eq!(
            state
                .configure_connection("http://insecure.local".into(), String::new())
                .unwrap_err(),
            "INVALID_WSS_ENDPOINT"
        );
        state
            .configure_connection("wss://dev-gateway.local:8443/ws".into(), "a".repeat(64))
            .unwrap();
        let configured = state.snapshot();
        assert_eq!(
            configured.server_endpoint,
            "wss://dev-gateway.local:8443/ws"
        );
        assert!(!configured.cloud_authorized);
        assert!(!configured.real_device_io_enabled);

        assert!(state
            .configure_local_policy(
                vec!["notepad.exe".into()],
                vec!["javascript:alert(1)".into()],
                false,
                false,
            )
            .is_err());
        state
            .configure_local_policy(
                vec!["notepad.exe".into()],
                vec!["https://app.example".into()],
                true,
                false,
            )
            .unwrap();
        let with_policy = state.snapshot();
        assert_eq!(
            with_policy.active_permissions.allowed_desktop_apps,
            vec!["notepad.exe".to_string()]
        );
        assert_eq!(
            with_policy.active_permissions.allowed_browser_origins,
            vec!["https://app.example".to_string()]
        );

        state.disconnect_local().unwrap();
        let disconnected = state.snapshot();
        assert_eq!(disconnected.phase, "PAIRED_OFFLINE");
        assert!(disconnected.paused);

        state.unpair_local().unwrap();
        let unpaired = state.snapshot();
        assert_eq!(unpaired.phase, "UNPAIRED");
        assert_eq!(unpaired.server_endpoint, "未接続");
        assert!(!unpaired.cloud_authorized);
    }

    #[test]
    fn r5_native_exec_ui_config_capability_and_live_stop_revoke_cancellation() {
        let dir = TempDir::new();
        let ws_root = dir.path().join("workspace");
        std::fs::create_dir_all(&ws_root).unwrap();
        let ws_canonical = ws_root.canonicalize().unwrap();

        let mut state = UiState::open_in(&dir.path().join("journal.db"));
        let initial = state.snapshot();
        assert!(!initial.active_permissions.workspace_read_native);
        assert!(!initial.capabilities.contains(&"workspace_read_native"));

        // Enabling without a workspace root fails closed
        assert_eq!(
            state
                .configure_native_exec(true, None, None, true, None)
                .unwrap_err(),
            "NATIVE_WORKSPACE_REQUIRED_WHEN_ENABLED"
        );

        // Configure permitted workspace + cache cap + enable native exec while UNPAIRED:
        // R7 Capability rule: MUST NOT advertise workspace_read_native while offline/unpaired!
        state
            .configure_native_exec(
                true,
                Some("ws-ui-1".into()),
                Some(ws_canonical.to_string_lossy().into_owned()),
                true,
                Some(32 * 1024 * 1024),
            )
            .unwrap();
        let configured_offline = state.snapshot();
        assert!(
            !configured_offline.active_permissions.workspace_read_native,
            "workspace_read_native must not be advertised while unpaired/offline"
        );
        assert!(!configured_offline
            .capabilities
            .contains(&"workspace_read_native"));
        assert_eq!(
            configured_offline
                .active_permissions
                .native_workspace_id
                .as_deref(),
            Some("ws-ui-1")
        );
        assert!(configured_offline.active_permissions.native_cache_enabled);
        assert_eq!(
            configured_offline.active_permissions.native_cache_max_bytes,
            32 * 1024 * 1024
        );

        // Attach real authenticated Gateway Dispatch runtime -> capability becomes active and revision bumps!
        let scope = DriverScopeBinding {
            device_id: "01940000-0000-7000-8000-000000000031".to_owned(),
            user_id: "01940000-0000-7000-8000-000000000011".to_owned(),
            tenant_id: "01940000-0000-7000-8000-0000000000a1".to_owned(),
            workspace_id: "ws-ui-1".to_owned(),
            device_identity_id: "01940000-0000-7000-8000-000000000021".to_owned(),
            os_user: "test-user".to_owned(),
            run_id: "run-ui-1".to_owned(),
            task_id: "task-ui-1".to_owned(),
            attempt_id: "att-ui-1".to_owned(),
            device_claim_epoch: aiagent_device_core::Epoch(1),
            lease_epoch: aiagent_device_core::Epoch(1),
            goal_revision: aiagent_device_core::Epoch(1),
            restore_incarnation: aiagent_device_core::Epoch(0),
            connection_generation: aiagent_device_core::Epoch(1),
            policy_revision: aiagent_device_core::Epoch(1),
            revocation_generation: aiagent_device_core::Epoch(0),
        };
        let rev_before = configured_offline.capability_revision;
        let (handler, _ctrl) = state
            .attach_gateway_runtime(
                "wss://gateway.aiagent.local:8443/v1/device/connect".into(),
                [9u8; 32],
                scope.clone(),
                true,
            )
            .unwrap();
        let online_snap = state.snapshot();
        assert_eq!(online_snap.mode, "REAL_GATEWAY_RUNTIME");
        assert_eq!(online_snap.connection, "ONLINE_AUTHENTICATED");
        assert!(online_snap.cloud_authorized);
        assert!(online_snap.real_device_io_enabled);
        assert!(online_snap.active_permissions.workspace_read_native);
        assert!(online_snap.capabilities.contains(&"workspace_read_native"));
        assert!(online_snap.capability_revision > rev_before);
        assert!(handler
            .lock()
            .unwrap()
            .advertised_capabilities()
            .contains(&"workspace_read_native"));

        // Pause immediately drops workspace_read_native and bumps capability_revision
        let rev_online = online_snap.capability_revision;
        state.pause_local().unwrap();
        let paused_snap = state.snapshot();
        assert!(!paused_snap.active_permissions.workspace_read_native);
        assert!(!paused_snap.capabilities.contains(&"workspace_read_native"));
        assert!(paused_snap.capability_revision > rev_online);

        // Resume restores workspace_read_native cleanly
        state.resume_local().unwrap();
        let resumed_snap = state.snapshot();
        assert!(resumed_snap.active_permissions.workspace_read_native);
        assert!(resumed_snap.capabilities.contains(&"workspace_read_native"));

        // Disconnect cancels in-flight token immediately and drops capability
        let token_before_disc = state.driver_ctx.cancel_token.clone();
        assert!(!token_before_disc.is_cancelled());
        state.disconnect_local().unwrap();
        assert!(
            token_before_disc.is_cancelled(),
            "disconnect_local MUST immediately cancel in-flight native work"
        );
        let disc_snap = state.snapshot();
        assert!(!disc_snap.active_permissions.workspace_read_native);
        assert!(!disc_snap.capabilities.contains(&"workspace_read_native"));

        // Re-attach and verify Local Stop aborts in-flight token immediately and drops capability
        state.resume_local().unwrap();
        let _handler2 = state
            .attach_gateway_runtime(
                "wss://gateway.aiagent.local:8443/v1/device/connect".into(),
                [9u8; 32],
                scope,
                true,
            )
            .unwrap();
        let token_in_flight = state.driver_ctx.cancel_token.clone();
        assert!(!token_in_flight.is_cancelled());
        state.stop_local_emergency().unwrap();
        assert!(
            token_in_flight.is_cancelled(),
            "stop_local_emergency MUST immediately cancel in-flight native work"
        );
        let stopped_snap = state.snapshot();
        assert!(!stopped_snap.active_permissions.workspace_read_native);
        assert!(!stopped_snap.capabilities.contains(&"workspace_read_native"));

        // Revoke keeps everything fail-closed and blocks re-configuration
        state.revoke_local_device().unwrap();
        assert_eq!(
            state
                .configure_native_exec(
                    true,
                    Some("ws-ui-1".into()),
                    Some(ws_canonical.to_string_lossy().into_owned()),
                    true,
                    None
                )
                .unwrap_err(),
            "LOCAL_STOP_OR_REVOKED"
        );
    }

    #[test]
    fn r7_tauri_gateway_runtime_concurrent_stop_revoke_and_capability_updates() {
        let dir = TempDir::new();
        let ws_root = dir.path().join("workspace_r7");
        std::fs::create_dir_all(&ws_root).unwrap();
        let ws_canonical = ws_root.canonicalize().unwrap();

        std::fs::write(ws_canonical.join("hello.txt"), "hello-from-tauri-r7\n").unwrap();
        let app = AppState::new(UiState::open_in(&dir.path().join("journal.db")));
        let scope = DriverScopeBinding {
            device_id: "01940000-0000-7000-8000-000000000031".to_owned(),
            user_id: "01940000-0000-7000-8000-000000000011".to_owned(),
            tenant_id: "01940000-0000-7000-8000-0000000000a1".to_owned(),
            workspace_id: "ws-r7".to_owned(),
            device_identity_id: "01940000-0000-7000-8000-000000000021".to_owned(),
            os_user: "test-user".to_owned(),
            run_id: "run-r7".to_owned(),
            task_id: "task-r7".to_owned(),
            attempt_id: "att-r7".to_owned(),
            device_claim_epoch: aiagent_device_core::Epoch(1),
            lease_epoch: aiagent_device_core::Epoch(1),
            goal_revision: aiagent_device_core::Epoch(1),
            restore_incarnation: aiagent_device_core::Epoch(0),
            connection_generation: aiagent_device_core::Epoch(1),
            policy_revision: aiagent_device_core::Epoch(1),
            revocation_generation: aiagent_device_core::Epoch(0),
        };

        {
            let mut g = app.ui.lock().unwrap();
            assert_eq!(g.snapshot().capability_revision, 0);
            g.configure_native_exec(
                true,
                Some("ws-r7".into()),
                Some(ws_canonical.to_string_lossy().into_owned()),
                true,
                None,
            )
            .unwrap();
            // Still offline -> no capability bump yet
            assert_eq!(g.snapshot().capability_revision, 0);
        }

        let handler = app
            .attach_gateway_runtime(
                "wss://gateway.aiagent.local:8443/v1/device/connect".into(),
                [7u8; 32],
                scope,
                true,
            )
            .unwrap();
        assert!(app.live_control_handle().is_some());

        // 1. Attached AppState exposes live capability and handles RECEIPT_QUERY cleanly
        {
            let h = handler.lock().unwrap();
            assert_eq!(h.advertised_capabilities(), vec!["workspace_read_native"]);
        }
        let receipt_q = app.query_gateway_receipt("intent-unknown").unwrap();
        assert!(receipt_q.contains(r#""sent":false"#));

        // 2. While handler mutex is held (simulating an in-flight dispatch),
        //    configure_native_exec and resume_local fail closed with DISPATCH_IN_FLIGHT_RETRY
        //    WITHOUT blocking, while stop_local_emergency immediately cancels live_control!
        let (tx_locked, rx_locked) = std::sync::mpsc::channel();
        let (tx_release, rx_release) = std::sync::mpsc::channel();
        let handler_worker = Arc::clone(&handler);
        let worker = std::thread::spawn(move || {
            let guard = handler_worker.lock().unwrap();
            let ctrl = guard.control_handle();
            tx_locked.send(()).unwrap();
            rx_release.recv().unwrap();
            assert!(ctrl.is_cancelled());
            assert!(!ctrl.is_online_and_active());
            assert!(guard.advertised_capabilities().is_empty());
        });

        rx_locked.recv().unwrap();
        {
            let mut g = app.ui.lock().unwrap();
            assert_eq!(
                g.configure_native_exec(
                    true,
                    Some("ws-r7".into()),
                    Some(ws_canonical.to_string_lossy().into_owned()),
                    false,
                    None,
                )
                .unwrap_err(),
                "DISPATCH_IN_FLIGHT_RETRY"
            );
            g.pause_local().unwrap();
            assert_eq!(g.resume_local().unwrap_err(), "DISPATCH_IN_FLIGHT_RETRY");

            let rev_before = g.snapshot().capability_revision;
            g.stop_local_emergency().unwrap();
            let snap = g.snapshot();
            assert!(!snap.active_permissions.workspace_read_native);
            assert!(!snap.capabilities.contains(&"workspace_read_native"));
            assert!(snap.capability_revision >= rev_before);
        }
        tx_release.send(()).unwrap();
        worker.join().unwrap();

        // Syncing live status on handler reflects stopped + paused state immediately
        {
            let mut h = handler.lock().unwrap();
            h.sync_live_status();
            assert!(h.status.stopped);
            assert!(h.status.paused);
            assert!(h.advertised_capabilities().is_empty());
        }

        // 3. Disconnect and Revoke remain non-blocking and keep capabilities fail-closed
        {
            let mut g = app.ui.lock().unwrap();
            g.disconnect_local().unwrap();
            assert!(!g.snapshot().capabilities.contains(&"workspace_read_native"));
            g.revoke_local_device().unwrap();
            assert!(g.snapshot().revoked);
            assert!(!g.snapshot().capabilities.contains(&"workspace_read_native"));
        }
    }
}
