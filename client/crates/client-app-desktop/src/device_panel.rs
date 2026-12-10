//! Unified Desktop Device Management Panel (R4 + R5 UI).
//!
//! Provides:
//! 1. **Windows Local Device Agent Panel** (`#[cfg(target_os = "windows")]` IPC bridge +
//!    cross-platform UI state model testable on Linux & Windows) with 100% parity against
//!    the 18 legacy Tauri controls/commands, default-off `UiOnly` mode, account/origin
//!    mismatch blocking, non-blocking bounded event queue (`DeviceUiEventQueue`), and
//!    fail-closed Trusted Shell Emergency Stop.
//! 2. **Server-Mediated Remote Windows PC Panel** (all platforms: Windows, Linux, macOS)
//!    backed by `client_core::RemoteDevicesState` and `/v1/devices/*` + Sentinel/Approval.
//!    On non-Windows (`#[cfg(not(target_os = "windows"))]`), ONLY server-mediated remote
//!    PC management is exposed with zero local IPC/Agent controls.

use crate::ime_clipboard::attach_accesskit_label;
use client_core::{
    ALLOWED_REMOTE_DEVICE_CAPABILITIES, RemoteDeviceActionRequest, RemoteDeviceCapabilities,
    RemoteDeviceConsent, RemoteDeviceControlAction, RemoteDeviceDispatch,
    RemoteDeviceExecutionPath, RemoteDeviceOperationReceipt, RemoteDevicePairingSession,
    RemoteDeviceStatus, RemoteDeviceSummary, RemoteDevicesState,
};
use client_render_egui::to_color32;
use client_theme::{ProtectedShellInvariants, ThemeSnapshot};
use egui::{Color32, CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke};
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;
use std::fmt;

/// Default bounded capacity for non-blocking UI event queue.
pub const DEFAULT_DEVICE_UI_EVENT_QUEUE_CAPACITY: usize = 64;

/// Explicit fail-closed warning text shown whenever Trusted Shell Local Stop cannot reach IPC.
pub const UNREACHABLE_STOP_WARNING_EN: &str = "Unreachable — Stop Unconfirmed";
pub const UNREACHABLE_STOP_WARNING_JA: &str = "接続不可 — 停止未確認";

/// UI language selector for JA/EN bilingual labels in the Device panel.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiLocale {
    #[default]
    En,
    Ja,
}

impl UiLocale {
    #[must_use]
    pub const fn text<'a>(self, en: &'a str, ja: &'a str) -> &'a str {
        match self {
            Self::En => en,
            Self::Ja => ja,
        }
    }
}

/// Default-off launch mode for the local Windows Device Agent.
///
/// `UiOnly` is the mandatory default: normal chat/Spaces usage NEVER spawns
/// `aiagent-device.exe` or connects to local IPC.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DesktopAgentLaunchMode {
    #[default]
    UiOnly,
    Unified,
    Headless,
}

impl DesktopAgentLaunchMode {
    #[must_use]
    pub const fn should_spawn_local_agent(self) -> bool {
        !matches!(self, Self::UiOnly)
    }

    #[must_use]
    pub const fn should_connect_ipc(self) -> bool {
        !matches!(self, Self::UiOnly)
    }

    #[must_use]
    pub const fn label(self, locale: UiLocale) -> &'static str {
        match self {
            Self::UiOnly => locale.text("UI Only (Agent Off)", "UIのみ（エージェント停止）"),
            Self::Unified => locale.text(
                "Unified (UI + Local Agent)",
                "統合モード（UI + ローカルエージェント）",
            ),
            Self::Headless => locale.text(
                "Headless (Background Service)",
                "ヘッドレス（バックグラウンド）",
            ),
        }
    }
}

#[cfg(target_os = "windows")]
impl From<DesktopAgentLaunchMode> for client_device_bridge::AgentLaunchMode {
    fn from(mode: DesktopAgentLaunchMode) -> Self {
        match mode {
            DesktopAgentLaunchMode::UiOnly => Self::UiOnly,
            DesktopAgentLaunchMode::Unified => Self::Unified,
            DesktopAgentLaunchMode::Headless => Self::Headless,
        }
    }
}

#[cfg(target_os = "windows")]
impl From<client_device_bridge::AgentLaunchMode> for DesktopAgentLaunchMode {
    fn from(mode: client_device_bridge::AgentLaunchMode) -> Self {
        match mode {
            client_device_bridge::AgentLaunchMode::UiOnly => Self::UiOnly,
            client_device_bridge::AgentLaunchMode::Unified => Self::Unified,
            client_device_bridge::AgentLaunchMode::Headless => Self::Headless,
        }
    }
}

/// Fail-closed status of the Trusted Shell Emergency Stop control.
///
/// SECURITY INVARIANT:
/// `Stopped` MUST ONLY be set when the local device service explicitly acknowledged
/// the stop over IPC. If IPC is unreachable, disconnected, timed out, or errored,
/// `Unreachable` is set and the UI displays "Unreachable — Stop Unconfirmed" — NEVER "Stopped".
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum LocalStopStatus {
    #[default]
    Idle,
    /// `UiOnly` mode with no running local agent or active IPC session.
    OfflineNotRunning,
    /// Local device service explicitly acknowledged the emergency stop over IPC.
    Stopped {
        stopped_at_epoch_ms: u64,
        preempted_lease: bool,
    },
    /// IPC was unreachable or failed to acknowledge — stop is UNCONFIRMED.
    Unreachable { reason: String },
}

impl LocalStopStatus {
    #[must_use]
    pub fn is_confirmed_stopped(&self) -> bool {
        matches!(self, Self::Stopped { .. })
    }

    #[must_use]
    pub fn is_unreachable(&self) -> bool {
        matches!(self, Self::Unreachable { .. })
    }

    #[must_use]
    pub fn banner_text(&self, locale: UiLocale) -> Option<String> {
        match self {
            Self::Idle => None,
            Self::OfflineNotRunning => Some(
                locale
                    .text(
                        "Local Agent Off (UiOnly — no local IPC active)",
                        "ローカルエージェント停止中（UiOnly — ローカルIPC未接続）",
                    )
                    .to_string(),
            ),
            Self::Stopped {
                stopped_at_epoch_ms,
                ..
            } => Some(format!(
                "{} (t={stopped_at_epoch_ms})",
                locale.text("Local Device Stopped", "ローカルデバイス停止確認済み")
            )),
            Self::Unreachable { reason } => Some(format!(
                "{}: {reason}",
                locale.text(UNREACHABLE_STOP_WARNING_EN, UNREACHABLE_STOP_WARNING_JA)
            )),
        }
    }
}

/// Local device connection & lifecycle badge state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LocalDeviceStatusBadge {
    #[default]
    Offline,
    Online,
    Stale,
    Paused,
    Stopped,
    Revoked,
    Unpaired,
}

impl LocalDeviceStatusBadge {
    #[must_use]
    pub const fn label(self, locale: UiLocale) -> &'static str {
        match self {
            Self::Online => locale.text("Online", "オンライン"),
            Self::Offline => locale.text("Offline", "オフライン"),
            Self::Stale => locale.text("Stale", "状態古い"),
            Self::Paused => locale.text("Paused", "一時停止"),
            Self::Stopped => locale.text("Stopped", "停止済み"),
            Self::Revoked => locale.text("Revoked", "失効済み"),
            Self::Unpaired => locale.text("Unpaired", "未ペアリング"),
        }
    }

    #[must_use]
    pub const fn badge_color(self) -> Color32 {
        match self {
            Self::Online => Color32::from_rgb(34, 139, 87),
            Self::Offline | Self::Unpaired => Color32::from_rgb(100, 108, 120),
            Self::Stale | Self::Paused => Color32::from_rgb(196, 132, 24),
            Self::Stopped | Self::Revoked => Color32::from_rgb(186, 44, 44),
        }
    }
}

/// Account & Origin binding checked before allowing local device agent operations.
///
/// If the signed-in UI account or server origin disagrees with the local Agent's
/// registered owner or origin, all mutating local actions (except Emergency Stop)
/// are strictly blocked and a prominent mismatch banner is displayed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AccountOriginBinding {
    pub ui_account_id: Option<String>,
    pub ui_server_origin: Option<String>,
    pub agent_registered_owner: Option<String>,
    pub agent_registered_origin: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AccountOriginMismatch {
    pub account_mismatch: Option<(String, String)>,
    pub origin_mismatch: Option<(String, String)>,
}

impl AccountOriginMismatch {
    #[must_use]
    pub fn describe(&self, locale: UiLocale) -> String {
        let mut parts = Vec::new();
        if let Some((ui_acc, agent_acc)) = &self.account_mismatch {
            parts.push(format!(
                "{}: UI='{ui_acc}' != Agent='{agent_acc}'",
                locale.text("Account mismatch", "アカウント不一致")
            ));
        }
        if let Some((ui_org, agent_org)) = &self.origin_mismatch {
            parts.push(format!(
                "{}: UI='{ui_org}' != Agent='{agent_org}'",
                locale.text("Origin mismatch", "オリジン不一致")
            ));
        }
        format!(
            "{} — {}",
            locale.text(
                "Local device actions blocked",
                "ローカルデバイス操作をブロックしました"
            ),
            parts.join("; ")
        )
    }
}

/// Normalizes an origin (`scheme://host[:port]`) without ever rewriting `http`/`https` into `wss`.
fn normalize_origin_for_comparison(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches('/');
    if let Some((scheme, rest)) = trimmed.split_once("://") {
        let authority = rest.split('/').next().unwrap_or(rest);
        format!(
            "{}://{}",
            scheme.to_ascii_lowercase(),
            authority.to_ascii_lowercase()
        )
    } else {
        trimmed.to_ascii_lowercase()
    }
}

impl AccountOriginBinding {
    #[must_use]
    pub fn check_mismatch(&self) -> Option<AccountOriginMismatch> {
        let account_mismatch = match (
            self.ui_account_id
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty()),
            self.agent_registered_owner
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty()),
        ) {
            (Some(ui_acc), Some(agent_acc)) if ui_acc != agent_acc => {
                Some((ui_acc.to_string(), agent_acc.to_string()))
            }
            _ => None,
        };

        let origin_mismatch = match (
            self.ui_server_origin
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty()),
            self.agent_registered_origin
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty()),
        ) {
            (Some(ui_org), Some(agent_org)) => {
                let norm_ui = normalize_origin_for_comparison(ui_org);
                let norm_agent = normalize_origin_for_comparison(agent_org);
                if norm_ui != norm_agent {
                    Some((norm_ui, norm_agent))
                } else {
                    None
                }
            }
            _ => None,
        };

        if account_mismatch.is_some() || origin_mismatch.is_some() {
            Some(AccountOriginMismatch {
                account_mismatch,
                origin_mismatch,
            })
        } else {
            None
        }
    }
}

