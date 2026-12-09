//! Tauri desktop UI backed by `aiagent-device-core`'s persisted `LocalJournal`
//! and `aiagent-device-drivers` metadata projections.
//! Enforces single-claim per-window UI IPC authentication, immediate local Pause/Stop/Revoke
//! (working even while disconnected), fail-closed persistence checks, and explicit user
//! confirmation for UNKNOWN operations (never auto-retried).

use aiagent_device_core::journal::EffectState;
use aiagent_device_core::protocol::hex_digest;
use aiagent_device_core::security::random_bytes;
use aiagent_device_core::{
    ActionRequest, Agent, CloudGrant, CloudPairingConfig, ConnectionPhase, ControlRecord, Decision,
    Fence, LocalAdapters, LocalJournal, LocalPolicy, Scope, StartPermit, TlsAuthenticatedChannel,
};
use aiagent_device_drivers::project_adb::TrustedProjectRoot;
use aiagent_device_drivers::runtime::RealDriverContext;
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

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

struct UiState {
    scope: Scope,
    server_endpoint: String,
    ca_pin_sha256: Option<String>,
    journal_path: PathBuf,
    phase: ConnectionPhase,
    policy: LocalPolicy,
    driver_ctx: RealDriverContext,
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
            },
        }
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
        self.audit
            .push("LOCAL_PAUSE: 新規ローカル操作を一時停止".into());
        if let Err(err) = self.persist_control() {
            self.stopped = true;
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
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
        self.paused = false;
        self.driver_ctx.reset_cancel_token();
        self.audit.push("LOCAL_RESUME: 一時停止を解除".into());
        self.persist_control()
    }

    fn stop_local_emergency(&mut self) -> Result<(), String> {
        self.driver_ctx.trigger_local_stop();
        if !self.stopped {
            self.control_persisted = false;
            self.paused = true;
            self.stopped = true;
            if let Some(agent) = self.agent.as_mut() {
                if let Err(err) = agent.stop() {
                    self.revoked = true;
                    self.phase = ConnectionPhase::Revoked;
                    return Err(err);
                }
            }
            self.audit
                .push("LOCAL_STOP: 緊急停止により新規操作を遮断".into());
        }
        if let Err(err) = self.persist_control() {
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
            return Err(err);
        }
        Ok(())
    }

    fn revoke_local_device(&mut self) -> Result<(), String> {
        self.driver_ctx.trigger_local_stop();
        if !self.revoked {
            self.control_persisted = false;
            self.paused = true;
            self.stopped = true;
            self.revoked = true;
            self.phase = ConnectionPhase::Revoked;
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
        self.driver_ctx.build_workspace = next_workspace;
        self.driver_ctx.config.native_exec.enabled = enabled;
        self.driver_ctx.config.native_exec.cache_enabled = cache_enabled;
        if let Some(cap) = max_cache_bytes {
            self.driver_ctx.config.native_exec.max_cache_bytes = cap;
        }
        self.driver_ctx.rebuild_workspace_cache();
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
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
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
        self.audit
            .push("LOCAL_DISCONNECT: 開発用セッション切断".into());
        self.persist_control()
    }

    fn unpair_local(&mut self) -> Result<(), String> {
        self.driver_ctx.trigger_disconnect();
        if self.init_error.is_some() {
            return Err("JOURNAL_UNAVAILABLE".into());
        }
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
        self.audit
            .push("LOCAL_UNPAIR: デバイスペアリング解除".into());
        self.persist_control()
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

    fn capabilities(&self) -> Vec<&'static str> {
        let mut caps = vec!["Mock Journal", "Mock Policy", "Local Stop", "Local Pause"];
        if self.policy.allow_mock_build {
            caps.push("Mock Build");
        }
        if self.policy.allow_mock_android {
            caps.push("Mock Android");
        }
        if !self.stopped
            && !self.revoked
            && self.driver_ctx.config.native_exec.enabled
            && self.driver_ctx.build_workspace.is_some()
        {
            caps.push("workspace_read_native");
        }
        caps
    }

    fn active_permissions(&self) -> UiPermissions {
        let mut desktop_apps: Vec<String> = self.policy.desktop_apps.iter().cloned().collect();
        desktop_apps.sort();
        let mut origins: Vec<String> = self.policy.browser_origins.iter().cloned().collect();
        origins.sort();
        UiPermissions {
            desktop_enumerate: false,
            desktop_capture_roi: false,
            desktop_ocr: false,
            desktop_save: false,
            desktop_cloud_send: false,
            cua_action: false,
            chrome_action: false,
            build_recipe: self.policy.allow_mock_build && self.driver_ctx.config.is_active(),
            android_adb: self.policy.allow_mock_android && self.driver_ctx.config.is_active(),
            workspace_read_native: !self.stopped
                && !self.revoked
                && self.driver_ctx.config.native_exec.enabled
                && self.driver_ctx.build_workspace.is_some(),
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
        let paired = self
            .agent
            .as_ref()
            .is_some_and(|a| !a.stopped() && !a.revoked());
        let unknown_count = self
            .journal_history
            .iter()
            .filter(|e| e.requires_reconfirmation)
            .count();
        UiSnapshot {
            mode: "LOCAL_MOCK_ONLY",
            build_channel: "DEVELOPMENT_UNSIGNED",
            connection: if self.revoked {
                "REVOKED"
            } else if self.init_error.is_some() {
                "JOURNAL_UNAVAILABLE"
            } else if paired {
                "ONLINE_MOCK"
            } else {
                "UNPAIRED_OFFLINE"
            },
            phase: phase_label(self.phase),
            server_endpoint: self.server_endpoint.clone(),
            device_id: self.scope.device_id.clone(),
            device_identity_id: self.scope.device_identity_id.clone(),
            tenant_id: self.scope.tenant_id.clone(),
            owner_user_id: self.scope.owner_user_id.clone(),
            capabilities: self.capabilities(),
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
            cloud_authorized: false,
            real_device_io_enabled: self.driver_ctx.config.is_active(),
        }
    }
}

#[tauri::command]
fn init_ui_session(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
) -> Result<UiSessionBootstrap, String> {
    state
        .lock()
        .map_err(|_| "STATE_LOCKED".to_string())?
        .claim_ipc_session(window.label())
}

#[tauri::command]
fn snapshot(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.refresh_journal_history();
    Ok(guard.snapshot())
}

#[tauri::command]
fn pause_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.pause_local()?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn resume_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.resume_local()?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn stop_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.stop_local_emergency()?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn revoke_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.revoke_local_device()?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn confirm_unknown_intent(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    intent_id: String,
    confirmed_applied: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.confirm_unknown_intent(&intent_id, confirmed_applied)?;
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
        Ok(())
    }
}