/// Connection configuration draft (`wss://` endpoint & optional 64-hex `ca_pin_sha256`).
///
/// SECURITY: The WSS endpoint MUST be explicitly configured by the user or server
/// metadata; it is NEVER guessed by string-replacing `https://` -> `wss://`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LocalConnectionDraft {
    pub server_wss_endpoint: String,
    pub ca_pin_sha256: String,
    pub auto_reconnect: bool,
    pub validation_error: Option<String>,
}

impl LocalConnectionDraft {
    /// Validates `server_wss_endpoint` (must start with `wss://`) and optional
    /// `ca_pin_sha256` (must be empty or 64 hexadecimal chars).
    pub fn validate(&self) -> Result<(String, Option<String>), String> {
        let ep = self.server_wss_endpoint.trim();
        if !ep.starts_with("wss://") || ep.len() <= "wss://".len() {
            return Err(
                "Server endpoint must explicitly use wss:// (never inferred via string replacement)."
                    .to_string(),
            );
        }
        let pin_trimmed = self.ca_pin_sha256.trim();
        let pin = if pin_trimmed.is_empty() {
            None
        } else {
            let valid_hex =
                pin_trimmed.len() == 64 && pin_trimmed.chars().all(|c| c.is_ascii_hexdigit());
            if !valid_hex {
                return Err(
                    "ca_pin_sha256 must be empty or exactly 64 hexadecimal characters.".to_string(),
                );
            }
            Some(pin_trimmed.to_ascii_lowercase())
        };
        Ok((ep.to_string(), pin))
    }
}

/// Local policy editor draft covering workspaces, `desktop_apps`, `browser_origins`,
/// and explicit host driver opt-ins.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LocalPolicyDraft {
    pub workspaces_csv: String,
    pub desktop_apps_csv: String,
    pub browser_origins_csv: String,
    pub allow_screen_capture_opt_in: bool,
    pub allow_desktop_input_opt_in: bool,
}

impl LocalPolicyDraft {
    #[must_use]
    pub fn parsed_workspaces(&self) -> Vec<String> {
        split_csv(&self.workspaces_csv)
    }

    #[must_use]
    pub fn parsed_desktop_apps(&self) -> Vec<String> {
        split_csv(&self.desktop_apps_csv)
    }

    #[must_use]
    pub fn parsed_browser_origins(&self) -> Vec<String> {
        split_csv(&self.browser_origins_csv)
    }
}

fn split_csv(raw: &str) -> Vec<String> {
    raw.split([',', '\n'])
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect()
}

/// Native Exec & sharded cache configuration draft (`cmd_13`: `configure_native_exec`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NativeExecDraft {
    pub enabled: bool,
    pub workspace_root: String,
    pub cache_enabled: bool,
    pub cache_max_entries: usize,
    pub cache_max_bytes_mb: u32,
    pub watch_filesystem: bool,
}

impl Default for NativeExecDraft {
    fn default() -> Self {
        Self {
            enabled: false,
            workspace_root: String::new(),
            cache_enabled: true,
            cache_max_entries: 4096,
            cache_max_bytes_mb: 128,
            watch_filesystem: true,
        }
    }
}

/// Local pairing wizard draft (`cmd_16` / `cmd_17`).
/// Manual `Debug` redacts `confirmation_code`.
#[derive(Clone, Default, PartialEq, Eq)]
pub struct LocalPairingDraft {
    pub pairing_id: String,
    pub confirmation_code: String,
    pub active_challenge_code: Option<String>,
    pub expires_at: Option<String>,
}

impl fmt::Debug for LocalPairingDraft {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LocalPairingDraft")
            .field("pairing_id", &self.pairing_id)
            .field("confirmation_code", &"<REDACTED>")
            .field("active_challenge_code", &self.active_challenge_code)
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

/// Audit log row displayed in the Journal & Operations tab.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuditLogEntryView {
    pub entry_id: String,
    pub timestamp_epoch_ms: u64,
    pub operation: String,
    pub actor: String,
    pub outcome: String,
    pub detail: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OperationExecutionState {
    Running,
    Unknown,
    Completed,
    Failed,
}

/// In-flight or UNKNOWN operation requiring human reconciliation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InFlightOperationView {
    pub op_id: String,
    pub operation: String,
    pub target: String,
    pub started_at_ms: u64,
    pub state: OperationExecutionState,
}

/// Snapshot payload pushed into the bounded non-blocking `DeviceUiEventQueue`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeviceUiSnapshotEvent {
    pub status: LocalDeviceStatusBadge,
    pub device_id: Option<String>,
    pub owner_account: Option<String>,
    pub registered_origin: Option<String>,
    pub advertised_capabilities: Vec<String>,
    pub control_persisted: bool,
    pub updated_at_ms: u64,
}

/// Non-blocking events drained by the egui render loop on each frame.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DeviceUiEvent {
    SnapshotUpdated(DeviceUiSnapshotEvent),
    AuditLogAppended(AuditLogEntryView),
    OperationUpdated(InFlightOperationView),
    EventGap {
        dropped_count: u64,
        requires_resync: bool,
    },
    StopConfirmed {
        stopped_at_epoch_ms: u64,
        preempted_lease: bool,
    },
    StopUnreachable {
        reason: String,
    },
    InlineError {
        message: String,
    },
}

/// Bounded non-blocking UI event queue with snapshot coalescing for egui rendering.
///
/// Mirrors `client_device_bridge::UiEventQueue` cross-platform so egui frames never
/// block on IPC/WSS/DB and rapid snapshot updates coalesce cleanly.
#[derive(Debug, Clone)]
pub struct DeviceUiEventQueue {
    capacity: usize,
    queue: VecDeque<DeviceUiEvent>,
    coalesced_snapshots: u64,
    requires_resync: bool,
}

impl Default for DeviceUiEventQueue {
    fn default() -> Self {
        Self::new(DEFAULT_DEVICE_UI_EVENT_QUEUE_CAPACITY)
    }
}

impl DeviceUiEventQueue {
    #[must_use]
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.max(4),
            queue: VecDeque::new(),
            coalesced_snapshots: 0,
            requires_resync: false,
        }
    }

    pub fn push(&mut self, event: DeviceUiEvent) {
        if let DeviceUiEvent::EventGap {
            requires_resync: true,
            ..
        } = &event
        {
            self.requires_resync = true;
        }
        // Coalesce consecutive or existing SnapshotUpdated entries so rapid bursts never lag UI.
        if matches!(event, DeviceUiEvent::SnapshotUpdated(_))
            && let Some(pos) = self
                .queue
                .iter()
                .rposition(|e| matches!(e, DeviceUiEvent::SnapshotUpdated(_)))
        {
            self.queue[pos] = event;
            self.coalesced_snapshots = self.coalesced_snapshots.saturating_add(1);
            return;
        }
        if self.queue.len() >= self.capacity {
            let _ = self.queue.pop_front();
            self.requires_resync = true;
        }
        self.queue.push_back(event);
    }

    pub fn drain_for_frame(&mut self, max_batch: usize) -> Vec<DeviceUiEvent> {
        let count = self.queue.len().min(max_batch.max(1));
        self.queue.drain(..count).collect()
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.queue.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.queue.is_empty()
    }

    #[must_use]
    pub const fn coalesced_snapshots(&self) -> u64 {
        self.coalesced_snapshots
    }

    #[must_use]
    pub const fn requires_resync(&self) -> bool {
        self.requires_resync
    }

    pub fn clear_resync_flag(&mut self) {
        self.requires_resync = false;
    }
}

/// Active sub-tab inside `CenterView::Device`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum DeviceSubTab {
    #[default]
    Status,
    Permissions,
    NativeExec,
    Journal,
    Lifecycle,
    RemotePcs,
}

/// Confirmation dialog pending for destructive local operations (`unpair` / `revoke`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DestructiveConfirmKind {
    Unpair,
    Revoke,
}

/// Draft inputs for the cross-platform Server-Mediated Remote Windows PC panel.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RemotePcFormDrafts {
    pub pair_display_name: String,
    pub pair_origin: String,
    pub approve_pairing_id: String,
    pub approve_verification_code: String,
    pub task_capability_kind: String,
    pub task_goal: String,
    pub consent_capability_kind: String,
    pub consent_target_scope_json: String,
}

/// Projected view-model for server-mediated Remote Windows PC management (`/v1/devices/*`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RemoteDevicesViewModel {
    pub execution_path: RemoteDeviceExecutionPath,
    pub loading: bool,
    pub error: Option<String>,
    pub capabilities: Option<RemoteDeviceCapabilities>,
    pub devices: Vec<RemoteDeviceSummary>,
    pub online_count: usize,
    pub paused_count: usize,
    pub stopped_or_revoked_count: usize,
    pub selected_device_id: Option<String>,
    pub selected_consents: Vec<RemoteDeviceConsent>,
    pub selected_dispatches: Vec<RemoteDeviceDispatch>,
    pub selected_unknown_count: usize,
    pub active_pairing: Option<RemoteDevicePairingSession>,
    pub receipts: Vec<RemoteDeviceOperationReceipt>,
    pub last_refreshed_at_ms: Option<u64>,
}

impl RemoteDevicesViewModel {
    #[must_use]
    pub fn from_core(state: &RemoteDevicesState) -> Self {
        let mut online_count = 0usize;
        let mut paused_count = 0usize;
        let mut stopped_or_revoked_count = 0usize;
        for d in &state.devices {
            match d.status() {
                RemoteDeviceStatus::Online => online_count += 1,
                RemoteDeviceStatus::Paused => paused_count += 1,
                RemoteDeviceStatus::EmergencyStopped | RemoteDeviceStatus::Revoked => {
                    stopped_or_revoked_count += 1;
                }
                RemoteDeviceStatus::Offline => {}
            }
        }
        let (selected_consents, selected_dispatches, selected_unknown_count) =
            if let Some(detail) = &state.selected_detail {
                (
                    detail.consents.clone(),
                    detail.dispatches.clone(),
                    detail.unknown_count,
                )
            } else {
                (Vec::new(), Vec::new(), 0)
            };

        Self {
            execution_path: state.execution_path,
            loading: state.loading,
            error: state.error.clone(),
            capabilities: state.capabilities.clone(),
            devices: state.devices.clone(),
            online_count,
            paused_count,
            stopped_or_revoked_count,
            selected_device_id: state.selected_device_id.clone(),
            selected_consents,
            selected_dispatches,
            selected_unknown_count,
            active_pairing: state.active_pairing.clone(),
            receipts: state.receipts.values().cloned().collect(),
            last_refreshed_at_ms: state.last_refreshed_at_ms,
        }
    }
}

/// Complete typed action enum emitted by the Device panel.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DevicePanelAction {
    // --- Navigation / Sub-tabs (ui_01, ui_02, ui_03 + extended) ---
    SelectSubTab(DeviceSubTab),
    // --- Local Windows Device Agent Actions (100% legacy Tauri parity) ---
    OpenSession,
    RefreshSnapshot,
    StartPairing {
        gateway_url: String,
        account_scope: String,
    },
    CompletePairing {
        pairing_id: String,
        confirmation_code: String,
    },
    ConnectGateway,
    DisconnectGateway,
    UnpairDevice,
    PauseLocal,
    ResumeLocal,
    EmergencyStopLocal {
        reason: String,
    },
    RevokeDevice {
        reason: String,
    },
    ConfigureConnection {
        server_wss_endpoint: String,
        ca_pin_sha256: Option<String>,
        auto_reconnect: bool,
    },
    ConfigureLocalPolicy {
        workspaces: Vec<String>,
        desktop_apps: Vec<String>,
        browser_origins: Vec<String>,
        allow_screen_capture_opt_in: bool,
        allow_desktop_input_opt_in: bool,
    },
    ConfigureNativeExec {
        enabled: bool,
        workspace_root: String,
        cache_enabled: bool,
        cache_max_entries: usize,
        cache_max_bytes_mb: u32,
        watch_filesystem: bool,
    },
    ReconcileUnknown {
        op_id: String,
        confirmed_applied: bool,
    },
    ConfigureLifecycle {
        mode: DesktopAgentLaunchMode,
        keep_in_tray_on_close: bool,
        autostart_on_login: bool,
    },
    // --- Server-Mediated Remote Windows PC Actions (All platforms: /v1/devices/*) ---
    RemoteRefreshDevices,
    RemoteSelectDevice {
        device_id: String,
    },
    RemoteStartPairing {
        display_name: String,
        origin: String,
    },
    RemoteApprovePairing {
        pairing_id: String,
        verification_code: String,
    },
    RemoteControlDevice {
        device_id: String,
        control: RemoteDeviceControlAction,
    },
    RemoteUpdateConsent {
        device_id: String,
        capability_kind: String,
        granted: bool,
        target_scope_json: String,
    },
    RemoteSubmitTask {
        request: RemoteDeviceActionRequest,
    },
}

impl DevicePanelAction {
    /// Returns `true` if this action targets the local Windows Device Agent IPC.
    #[must_use]
    pub const fn is_local_agent_action(&self) -> bool {
        matches!(
            self,
            Self::OpenSession
                | Self::RefreshSnapshot
                | Self::StartPairing { .. }
                | Self::CompletePairing { .. }
                | Self::ConnectGateway
                | Self::DisconnectGateway
                | Self::UnpairDevice
                | Self::PauseLocal
                | Self::ResumeLocal
                | Self::EmergencyStopLocal { .. }
                | Self::RevokeDevice { .. }
                | Self::ConfigureConnection { .. }
                | Self::ConfigureLocalPolicy { .. }
                | Self::ConfigureNativeExec { .. }
                | Self::ReconcileUnknown { .. }
                | Self::ConfigureLifecycle { .. }
        )
    }

    /// Returns `true` if this action is blocked during an Account/Origin mismatch.
    /// Emergency Stop is NEVER blocked so safety stop remains unconditionally available.
    #[must_use]
    pub const fn is_blocked_by_account_origin_mismatch(&self) -> bool {
        self.is_local_agent_action() && !matches!(self, Self::EmergencyStopLocal { .. })
    }
}

/// Parity mapping record linking every legacy Tauri UI control (`ui_01`..`ui_18`)
/// to its egui surface and action.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LegacyControlParityEntry {
    pub legacy_id: &'static str,
    pub legacy_entry: &'static str,
    pub egui_surface: &'static str,
    pub action_kind: &'static str,
    pub retired_mock: bool,
}

/// Complete 18-control parity ledger matching `docs/08-interfaces/unified-client-progress/legacy-feature-ledger.json`.
pub const LEGACY_CONTROL_PARITY_TABLE: &[LegacyControlParityEntry] = &[
    LegacyControlParityEntry {
        legacy_id: "ui_01",
        legacy_entry: "nav_device_status (.nav[0])",
        egui_surface: "DeviceSubTab::Status",
        action_kind: "SelectSubTab(Status)",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_02",
        legacy_entry: "nav_permissions_windows (.nav[1])",
        egui_surface: "DeviceSubTab::Permissions",
        action_kind: "SelectSubTab(Permissions)",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_03",
        legacy_entry: "nav_journal_history (.nav[2])",
        egui_surface: "DeviceSubTab::Journal",
        action_kind: "SelectSubTab(Journal)",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_04",
        legacy_entry: "button#pair",
        egui_surface: "Pairing Wizard (Start/Complete)",
        action_kind: "StartPairing / CompletePairing",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_05",
        legacy_entry: "button#perform",
        egui_surface: "Retired (superseded by server-approved RemoteSubmitTask / WSS DISPATCH)",
        action_kind: "RETIRED",
        retired_mock: true,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_06",
        legacy_entry: "button#pause",
        egui_surface: "Local Control Bar -> Pause",
        action_kind: "PauseLocal",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_07",
        legacy_entry: "button#resume",
        egui_surface: "Local Control Bar -> Resume",
        action_kind: "ResumeLocal",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_08",
        legacy_entry: "button#disconnect",
        egui_surface: "Connection Panel -> Disconnect",
        action_kind: "DisconnectGateway",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_09",
        legacy_entry: "button#unpair",
        egui_surface: "Danger Zone -> Unpair (Confirmation Modal)",
        action_kind: "UnpairDevice",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_10",
        legacy_entry: "button#stop",
        egui_surface: "Trusted Shell Bar + Local Control Bar -> Emergency Stop",
        action_kind: "EmergencyStopLocal",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_11",
        legacy_entry: "button#revoke",
        egui_surface: "Danger Zone -> Revoke (Confirmation Modal)",
        action_kind: "RevokeDevice",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_12",
        legacy_entry: "input#cfg-endpoint",
        egui_surface: "Connection Panel -> Server WSS Endpoint",
        action_kind: "ConfigureConnection",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_13",
        legacy_entry: "input#cfg-pin",
        egui_surface: "Connection Panel -> TLS CA Pin SHA-256",
        action_kind: "ConfigureConnection",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_14",
        legacy_entry: "button#save-conn",
        egui_surface: "Connection Panel -> Save Connection",
        action_kind: "ConfigureConnection",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_15",
        legacy_entry: "input#cfg-apps",
        egui_surface: "Permissions Panel -> Allowed Desktop Apps",
        action_kind: "ConfigureLocalPolicy",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_16",
        legacy_entry: "input#cfg-origins",
        egui_surface: "Permissions Panel -> Allowed Browser Origins",
        action_kind: "ConfigureLocalPolicy",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_17",
        legacy_entry: "button#save-policy",
        egui_surface: "Permissions Panel -> Save Policy",
        action_kind: "ConfigureLocalPolicy",
        retired_mock: false,
    },
    LegacyControlParityEntry {
        legacy_id: "ui_18",
        legacy_entry: "dynamic_confirm_unknown_button",
        egui_surface: "Journal Panel -> Confirm Applied / Confirm Not Applied",
        action_kind: "ReconcileUnknown",
        retired_mock: false,
    },
];

/// Complete Device panel state owned by `DesktopAppState`.
pub struct DevicePanelState {
    pub locale: UiLocale,
    pub active_tab: DeviceSubTab,
    // --- Default-off local agent lifecycle ---
    pub launch_mode: DesktopAgentLaunchMode,
    pub agent_enabled: bool,
    pub keep_in_tray_on_close: bool,
    pub autostart_on_login: bool,
    pub ipc_connected: bool,
    pub agent_spawn_attempted: bool,
    pub ipc_connect_attempted: bool,
    // --- Local device status & fail-closed emergency stop ---
    pub local_status: LocalDeviceStatusBadge,
    pub local_device_id: Option<String>,
    pub local_stop_status: LocalStopStatus,
    pub advertised_capabilities: Vec<String>,
    pub control_persisted: bool,
    // --- Account / origin mismatch guard ---
    pub account_binding: AccountOriginBinding,
    // --- Draft editors ---
    pub connection_draft: LocalConnectionDraft,
    pub pairing_draft: LocalPairingDraft,
    pub policy_draft: LocalPolicyDraft,
    pub native_exec_draft: NativeExecDraft,
    pub remote_drafts: RemotePcFormDrafts,
    // --- Audit log & in-flight / UNKNOWN operations ---
    pub audit_log: Vec<AuditLogEntryView>,
    pub in_flight_ops: Vec<InFlightOperationView>,
    // --- Non-blocking bounded event queue ---
    pub event_queue: DeviceUiEventQueue,
    // --- Confirmation modal & inline feedback ---
    pub pending_destructive_confirm: Option<DestructiveConfirmKind>,
    pub inline_status_message: Option<String>,
    pub inline_error_message: Option<String>,
    pub dispatched_local_actions: Vec<DevicePanelAction>,
    // --- Windows-only Trusted Shell authority (sealed, never exposed to extensions) ---
    #[cfg(target_os = "windows")]
    trusted_shell_authority: client_device_bridge::TrustedShellAuthority,
}