#[tauri::command]
fn recover_legacy_stop(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    _confirmation: String,
) -> Result<UiSnapshot, String> {
    let guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    Err("OWNER_AUTHENTICATED_RECOVERY_UNAVAILABLE".into())
}

#[tauri::command]
fn pair_cloud(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
    client_cert_present: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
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
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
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
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_connection(endpoint, ca_pin_sha256)?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn configure_local_policy(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    allowed_desktop_apps: Vec<String>,
    allowed_browser_origins: Vec<String>,
    allow_mock_build: bool,
    allow_mock_android: bool,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_local_policy(
        allowed_desktop_apps,
        allowed_browser_origins,
        allow_mock_build,
        allow_mock_android,
    )?;
    Ok(guard.snapshot())
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
fn configure_native_exec(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
    enabled: bool,
    workspace_id: Option<String>,
    workspace_root: Option<String>,
    cache_enabled: bool,
    max_cache_bytes: Option<usize>,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.configure_native_exec(
        enabled,
        workspace_id,
        workspace_root,
        cache_enabled,
        max_cache_bytes,
    )?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn disconnect_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.disconnect_local()?;
    Ok(guard.snapshot())
}

#[tauri::command]
fn unpair_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Mutex<UiState>>,
    ipc_token: String,
) -> Result<UiSnapshot, String> {
    let mut guard = state.lock().map_err(|_| "STATE_LOCKED")?;
    guard.authorize_ipc(window.label(), &ipc_token)?;
    guard.unpair_local()?;
    Ok(guard.snapshot())
}

pub fn run() {
    tauri::Builder::default()
        .manage(Mutex::new(UiState::open_default()))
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
            perform_local_action
        ])
        .run(tauri::generate_context!())
        .expect("failed to start desktop UI");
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

        // Configure permitted workspace + cache cap + enable native exec
        state
            .configure_native_exec(
                true,
                Some("ws-ui-1".into()),
                Some(ws_canonical.to_string_lossy().into_owned()),
                true,
                Some(32 * 1024 * 1024),
            )
            .unwrap();
        let configured = state.snapshot();
        assert!(configured.active_permissions.workspace_read_native);
        assert_eq!(
            configured.active_permissions.native_workspace_id.as_deref(),
            Some("ws-ui-1")
        );
        assert!(configured.active_permissions.native_cache_enabled);
        assert_eq!(
            configured.active_permissions.native_cache_max_bytes,
            32 * 1024 * 1024
        );
        assert!(configured.capabilities.contains(&"workspace_read_native"));

        // Clone the live cancel token (as an in-flight background worker does) and verify
        // disconnect, pause/resume, stop, and revoke signal cancellation immediately.
        let token_before_disc = state.driver_ctx.cancel_token.clone();
        assert!(!token_before_disc.is_cancelled());
        state.disconnect_local().unwrap();
        assert!(
            token_before_disc.is_cancelled(),
            "disconnect_local MUST immediately cancel in-flight native work"
        );

        // Resume resets cancel token cleanly
        state.resume_local().unwrap();
        let token_in_flight = state.driver_ctx.cancel_token.clone();
        assert!(!token_in_flight.is_cancelled());

        // Local Stop aborts in-flight token immediately and drops workspace_read_native capability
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
}