impl Default for DevicePanelState {
    fn default() -> Self {
        let default_tab = if cfg!(target_os = "windows") {
            DeviceSubTab::Status
        } else {
            DeviceSubTab::RemotePcs
        };
        Self {
            locale: UiLocale::En,
            active_tab: default_tab,
            launch_mode: DesktopAgentLaunchMode::UiOnly,
            agent_enabled: false,
            keep_in_tray_on_close: false,
            autostart_on_login: false,
            ipc_connected: false,
            agent_spawn_attempted: false,
            ipc_connect_attempted: false,
            local_status: LocalDeviceStatusBadge::Offline,
            local_device_id: None,
            local_stop_status: LocalStopStatus::Idle,
            advertised_capabilities: Vec::new(),
            control_persisted: false,
            account_binding: AccountOriginBinding::default(),
            connection_draft: LocalConnectionDraft::default(),
            pairing_draft: LocalPairingDraft::default(),
            policy_draft: LocalPolicyDraft::default(),
            native_exec_draft: NativeExecDraft::default(),
            remote_drafts: RemotePcFormDrafts {
                task_capability_kind: ALLOWED_REMOTE_DEVICE_CAPABILITIES
                    .first()
                    .copied()
                    .unwrap_or("desktop_enumerate")
                    .to_string(),
                consent_capability_kind: ALLOWED_REMOTE_DEVICE_CAPABILITIES
                    .first()
                    .copied()
                    .unwrap_or("desktop_enumerate")
                    .to_string(),
                consent_target_scope_json: "{}".to_string(),
                ..Default::default()
            },
            audit_log: Vec::new(),
            in_flight_ops: Vec::new(),
            event_queue: DeviceUiEventQueue::default(),
            pending_destructive_confirm: None,
            inline_status_message: None,
            inline_error_message: None,
            dispatched_local_actions: Vec::new(),
            #[cfg(target_os = "windows")]
            trusted_shell_authority: client_device_bridge::TrustedShellAuthority::new_for_ui_shell(
                1,
            ),
        }
    }
}

impl DevicePanelState {
    /// Returns `true` when the local Windows Device Agent is running in default-off `UiOnly` mode.
    #[must_use]
    pub const fn is_ui_only(&self) -> bool {
        matches!(self.launch_mode, DesktopAgentLaunchMode::UiOnly) && !self.agent_enabled
    }

    /// Returns the active Account/Origin mismatch, if any.
    #[must_use]
    pub fn account_origin_mismatch(&self) -> Option<AccountOriginMismatch> {
        self.account_binding.check_mismatch()
    }

    /// Returns the number of unresolved UNKNOWN operations blocking Resume.
    #[must_use]
    pub fn unresolved_unknown_count(&self) -> usize {
        self.in_flight_ops
            .iter()
            .filter(|op| op.state == OperationExecutionState::Unknown)
            .count()
    }

    /// Updates UI account & server origin from the signed-in Desktop session.
    pub fn sync_ui_identity(&mut self, account_id: Option<String>, server_origin: Option<String>) {
        self.account_binding.ui_account_id = account_id;
        self.account_binding.ui_server_origin = server_origin;
    }

    /// Clears sensitive drafts and identity binding on logout or auth failure.
    pub fn purge_on_logout(&mut self) {
        self.account_binding.ui_account_id = None;
        self.account_binding.ui_server_origin = None;
        self.pairing_draft.confirmation_code.clear();
        self.pairing_draft.active_challenge_code = None;
        self.remote_drafts.approve_verification_code.clear();
        self.pending_destructive_confirm = None;
    }

    /// Enqueues an incoming event onto the non-blocking bounded queue.
    pub fn push_ui_event(&mut self, event: DeviceUiEvent) {
        self.event_queue.push(event);
    }

    /// Drains up to `max_batch` queued events on the egui render thread without blocking,
    /// coalescing snapshots and requesting a repaint when state changes.
    pub fn drain_ui_events(&mut self, ctx: &egui::Context, max_batch: usize) -> usize {
        let events = self.event_queue.drain_for_frame(max_batch);
        let count = events.len();
        for ev in events {
            match ev {
                DeviceUiEvent::SnapshotUpdated(snap) => {
                    self.local_status = snap.status;
                    self.local_device_id = snap.device_id;
                    self.account_binding.agent_registered_owner = snap.owner_account;
                    self.account_binding.agent_registered_origin = snap.registered_origin;
                    self.advertised_capabilities = snap.advertised_capabilities;
                    self.control_persisted = snap.control_persisted;
                    self.event_queue.clear_resync_flag();
                }
                DeviceUiEvent::AuditLogAppended(entry) => {
                    self.audit_log.insert(0, entry);
                    if self.audit_log.len() > 200 {
                        self.audit_log.truncate(200);
                    }
                }
                DeviceUiEvent::OperationUpdated(op) => {
                    if let Some(existing) =
                        self.in_flight_ops.iter_mut().find(|o| o.op_id == op.op_id)
                    {
                        *existing = op;
                    } else {
                        self.in_flight_ops.insert(0, op);
                    }
                }
                DeviceUiEvent::EventGap {
                    dropped_count,
                    requires_resync,
                } => {
                    if requires_resync {
                        self.local_status = LocalDeviceStatusBadge::Stale;
                    }
                    self.inline_status_message = Some(format!(
                        "Device event gap detected (dropped={dropped_count}); snapshot resync required."
                    ));
                }
                DeviceUiEvent::StopConfirmed {
                    stopped_at_epoch_ms,
                    preempted_lease,
                } => {
                    self.apply_confirmed_local_stop(stopped_at_epoch_ms, preempted_lease);
                }
                DeviceUiEvent::StopUnreachable { reason } => {
                    self.local_stop_status = LocalStopStatus::Unreachable { reason };
                }
                DeviceUiEvent::InlineError { message } => {
                    self.inline_error_message = Some(message);
                }
            }
        }
        if count > 0 {
            ctx.request_repaint();
        }
        count
    }

    /// Executes the fail-closed Trusted Shell Emergency Stop.
    ///
    /// - In `UiOnly` mode with no active IPC: returns `LocalStopStatus::OfflineNotRunning`.
    /// - On Windows, mints a sealed `TrustedShellToken` from `TrustedShellAuthority` and
    ///   dispatches to the local device bridge.
    /// - If IPC is unreachable or not connected: sets `LocalStopStatus::Unreachable { reason }`
    ///   and NEVER displays "Stopped".
    pub fn trigger_trusted_shell_local_stop(&mut self, reason: &str) -> LocalStopStatus {
        if self.launch_mode == DesktopAgentLaunchMode::UiOnly && !self.ipc_connected {
            self.local_stop_status = LocalStopStatus::OfflineNotRunning;
            self.inline_status_message = self.local_stop_status.banner_text(self.locale);
            return self.local_stop_status.clone();
        }

        #[cfg(target_os = "windows")]
        {
            // Mint a sealed TrustedShellToken from the Trusted Shell Authority.
            let _token = self.trusted_shell_authority.mint_token();
            let _cmd = client_device_bridge::PrivilegedCommand::EmergencyStop {
                reason: reason.to_string(),
            };
            if !self.ipc_connected {
                let outcome = client_device_bridge::StopOutcome::Unreachable {
                    reason: "local Windows Named Pipe IPC is not connected".to_string(),
                };
                self.apply_windows_stop_outcome(outcome);
                return self.local_stop_status.clone();
            }
            // When connected via IPC worker, fail closed until explicit IPC acknowledgement arrives.
            let outcome = client_device_bridge::StopOutcome::Unreachable {
                reason: "awaiting explicit IPC stop acknowledgement (unconfirmed)".to_string(),
            };
            self.apply_windows_stop_outcome(outcome);
            self.local_stop_status.clone()
        }

        #[cfg(not(target_os = "windows"))]
        {
            let _ = reason;
            self.local_stop_status = LocalStopStatus::Unreachable {
                reason: if !self.ipc_connected {
                    "local device IPC is unreachable".to_string()
                } else {
                    "local device IPC did not acknowledge stop".to_string()
                },
            };
            self.inline_error_message = self.local_stop_status.banner_text(self.locale);
            self.local_stop_status.clone()
        }
    }

    #[cfg(target_os = "windows")]
    fn apply_windows_stop_outcome(&mut self, outcome: client_device_bridge::StopOutcome) {
        match outcome {
            client_device_bridge::StopOutcome::Stopped {
                stopped_at_epoch_ms,
                preempted_lease,
            } => {
                self.apply_confirmed_local_stop(stopped_at_epoch_ms, preempted_lease);
            }
            client_device_bridge::StopOutcome::OfflineNotRunning => {
                self.local_stop_status = LocalStopStatus::OfflineNotRunning;
                self.inline_status_message = self.local_stop_status.banner_text(self.locale);
            }
            client_device_bridge::StopOutcome::Unreachable { reason } => {
                self.local_stop_status = LocalStopStatus::Unreachable { reason };
                self.inline_error_message = self.local_stop_status.banner_text(self.locale);
            }
        }
    }

    /// Marks the local device as `Stopped` ONLY after explicit IPC acknowledgement.
    pub fn apply_confirmed_local_stop(&mut self, stopped_at_epoch_ms: u64, preempted_lease: bool) {
        self.local_stop_status = LocalStopStatus::Stopped {
            stopped_at_epoch_ms,
            preempted_lease,
        };
        self.local_status = LocalDeviceStatusBadge::Stopped;
        self.inline_error_message = None;
        self.inline_status_message = self.local_stop_status.banner_text(self.locale);
    }

    /// Applies a local `DevicePanelAction` with all security gates enforced:
    /// 1. Account/Origin mismatch blocks all local mutating actions (except Emergency Stop).
    /// 2. `UiOnly` mode blocks local IPC commands until user explicitly opts into `Unified`/`Headless`.
    /// 3. Resume is blocked when unresolved UNKNOWN operations exist or device is Stopped/Revoked.
    pub fn apply_local_action(&mut self, action: DevicePanelAction) -> Result<(), String> {
        if let DevicePanelAction::SelectSubTab(tab) = action {
            self.active_tab = tab;
            return Ok(());
        }

        if let DevicePanelAction::EmergencyStopLocal { ref reason } = action {
            let outcome = self.trigger_trusted_shell_local_stop(reason);
            self.dispatched_local_actions.push(action);
            return match outcome {
                LocalStopStatus::Unreachable { reason } => Err(format!(
                    "{}: {reason}",
                    self.locale
                        .text(UNREACHABLE_STOP_WARNING_EN, UNREACHABLE_STOP_WARNING_JA)
                )),
                _ => Ok(()),
            };
        }

        if action.is_blocked_by_account_origin_mismatch()
            && let Some(mismatch) = self.account_origin_mismatch()
        {
            let msg = mismatch.describe(self.locale);
            self.inline_error_message = Some(msg.clone());
            return Err(msg);
        }

        if let DevicePanelAction::ConfigureLifecycle {
            mode,
            keep_in_tray_on_close,
            autostart_on_login,
        } = action.clone()
        {
            self.launch_mode = mode;
            self.agent_enabled = mode.should_spawn_local_agent();
            self.keep_in_tray_on_close = keep_in_tray_on_close;
            self.autostart_on_login = autostart_on_login;
            if !self.agent_enabled {
                self.ipc_connected = false;
                self.local_status = LocalDeviceStatusBadge::Offline;
            }
            self.inline_error_message = None;
            self.inline_status_message = Some(format!(
                "Lifecycle updated: {} (tray={}, autostart={})",
                mode.label(self.locale),
                keep_in_tray_on_close,
                autostart_on_login
            ));
            self.dispatched_local_actions.push(action);
            return Ok(());
        }

        // Enforce default-off UiOnly guard for all local IPC actions.
        if action.is_local_agent_action() && !self.launch_mode.should_connect_ipc() {
            let msg = self
                .locale
                .text(
                    "Local Device Agent is disabled (UiOnly mode). Switch lifecycle to Unified or Headless first.",
                    "ローカルデバイスエージェントは無効（UiOnlyモード）です。先に統合またはヘッドレスモードへ切り替えてください。",
                )
                .to_string();
            self.inline_error_message = Some(msg.clone());
            return Err(msg);
        }

        match &action {
            DevicePanelAction::ResumeLocal => {
                if matches!(
                    self.local_status,
                    LocalDeviceStatusBadge::Stopped | LocalDeviceStatusBadge::Revoked
                ) {
                    let msg = "LOCAL_STOP_OR_REVOKED: Cannot resume a stopped or revoked device."
                        .to_string();
                    self.inline_error_message = Some(msg.clone());
                    return Err(msg);
                }
                if self.unresolved_unknown_count() > 0 {
                    let msg = "UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION: Resolve all UNKNOWN operations before resuming."
                        .to_string();
                    self.inline_error_message = Some(msg.clone());
                    return Err(msg);
                }
                self.local_status = LocalDeviceStatusBadge::Online;
                self.inline_error_message = None;
                self.inline_status_message = Some("Resume requested.".to_string());
            }
            DevicePanelAction::PauseLocal => {
                self.local_status = LocalDeviceStatusBadge::Paused;
                self.inline_error_message = None;
                self.inline_status_message = Some("Pause requested.".to_string());
            }
            DevicePanelAction::DisconnectGateway => {
                self.local_status = LocalDeviceStatusBadge::Offline;
                self.inline_error_message = None;
                self.inline_status_message = Some("Gateway disconnected.".to_string());
            }
            DevicePanelAction::UnpairDevice => {
                self.local_status = LocalDeviceStatusBadge::Unpaired;
                self.local_device_id = None;
                self.connection_draft.server_wss_endpoint.clear();
                self.connection_draft.ca_pin_sha256.clear();
                self.pending_destructive_confirm = None;
                self.inline_error_message = None;
                self.inline_status_message =
                    Some("Device unpair requested (enrollment + DPAPI key cleanup).".to_string());
            }
            DevicePanelAction::RevokeDevice { .. } => {
                self.local_status = LocalDeviceStatusBadge::Revoked;
                self.pending_destructive_confirm = None;
                self.inline_error_message = None;
                self.inline_status_message =
                    Some("Device revoke requested (monotonic revocation latched).".to_string());
            }
            DevicePanelAction::ReconcileUnknown {
                op_id,
                confirmed_applied,
            } => {
                if let Some(op) = self.in_flight_ops.iter_mut().find(|o| &o.op_id == op_id) {
                    op.state = if *confirmed_applied {
                        OperationExecutionState::Completed
                    } else {
                        OperationExecutionState::Failed
                    };
                    self.inline_error_message = None;
                    self.inline_status_message = Some(format!(
                        "Reconciled UNKNOWN op '{op_id}' as {}.",
                        if *confirmed_applied {
                            "Applied (Completed)"
                        } else {
                            "Not Applied (Failed)"
                        }
                    ));
                } else {
                    let msg = format!("Operation '{op_id}' not found for reconciliation.");
                    self.inline_error_message = Some(msg.clone());
                    return Err(msg);
                }
            }
            DevicePanelAction::ConfigureConnection {
                server_wss_endpoint,
                ca_pin_sha256,
                ..
            } => {
                if !server_wss_endpoint.starts_with("wss://") {
                    let msg = "Endpoint must start with wss://".to_string();
                    self.connection_draft.validation_error = Some(msg.clone());
                    self.inline_error_message = Some(msg.clone());
                    return Err(msg);
                }
                if let Some(pin) = ca_pin_sha256
                    && (pin.len() != 64 || !pin.chars().all(|c| c.is_ascii_hexdigit()))
                {
                    let msg = "ca_pin_sha256 must be 64 hex chars".to_string();
                    self.connection_draft.validation_error = Some(msg.clone());
                    self.inline_error_message = Some(msg.clone());
                    return Err(msg);
                }
                self.connection_draft.validation_error = None;
                self.inline_error_message = None;
                self.inline_status_message =
                    Some("Connection configuration queued for persistence.".to_string());
            }
            DevicePanelAction::OpenSession => {
                self.ipc_connect_attempted = true;
                self.inline_error_message = None;
                self.inline_status_message =
                    Some("Local IPC session handshake requested.".to_string());
            }
            DevicePanelAction::RefreshSnapshot
            | DevicePanelAction::StartPairing { .. }
            | DevicePanelAction::CompletePairing { .. }
            | DevicePanelAction::ConnectGateway
            | DevicePanelAction::ConfigureLocalPolicy { .. }
            | DevicePanelAction::ConfigureNativeExec { .. } => {
                self.inline_error_message = None;
                self.inline_status_message = Some("Local device command queued.".to_string());
            }
            _ => {}
        }

        self.dispatched_local_actions.push(action);
        Ok(())
    }
}

/// Render telemetry returned by `render_device_panel`.
#[derive(Debug, Clone, Default)]
pub struct DevicePanelTelemetry {
    pub actions: Vec<DevicePanelAction>,
    pub local_controls_rendered: bool,
    pub remote_panel_rendered: bool,
    pub mismatch_banner_rendered: bool,
    pub unreachable_stop_warning_rendered: bool,
}

/// Renders the unified Device panel using the current platform's capability:
/// - On Windows (`cfg!(target_os = "windows")`): Local Windows Device Agent + Remote Cloud Windows PCs.
/// - On Linux/macOS (`!cfg!(target_os = "windows")`): ONLY Server-Mediated Remote Cloud Windows PCs
///   with zero local IPC/Agent controls.
pub fn render_device_panel(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    remote_state: &RemoteDevicesState,
    theme: &ThemeSnapshot,
    invariants: &ProtectedShellInvariants,
) -> DevicePanelTelemetry {
    render_device_panel_with_platform(
        ui,
        state,
        remote_state,
        theme,
        invariants,
        cfg!(target_os = "windows"),
    )
}

/// Platform-parameterized renderer allowing cross-platform tests to verify both the
/// non-Windows (remote-only, zero local IPC) surface and the full Windows local agent UI.
pub fn render_device_panel_with_platform(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    remote_state: &RemoteDevicesState,
    theme: &ThemeSnapshot,
    invariants: &ProtectedShellInvariants,
    local_agent_supported: bool,
) -> DevicePanelTelemetry {
    let mut telemetry = DevicePanelTelemetry::default();
    let pal = &theme.palette;
    let locale = state.locale;

    // Header + JA/EN locale toggle
    ui.horizontal_wrapped(|ui| {
        ui.label(
            RichText::new(locale.text("Device Management", "デバイス管理"))
                .strong()
                .size(16.0)
                .color(to_color32(pal.text)),
        );
        ui.separator();
        if ui
            .selectable_label(state.locale == UiLocale::En, "EN")
            .clicked()
        {
            state.locale = UiLocale::En;
        }
        if ui
            .selectable_label(state.locale == UiLocale::Ja, "日本語")
            .clicked()
        {
            state.locale = UiLocale::Ja;
        }
    });
    ui.add_space(6.0);

    if !local_agent_supported {
        // Non-Windows platforms: strictly server-mediated remote Windows PC management only.
        // Zero local IPC or local Windows Device Agent controls are rendered.
        Frame::new()
            .fill(to_color32(pal.elevated))
            .stroke(Stroke::new(1.0, to_color32(pal.border)))
            .corner_radius(CornerRadius::same(6))
            .inner_margin(Margin::symmetric(10, 6))
            .show(ui, |ui| {
                ui.label(
                    RichText::new(locale.text(
                        "Remote Cloud Windows PC Management (Server-Mediated /v1/devices/* — no local IPC on this OS)",
                        "リモート Windows PC 管理（サーバー経由 /v1/devices/* — このOSではローカルIPCを使用しません）",
                    ))
                    .size(12.0)
                    .strong()
                    .color(to_color32(pal.info)),
                );
            });
        ui.add_space(6.0);
        render_remote_windows_pcs_section(ui, state, remote_state, theme, &mut telemetry);
        return telemetry;
    }

    // --- Windows Local Device Agent + Remote Cloud Windows PCs ---
    telemetry.local_controls_rendered = true;

    // Fail-closed Unreachable Stop warning banner if active
    if let LocalStopStatus::Unreachable { reason } = &state.local_stop_status {
        telemetry.unreachable_stop_warning_rendered = true;
        render_protected_alert_banner(
            ui,
            invariants,
            &format!(
                "{}: {reason}",
                locale.text(UNREACHABLE_STOP_WARNING_EN, UNREACHABLE_STOP_WARNING_JA)
            ),
        );
        ui.add_space(4.0);
    }

    // Account / Origin mismatch banner blocking local device actions
    let mismatch = state.account_origin_mismatch();
    if let Some(ref m) = mismatch {
        telemetry.mismatch_banner_rendered = true;
        render_protected_alert_banner(ui, invariants, &m.describe(locale));
        ui.add_space(4.0);
    }

    // Sub-tab bar (maps ui_01, ui_02, ui_03 + Native Exec + Lifecycle + Remote PCs)
    ui.horizontal_wrapped(|ui| {
        for (tab, en, ja) in [
            (DeviceSubTab::Status, "Status & Pairing", "状態・ペアリング"),
            (
                DeviceSubTab::Permissions,
                "Permissions & Policy",
                "権限・ポリシー",
            ),
            (
                DeviceSubTab::NativeExec,
                "Native Exec & Cache",
                "Native Exec・キャッシュ",
            ),
            (
                DeviceSubTab::Journal,
                "Audit & Operations",
                "監査ログ・操作履歴",
            ),
            (DeviceSubTab::Lifecycle, "Lifecycle Mode", "起動モード"),
            (
                DeviceSubTab::RemotePcs,
                "Remote Windows PCs",
                "リモートPC管理",
            ),
        ] {
            let label = locale.text(en, ja);
            let resp = ui.selectable_label(state.active_tab == tab, label);
            attach_accesskit_label(&resp, egui::Role::Button, true, label);
            if resp.clicked() {
                state.active_tab = tab;
                telemetry.actions.push(DevicePanelAction::SelectSubTab(tab));
            }
        }
    });
    ui.separator();

    if let Some(err) = &state.inline_error_message {
        ui.label(
            RichText::new(err)
                .size(12.0)
                .strong()
                .color(Color32::from_rgb(220, 72, 72)),
        );
    } else if let Some(msg) = &state.inline_status_message {
        ui.label(RichText::new(msg).size(12.0).color(to_color32(pal.muted)));
    }

    let local_blocked = mismatch.is_some() || !state.launch_mode.should_connect_ipc();

    ScrollArea::vertical()
        .id_salt("device_panel_scroll")
        .show(ui, |ui| match state.active_tab {
            DeviceSubTab::Status => {
                render_local_status_and_pairing_tab(
                    ui,
                    state,
                    theme,
                    local_blocked,
                    &mut telemetry,
                );
            }
            DeviceSubTab::Permissions => {
                render_local_permissions_tab(ui, state, theme, local_blocked, &mut telemetry);
            }
            DeviceSubTab::NativeExec => {
                render_native_exec_tab(ui, state, theme, local_blocked, &mut telemetry);
            }
            DeviceSubTab::Journal => {
                render_journal_and_ops_tab(ui, state, theme, local_blocked, &mut telemetry);
            }
            DeviceSubTab::Lifecycle => {
                render_lifecycle_tab(ui, state, theme, mismatch.is_some(), &mut telemetry);
            }
            DeviceSubTab::RemotePcs => {
                render_remote_windows_pcs_section(ui, state, remote_state, theme, &mut telemetry);
            }
        });

    // Destructive confirmation modal (Unpair / Revoke)
    if let Some(kind) = state.pending_destructive_confirm {
        let (title, body) = match kind {
            DestructiveConfirmKind::Unpair => (
                locale.text("Confirm Local Device Unpair", "ローカルデバイスのペアリング解除確認"),
                locale.text(
                    "Unpairing disconnects the gateway and deletes local enrollment and DPAPI key material.",
                    "ペアリングを解除するとゲートウェイ接続を終了し、ローカル登録情報とDPAPI鍵を削除します。",
                ),
            ),
            DestructiveConfirmKind::Revoke => (
                locale.text("Danger Zone: Confirm Device Revoke", "危険操作: デバイス失効確認"),
                locale.text(
                    "Revoking permanently latches local revocation, shuts down WSS, and deletes enrollment + DPAPI keys.",
                    "失効するとローカル失効が永続化され、WSSが停止し、登録情報とDPAPI鍵が削除されます。",
                ),
            ),
        };
        egui::Window::new(title)
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::Vec2::ZERO)
            .show(ui.ctx(), |ui| {
                ui.label(body);
                ui.add_space(8.0);
                ui.horizontal(|ui| {
                    if ui.button(locale.text("Confirm", "実行する")).clicked() {
                        match kind {
                            DestructiveConfirmKind::Unpair => {
                                telemetry.actions.push(DevicePanelAction::UnpairDevice);
                            }
                            DestructiveConfirmKind::Revoke => {
                                telemetry.actions.push(DevicePanelAction::RevokeDevice {
                                    reason: "user_confirmed_revoke_in_device_panel".to_string(),
                                });
                            }
                        }
                        state.pending_destructive_confirm = None;
                    }
                    if ui.button(locale.text("Cancel", "キャンセル")).clicked() {
                        state.pending_destructive_confirm = None;
                    }
                });
            });
    }

    telemetry
}

fn render_protected_alert_banner(
    ui: &mut egui::Ui,
    invariants: &ProtectedShellInvariants,
    text: &str,
) {
    let pal = invariants.palette;
    Frame::new()
        .fill(to_color32(pal.stop_bg))
        .stroke(Stroke::new(2.0, to_color32(pal.focus_ring)))
        .corner_radius(CornerRadius::same(6))
        .inner_margin(Margin::symmetric(10, 6))
        .show(ui, |ui| {
            ui.label(
                RichText::new(text)
                    .strong()
                    .size(invariants.min_protected_button_font_size_px.max(12.0))
                    .color(to_color32(pal.stop_fg)),
            );
        });
}

fn render_local_status_and_pairing_tab(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    theme: &ThemeSnapshot,
    local_blocked: bool,
    telemetry: &mut DevicePanelTelemetry,
) {
    let pal = &theme.palette;
    let locale = state.locale;

    // Status badge + capabilities
    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(
                    RichText::new(locale.text("Local Device Status:", "ローカルデバイス状態:"))
                        .strong(),
                );
                Frame::new()
                    .fill(state.local_status.badge_color())
                    .corner_radius(CornerRadius::same(4))
                    .inner_margin(Margin::symmetric(8, 2))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new(state.local_status.label(locale))
                                .strong()
                                .color(Color32::WHITE),
                        );
                    });
                ui.label(format!(
                    "{}: {}",
                    locale.text("Mode", "モード"),
                    state.launch_mode.label(locale)
                ));
            });

            if let Some(dev_id) = &state.local_device_id {
                ui.label(format!("Device ID: {dev_id}"));
            }
            if !state.advertised_capabilities.is_empty() {
                ui.label(format!(
                    "{}: {}",
                    locale.text("Capabilities", "有効な機能"),
                    state.advertised_capabilities.join(", ")
                ));
            }
            ui.add_space(6.0);

            // Control buttons: Pause, Resume, Connect, Disconnect, Stop, Unpair, Revoke
            ui.horizontal_wrapped(|ui| {
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Refresh Snapshot", "状態更新")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::RefreshSnapshot);
                }
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Connect Gateway", "ゲートウェイ接続")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::ConnectGateway);
                }
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Pause", "一時停止")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::PauseLocal);
                }
                let resume_allowed = !local_blocked && state.unresolved_unknown_count() == 0;
                if ui
                    .add_enabled(
                        resume_allowed,
                        egui::Button::new(locale.text("Resume", "再開")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::ResumeLocal);
                }
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Disconnect", "切断")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::DisconnectGateway);
                }
                // Emergency Stop is NEVER disabled by account mismatch or pause state
                if ui
                    .button(
                        RichText::new(locale.text("Emergency Stop", "緊急停止"))
                            .strong()
                            .color(Color32::from_rgb(235, 90, 90)),
                    )
                    .clicked()
                {
                    telemetry
                        .actions
                        .push(DevicePanelAction::EmergencyStopLocal {
                            reason: "device_panel_emergency_stop".to_string(),
                        });
                }
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Unpair", "ペアリング解除")),
                    )
                    .clicked()
                {
                    state.pending_destructive_confirm = Some(DestructiveConfirmKind::Unpair);
                }
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Revoke Device", "デバイス失効")),
                    )
                    .clicked()
                {
                    state.pending_destructive_confirm = Some(DestructiveConfirmKind::Revoke);
                }
            });
        });

    ui.add_space(8.0);

    // Connection settings (WSS endpoint + ca_pin_sha256)
    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.label(
                RichText::new(locale.text("Gateway Connection (WSS)", "ゲートウェイ接続 (WSS)"))
                    .strong(),
            );
            ui.horizontal(|ui| {
                ui.label(locale.text("Server WSS Endpoint:", "サーバーWSSエンドポイント:"));
                ui.add(
                    egui::TextEdit::singleline(&mut state.connection_draft.server_wss_endpoint)
                        .hint_text("wss://example.com/v1/device-gateway/ws")
                        .desired_width(340.0),
                );
            });
            ui.horizontal(|ui| {
                ui.label(locale.text("CA Pin SHA-256 (optional):", "CAピン SHA-256 (任意):"));
                ui.add(
                    egui::TextEdit::singleline(&mut state.connection_draft.ca_pin_sha256)
                        .hint_text("64-hex SHA-256")
                        .desired_width(340.0),
                );
            });
            ui.checkbox(
                &mut state.connection_draft.auto_reconnect,
                locale.text("Auto-reconnect gateway", "自動再接続を有効化"),
            );
            if let Some(err) = &state.connection_draft.validation_error {
                ui.label(RichText::new(err).color(Color32::from_rgb(220, 72, 72)));
            }
            if ui
                .add_enabled(
                    !local_blocked,
                    egui::Button::new(locale.text("Save Connection", "接続設定を保存")),
                )
                .clicked()
            {
                match state.connection_draft.validate() {
                    Ok((ep, pin)) => {
                        state.connection_draft.validation_error = None;
                        telemetry
                            .actions
                            .push(DevicePanelAction::ConfigureConnection {
                                server_wss_endpoint: ep,
                                ca_pin_sha256: pin,
                                auto_reconnect: state.connection_draft.auto_reconnect,
                            });
                    }
                    Err(err) => {
                        state.connection_draft.validation_error = Some(err);
                    }
                }
            }
        });

    ui.add_space(8.0);

    // Local Pairing Wizard (StartPairing / CompletePairing)
    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.label(
                RichText::new(locale.text("Device Pairing Wizard", "デバイスペアリング")).strong(),
            );
            if let Some(code) = &state.pairing_draft.active_challenge_code {
                ui.label(
                    RichText::new(format!(
                        "{}: {code}",
                        locale.text("Pairing Code", "ペアリングコード")
                    ))
                    .strong()
                    .color(to_color32(pal.info)),
                );
            }
            ui.horizontal(|ui| {
                ui.label(locale.text("Pairing ID:", "ペアリングID:"));
                ui.add(
                    egui::TextEdit::singleline(&mut state.pairing_draft.pairing_id)
                        .desired_width(180.0),
                );
                ui.label(locale.text("Confirmation Code:", "確認コード:"));
                ui.add(
                    egui::TextEdit::singleline(&mut state.pairing_draft.confirmation_code)
                        .password(true)
                        .desired_width(140.0),
                );
            });
            ui.horizontal(|ui| {
                if ui
                    .add_enabled(
                        !local_blocked,
                        egui::Button::new(locale.text("Start Pairing", "ペアリング開始")),
                    )
                    .clicked()
                {
                    let account_scope = state
                        .account_binding
                        .ui_account_id
                        .clone()
                        .unwrap_or_default();
                    telemetry.actions.push(DevicePanelAction::StartPairing {
                        gateway_url: state
                            .connection_draft
                            .server_wss_endpoint
                            .trim()
                            .to_string(),
                        account_scope,
                    });
                }
                if ui
                    .add_enabled(
                        !local_blocked && !state.pairing_draft.pairing_id.trim().is_empty(),
                        egui::Button::new(locale.text("Complete Pairing", "ペアリング完了")),
                    )
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::CompletePairing {
                        pairing_id: state.pairing_draft.pairing_id.trim().to_string(),
                        confirmation_code: state.pairing_draft.confirmation_code.trim().to_string(),
                    });
                }
            });
        });
}

fn render_local_permissions_tab(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    theme: &ThemeSnapshot,
    local_blocked: bool,
    telemetry: &mut DevicePanelTelemetry,
) {
    let pal = &theme.palette;
    let locale = state.locale;

    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.label(
                RichText::new(
                    locale.text("Local Policy & Allowlists", "ローカルポリシー・許可リスト"),
                )
                .strong(),
            );
            ui.label(locale.text(
                "Allowed Workspaces (comma or newline separated):",
                "許可ワークスペース（カンマまたは改行区切り）:",
            ));
            ui.add(
                egui::TextEdit::multiline(&mut state.policy_draft.workspaces_csv)
                    .desired_rows(2)
                    .desired_width(480.0),
            );
            ui.label(locale.text(
                "Allowed Desktop Apps (desktop_apps):",
                "許可デスクトップアプリ (desktop_apps):",
            ));
            ui.add(
                egui::TextEdit::singleline(&mut state.policy_draft.desktop_apps_csv)
                    .desired_width(480.0),
            );
            ui.label(locale.text(
                "Allowed Browser Origins (browser_origins):",
                "許可ブラウザオリジン (browser_origins):",
            ));
            ui.add(
                egui::TextEdit::singleline(&mut state.policy_draft.browser_origins_csv)
                    .desired_width(480.0),
            );
            ui.checkbox(
                &mut state.policy_draft.allow_screen_capture_opt_in,
                locale.text(
                    "Opt-in: Allow ROI Screen Capture (default off)",
                    "オプトイン: ROI画面キャプチャを許可（デフォルト無効）",
                ),
            );
            ui.checkbox(
                &mut state.policy_draft.allow_desktop_input_opt_in,
                locale.text(
                    "Opt-in: Allow Desktop Input (default off)",
                    "オプトイン: デスクトップ入力を許可（デフォルト無効）",
                ),
            );
            if ui
                .add_enabled(
                    !local_blocked,
                    egui::Button::new(locale.text("Save Local Policy", "ローカルポリシーを保存")),
                )
                .clicked()
            {
                telemetry
                    .actions
                    .push(DevicePanelAction::ConfigureLocalPolicy {
                        workspaces: state.policy_draft.parsed_workspaces(),
                        desktop_apps: state.policy_draft.parsed_desktop_apps(),
                        browser_origins: state.policy_draft.parsed_browser_origins(),
                        allow_screen_capture_opt_in: state.policy_draft.allow_screen_capture_opt_in,
                        allow_desktop_input_opt_in: state.policy_draft.allow_desktop_input_opt_in,
                    });
            }
        });
}

fn render_native_exec_tab(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    theme: &ThemeSnapshot,
    local_blocked: bool,
    telemetry: &mut DevicePanelTelemetry,
) {
    let pal = &theme.palette;
    let locale = state.locale;

    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.label(
                RichText::new(locale.text(
                    "Native Exec & Sharded Cache Settings",
                    "Native Exec・キャッシュ設定",
                ))
                .strong(),
            );
            ui.checkbox(
                &mut state.native_exec_draft.enabled,
                locale.text(
                    "Enable Native Exec workspace fence",
                    "Native Exec ワークスペース制限を有効化",
                ),
            );
            ui.horizontal(|ui| {
                ui.label(locale.text("Workspace Root:", "ワークスペースルート:"));
                ui.add(
                    egui::TextEdit::singleline(&mut state.native_exec_draft.workspace_root)
                        .desired_width(360.0),
                );
            });
            ui.checkbox(
                &mut state.native_exec_draft.cache_enabled,
                locale.text(
                    "Enable sharded file cache",
                    "シャードファイルキャッシュを有効化",
                ),
            );
            ui.checkbox(
                &mut state.native_exec_draft.watch_filesystem,
                locale.text(
                    "Watch filesystem for cache invalidation",
                    "キャッシュ無効化のためファイル変更を監視",
                ),
            );
            ui.horizontal(|ui| {
                ui.label(locale.text("Max Cache Entries:", "最大キャッシュ件数:"));
                ui.add(
                    egui::DragValue::new(&mut state.native_exec_draft.cache_max_entries)
                        .range(64..=65536),
                );
                ui.label(locale.text("Max Cache (MB):", "最大キャッシュ(MB):"));
                ui.add(
                    egui::DragValue::new(&mut state.native_exec_draft.cache_max_bytes_mb)
                        .range(16..=4096),
                );
            });
            if ui
                .add_enabled(
                    !local_blocked,
                    egui::Button::new(
                        locale.text("Save Native Exec Config", "Native Exec設定を保存"),
                    ),
                )
                .clicked()
            {
                telemetry
                    .actions
                    .push(DevicePanelAction::ConfigureNativeExec {
                        enabled: state.native_exec_draft.enabled,
                        workspace_root: state.native_exec_draft.workspace_root.trim().to_string(),
                        cache_enabled: state.native_exec_draft.cache_enabled,
                        cache_max_entries: state.native_exec_draft.cache_max_entries,
                        cache_max_bytes_mb: state.native_exec_draft.cache_max_bytes_mb,
                        watch_filesystem: state.native_exec_draft.watch_filesystem,
                    });
            }
        });
}

fn render_journal_and_ops_tab(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    theme: &ThemeSnapshot,
    local_blocked: bool,
    telemetry: &mut DevicePanelTelemetry,
) {
    let pal = &theme.palette;
    let locale = state.locale;

    ui.label(
        RichText::new(locale.text(
            "In-Flight & UNKNOWN Operations",
            "実行中・状態不明 (UNKNOWN) 操作",
        ))
        .strong(),
    );
    if state.in_flight_ops.is_empty() {
        ui.label(
            RichText::new(locale.text(
                "No active or UNKNOWN operations.",
                "進行中またはUNKNOWN操作はありません。",
            ))
            .color(to_color32(pal.muted)),
        );
    } else {
        let ops_snapshot = state.in_flight_ops.clone();
        for op in ops_snapshot {
            Frame::new()
                .fill(to_color32(pal.elevated))
                .stroke(Stroke::new(1.0, to_color32(pal.border)))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    ui.horizontal_wrapped(|ui| {
                        ui.label(
                            RichText::new(format!(
                                "[{:?}] {} ({})",
                                op.state, op.operation, op.op_id
                            ))
                            .strong(),
                        );
                        ui.label(format!("target: {}", op.target));
                        if op.state == OperationExecutionState::Unknown {
                            if ui
                                .add_enabled(
                                    !local_blocked,
                                    egui::Button::new(
                                        locale.text("Confirm Applied", "適用済みとして確認"),
                                    ),
                                )
                                .clicked()
                            {
                                telemetry.actions.push(DevicePanelAction::ReconcileUnknown {
                                    op_id: op.op_id.clone(),
                                    confirmed_applied: true,
                                });
                            }
                            if ui
                                .add_enabled(
                                    !local_blocked,
                                    egui::Button::new(
                                        locale.text("Confirm Not Applied", "未適用として確認"),
                                    ),
                                )
                                .clicked()
                            {
                                telemetry.actions.push(DevicePanelAction::ReconcileUnknown {
                                    op_id: op.op_id.clone(),
                                    confirmed_applied: false,
                                });
                            }
                        }
                    });
                });
            ui.add_space(4.0);
        }
    }

    ui.separator();
    ui.label(RichText::new(locale.text("Audit Log", "監査ログ")).strong());
    if state.audit_log.is_empty() {
        ui.label(
            RichText::new(locale.text("No audit log entries yet.", "監査ログはまだありません。"))
                .color(to_color32(pal.muted)),
        );
    } else {
        for entry in state.audit_log.iter().take(50) {
            ui.label(format!(
                "[{}] {} | {} | {} — {}",
                entry.timestamp_epoch_ms, entry.operation, entry.actor, entry.outcome, entry.detail
            ));
        }
    }
}

fn render_lifecycle_tab(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    theme: &ThemeSnapshot,
    mismatch_blocked: bool,
    telemetry: &mut DevicePanelTelemetry,
) {
    let pal = &theme.palette;
    let locale = state.locale;

    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.label(
                RichText::new(locale.text(
                    "Local Device Agent Lifecycle (Default Off)",
                    "ローカルデバイスエージェント起動モード（デフォルト無効）",
                ))
                .strong(),
            );
            let mut mode = state.launch_mode;
            for candidate in [
                DesktopAgentLaunchMode::UiOnly,
                DesktopAgentLaunchMode::Unified,
                DesktopAgentLaunchMode::Headless,
            ] {
                ui.radio_value(&mut mode, candidate, candidate.label(locale));
            }
            let mut tray = state.keep_in_tray_on_close;
            let mut autostart = state.autostart_on_login;
            ui.checkbox(
                &mut tray,
                locale.text(
                    "Opt-in: Keep local agent in tray/background after GUI close",
                    "オプトイン: GUIを閉じた後もトレイ/バックグラウンドで継続実行",
                ),
            );
            ui.checkbox(
                &mut autostart,
                locale.text(
                    "Opt-in: Start local agent on per-user Windows login",
                    "オプトイン: ユーザーログイン時にローカルエージェントを自動起動",
                ),
            );
            if ui
                .add_enabled(
                    !mismatch_blocked,
                    egui::Button::new(locale.text("Apply Lifecycle Settings", "起動設定を適用")),
                )
                .clicked()
            {
                telemetry
                    .actions
                    .push(DevicePanelAction::ConfigureLifecycle {
                        mode,
                        keep_in_tray_on_close: tray,
                        autostart_on_login: autostart,
                    });
            }
        });
}

fn render_remote_windows_pcs_section(
    ui: &mut egui::Ui,
    state: &mut DevicePanelState,
    remote_state: &RemoteDevicesState,
    theme: &ThemeSnapshot,
    telemetry: &mut DevicePanelTelemetry,
) {
    telemetry.remote_panel_rendered = true;
    let pal = &theme.palette;
    let locale = state.locale;
    let vm = RemoteDevicesViewModel::from_core(remote_state);

    Frame::new()
        .fill(to_color32(pal.surface))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(10))
        .show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(
                    RichText::new(locale.text(
                        "Remote Cloud Windows PCs (/v1/devices/*)",
                        "リモート Windows PC 管理 (/v1/devices/*)",
                    ))
                    .strong()
                    .size(14.0),
                );
                if ui
                    .button(locale.text("Refresh Devices", "デバイス一覧を更新"))
                    .clicked()
                {
                    telemetry.actions.push(DevicePanelAction::RemoteRefreshDevices);
                }
                ui.label(format!(
                    "{}: {} | {}: {} | {}: {}",
                    locale.text("Online", "オンライン"),
                    vm.online_count,
                    locale.text("Paused", "一時停止"),
                    vm.paused_count,
                    locale.text("Stopped/Revoked", "停止/失効"),
                    vm.stopped_or_revoked_count
                ));
            });

            if let Some(caps) = &vm.capabilities {
                ui.label(
                    RichText::new(format!(
                        "Gateway posture: state={} mode={} enabled={} managementAvailable={}",
                        caps.state, caps.mode, caps.enabled, caps.management_available
                    ))
                    .size(11.5)
                    .color(to_color32(pal.muted)),
                );
            }
            if let Some(err) = &vm.error {
                ui.label(RichText::new(err).color(Color32::from_rgb(220, 72, 72)));
            }

            ui.add_space(6.0);
            if vm.devices.is_empty() {
                ui.label(
                    RichText::new(locale.text(
                        "No registered Windows PCs found. Use server-side pairing below or refresh.",
                        "登録済みの Windows PC がありません。下のサーバー経由ペアリングか更新を実行してください。",
                    ))
                    .color(to_color32(pal.muted)),
                );
            } else {
                for dev in &vm.devices {
                    let selected = vm.selected_device_id.as_deref() == Some(dev.device_id.as_str());
                    Frame::new()
                        .fill(to_color32(pal.elevated))
                        .stroke(Stroke::new(
                            if selected { 1.5 } else { 1.0 },
                            to_color32(if selected { pal.info } else { pal.border }),
                        ))
                        .corner_radius(CornerRadius::same(6))
                        .inner_margin(Margin::same(8))
                        .show(ui, |ui| {
                            ui.horizontal_wrapped(|ui| {
                                if ui
                                    .selectable_label(
                                        selected,
                                        format!("🖥 {} ({})", dev.display_name, dev.device_id),
                                    )
                                    .clicked()
                                {
                                    telemetry.actions.push(DevicePanelAction::RemoteSelectDevice {
                                        device_id: dev.device_id.clone(),
                                    });
                                }
                                ui.label(format!("[{}]", dev.status().as_label()));
                                ui.label(format!("origin: {}", dev.origin));
                                if ui.small_button(locale.text("Pause", "一時停止")).clicked() {
                                    telemetry.actions.push(DevicePanelAction::RemoteControlDevice {
                                        device_id: dev.device_id.clone(),
                                        control: RemoteDeviceControlAction::Pause,
                                    });
                                }
                                if ui.small_button(locale.text("Resume", "再開")).clicked() {
                                    telemetry.actions.push(DevicePanelAction::RemoteControlDevice {
                                        device_id: dev.device_id.clone(),
                                        control: RemoteDeviceControlAction::Resume,
                                    });
                                }
                                if ui.small_button(locale.text("Stop", "緊急停止")).clicked() {
                                    telemetry.actions.push(DevicePanelAction::RemoteControlDevice {
                                        device_id: dev.device_id.clone(),
                                        control: RemoteDeviceControlAction::EmergencyStop,
                                    });
                                }
                                if ui.small_button(locale.text("Revoke", "失効")).clicked() {
                                    telemetry.actions.push(DevicePanelAction::RemoteControlDevice {
                                        device_id: dev.device_id.clone(),
                                        control: RemoteDeviceControlAction::Revoke,
                                    });
                                }
                            });
                        });
                    ui.add_space(4.0);
                }
            }

            // Server-side pairing initiation & approval
            ui.separator();
            ui.label(
                RichText::new(locale.text(
                    "Server-Side Pairing (/v1/devices/pair/start & approve)",
                    "サーバー経由ペアリング (/v1/devices/pair/start & approve)",
                ))
                .strong(),
            );
            ui.horizontal_wrapped(|ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut state.remote_drafts.pair_display_name)
                        .hint_text(locale.text("PC display name", "PC表示名"))
                        .desired_width(160.0),
                );
                ui.add(
                    egui::TextEdit::singleline(&mut state.remote_drafts.pair_origin)
                        .hint_text("https://server.example.com")
                        .desired_width(220.0),
                );
                if ui
                    .button(locale.text("Start Server Pairing", "ペアリング開始"))
                    .clicked()
                    && !state.remote_drafts.pair_display_name.trim().is_empty()
                    && !state.remote_drafts.pair_origin.trim().is_empty()
                {
                    telemetry.actions.push(DevicePanelAction::RemoteStartPairing {
                        display_name: state.remote_drafts.pair_display_name.trim().to_string(),
                        origin: state.remote_drafts.pair_origin.trim().to_string(),
                    });
                }
            });
            if let Some(active) = &vm.active_pairing {
                ui.label(format!(
                    "Active pairing: id={} device={} state={} expires={}",
                    active.pairing_id, active.device_id, active.state, active.expires_at
                ));
            }
            ui.horizontal_wrapped(|ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut state.remote_drafts.approve_pairing_id)
                        .hint_text("pairing_id")
                        .desired_width(160.0),
                );
                ui.add(
                    egui::TextEdit::singleline(&mut state.remote_drafts.approve_verification_code)
                        .hint_text(locale.text("Verification code", "検証コード"))
                        .password(true)
                        .desired_width(140.0),
                );
                if ui
                    .button(locale.text("Approve Pairing", "ペアリング承認"))
                    .clicked()
                    && !state.remote_drafts.approve_pairing_id.trim().is_empty()
                    && !state.remote_drafts.approve_verification_code.trim().is_empty()
                {
                    telemetry.actions.push(DevicePanelAction::RemoteApprovePairing {
                        pairing_id: state.remote_drafts.approve_pairing_id.trim().to_string(),
                        verification_code: state
                            .remote_drafts
                            .approve_verification_code
                            .trim()
                            .to_string(),
                    });
                }
            });

            // Server-approved remote task submission (Sentinel / Approval mandatory)
            if let Some(selected_id) = vm.selected_device_id.clone() {
                ui.separator();
                ui.label(
                    RichText::new(locale.text(
                        "Submit Server-Approved Remote Task (Device Gateway + Sentinel/Approval)",
                        "サーバー承認済みリモートタスク送信（Device Gateway + Sentinel/Approval）",
                    ))
                    .strong(),
                );
                ui.horizontal_wrapped(|ui| {
                    egui::ComboBox::from_id_salt("remote_task_capability_combo")
                        .selected_text(&state.remote_drafts.task_capability_kind)
                        .show_ui(ui, |ui| {
                            for cap in ALLOWED_REMOTE_DEVICE_CAPABILITIES {
                                ui.selectable_value(
                                    &mut state.remote_drafts.task_capability_kind,
                                    (*cap).to_string(),
                                    *cap,
                                );
                            }
                        });
                    ui.add(
                        egui::TextEdit::singleline(&mut state.remote_drafts.task_goal)
                            .hint_text(locale.text("Describe task goal...", "タスク内容を入力..."))
                            .desired_width(280.0),
                    );
                    if ui
                        .button(locale.text("Submit Remote Task", "リモートタスク送信"))
                        .clicked()
                        && !state.remote_drafts.task_goal.trim().is_empty()
                    {
                        telemetry.actions.push(DevicePanelAction::RemoteSubmitTask {
                            request: RemoteDeviceActionRequest {
                                device_id: selected_id.clone(),
                                capability_kind: state.remote_drafts.task_capability_kind.clone(),
                                goal: state.remote_drafts.task_goal.trim().to_string(),
                                profile: None,
                                model: None,
                                // Mandatory fail-closed server-side Sentinel/Approval
                                require_server_approval: true,
                                logical_op_id: format!("remote-task-{selected_id}"),
                            },
                        });
                    }
                });

                if !vm.selected_consents.is_empty() {
                    ui.add_space(4.0);
                    ui.label(RichText::new(locale.text("Consents", "同意設定")).strong());
                    for consent in &vm.selected_consents {
                        ui.horizontal(|ui| {
                            ui.label(format!(
                                "{} (granted={}, v{})",
                                consent.capability_kind, consent.granted, consent.consent_version
                            ));
                            let btn_lbl = if consent.granted {
                                locale.text("Revoke Consent", "同意解除")
                            } else {
                                locale.text("Grant Consent", "同意付与")
                            };
                            if ui.small_button(btn_lbl).clicked() {
                                telemetry.actions.push(DevicePanelAction::RemoteUpdateConsent {
                                    device_id: selected_id.clone(),
                                    capability_kind: consent.capability_kind.clone(),
                                    granted: !consent.granted,
                                    target_scope_json: if consent.target_scope_json.is_empty() {
                                        "{}".to_string()
                                    } else {
                                        consent.target_scope_json.clone()
                                    },
                                });
                            }
                        });
                    }
                }
            }
        });
}
