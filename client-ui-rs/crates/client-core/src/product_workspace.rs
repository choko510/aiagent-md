use serde::{Deserialize, Serialize};

use crate::navigation::PrimarySection;

/// Sub-tabs of the unified Console workspace (1:1 parity with retired Classic React Console).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConsoleSubTab {
    #[default]
    Tasks,
    Memory,
    Browser,
    Automation,
    Device,
    Extraction,
    Artifacts,
    Connectors,
    Intelligence,
    Events,
    Development,
}

impl ConsoleSubTab {
    #[must_use]
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "tasks" | "task" => Some(Self::Tasks),
            "memory" | "policy" => Some(Self::Memory),
            "browser" | "takeover" => Some(Self::Browser),
            "automation" | "watches" | "campaigns" => Some(Self::Automation),
            "device" | "devices" => Some(Self::Device),
            "extraction" => Some(Self::Extraction),
            "artifacts" | "artifact" => Some(Self::Artifacts),
            "connectors" | "connector" => Some(Self::Connectors),
            "intelligence" => Some(Self::Intelligence),
            "events" | "webhooks" => Some(Self::Events),
            "development" | "dev" | "ntlint" => Some(Self::Development),
            _ => None,
        }
    }

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Tasks => "tasks",
            Self::Memory => "memory",
            Self::Browser => "browser",
            Self::Automation => "automation",
            Self::Device => "device",
            Self::Extraction => "extraction",
            Self::Artifacts => "artifacts",
            Self::Connectors => "connectors",
            Self::Intelligence => "intelligence",
            Self::Events => "events",
            Self::Development => "development",
        }
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Tasks => "Tasks & Approvals",
            Self::Memory => "Memory & Policy",
            Self::Browser => "Browser Takeover",
            Self::Automation => "Automation & Notify",
            Self::Device => "Device Control",
            Self::Extraction => "Web Extraction",
            Self::Artifacts => "Artifacts",
            Self::Connectors => "Connectors",
            Self::Intelligence => "Intelligence",
            Self::Events => "Events & Webhooks",
            Self::Development => "Development / ntlint",
        }
    }

    #[must_use]
    pub const fn all() -> &'static [Self] {
        &[
            Self::Tasks,
            Self::Memory,
            Self::Browser,
            Self::Automation,
            Self::Device,
            Self::Extraction,
            Self::Artifacts,
            Self::Connectors,
            Self::Intelligence,
            Self::Events,
            Self::Development,
        ]
    }
}

/// Top-level Workspace hub view (Settings, Console, Marketplace, Installed Extensions, Multimodal).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceTab {
    #[default]
    Console,
    Settings,
    Marketplace,
    Installed,
    Multimodal,
}

impl WorkspaceTab {
    #[must_use]
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "console" => Some(Self::Console),
            "settings" | "status" => Some(Self::Settings),
            "marketplace" => Some(Self::Marketplace),
            "installed" | "extensions" => Some(Self::Installed),
            "multimodal" | "ingest" => Some(Self::Multimodal),
            _ => None,
        }
    }

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Console => "console",
            Self::Settings => "settings",
            Self::Marketplace => "marketplace",
            Self::Installed => "installed",
            Self::Multimodal => "multimodal",
        }
    }
}

/// Secret-free diagnostic snapshot from `GET /v1/system/status`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SystemStatusSnapshot {
    pub profile: String,
    pub db_connected: bool,
    pub schema_version: Option<i64>,
    pub dispatch_paused: bool,
    pub gateway_connected: bool,
    pub memory_pressure: String,
    pub recovery_hints: Vec<String>,
    pub loaded: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilityBadge {
    pub name: String,
    pub status: String,
    pub detail: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConsoleTaskSummary {
    pub id: String,
    pub goal: String,
    pub state: String,
    pub profile: String,
    pub model: Option<String>,
    pub goal_revision: i64,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MarketplaceCatalogItem {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub source: String,
    pub version: String,
    pub summary: String,
    #[serde(default)]
    pub owner_handle: String,
    #[serde(default)]
    pub slug: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InstalledSkillItem {
    pub id: String,
    pub name: String,
    pub version: String,
    pub enabled: bool,
    pub status: String,
    #[serde(default)]
    pub release_id: String,
    #[serde(default)]
    pub record_version: i64,
    #[serde(default)]
    pub content_digest: String,
    #[serde(default)]
    pub policy_revision: String,
    #[serde(default)]
    pub pending_approval_id: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct McpProviderItem {
    pub id: String,
    #[serde(default)]
    pub provider_id: String,
    pub name: String,
    pub endpoint: String,
    pub enabled: bool,
    pub approved: bool,
    pub status: String,
    #[serde(default)]
    pub pinned_version: String,
    #[serde(default)]
    pub record_version: i64,
    #[serde(default)]
    pub manifest_digest: String,
    #[serde(default)]
    pub schema_digest: String,
    #[serde(default)]
    pub pinned_tools_json: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MultimodalArtifactSummary {
    pub artifact_id: String,
    pub filename: String,
    pub mime_type: String,
    pub size_bytes: u64,
    pub parse_status: String,
    pub anchored_count: usize,
    pub unverified_count: usize,
    pub preview_chunks: Vec<String>,
    pub last_answer: Option<String>,
    #[serde(default)]
    pub active_job_id: Option<String>,
    #[serde(default)]
    pub citations: Vec<String>,
}

/// Safe-Start & Emergency Stop runtime state (Rust-only, no React fallback).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SafeStartState {
    pub safe_mode: bool,
    pub startup_attempts: u32,
    pub lkg_theme_id: Option<String>,
    pub quarantined_ids: Vec<String>,
    pub emergency_stopped: bool,
    pub last_recovery_reason: Option<String>,
}

impl SafeStartState {
    pub const MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE: u32 = 3;

    pub fn begin_startup(&mut self, query_safe_mode: bool) {
        self.startup_attempts = self.startup_attempts.saturating_add(1);
        if query_safe_mode || self.startup_attempts >= Self::MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE {
            self.safe_mode = true;
            self.last_recovery_reason = Some(if query_safe_mode {
                "safe_mode_query".to_owned()
            } else {
                "crash_loop_threshold".to_owned()
            });
        }
    }

    pub fn mark_healthy(&mut self) {
        self.startup_attempts = 0;
    }

    pub fn trigger_emergency_reset(&mut self, reason: &str) {
        self.safe_mode = true;
        self.startup_attempts = 0;
        self.lkg_theme_id = Some("builtin.dark".to_owned());
        self.last_recovery_reason = Some(reason.to_owned());
    }
}

/// Safely migrates non-secret Safe-Start / LKG fields from legacy React `localStorage` JSON
/// (`aiagent.v8.safestart.state.v1` / `aiagent.v8.studio.lkg.v1.record`).
///
/// Rejects any secret-like fields (`token`, `secret`, `password`, `cookie`, `apiKey`, `authorization`)
/// so sensitive data is never carried over.
fn extract_json_string_field(raw: &str, key: &str) -> Option<String> {
    let needle = format!("\"{key}\"");
    let pos = raw.find(&needle)?;
    let rest = raw[pos + needle.len()..].trim_start();
    let rest = rest.strip_prefix(':')?.trim_start();
    let rest = rest.strip_prefix('"')?;
    let mut out = String::new();
    let mut escaped = false;
    for ch in rest.chars() {
        if escaped {
            out.push(ch);
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
        } else if ch == '"' {
            return Some(out);
        } else {
            out.push(ch);
        }
    }
    None
}

fn extract_json_u32_field(raw: &str, key: &str) -> Option<u32> {
    let needle = format!("\"{key}\"");
    let pos = raw.find(&needle)?;
    let rest = raw[pos + needle.len()..].trim_start();
    let rest = rest.strip_prefix(':')?.trim_start();
    let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    digits.parse::<u32>().ok()
}

fn extract_json_string_array(raw: &str, key: &str) -> Vec<String> {
    let mut out = Vec::new();
    let needle = format!("\"{key}\"");
    let Some(pos) = raw.find(&needle) else {
        return out;
    };
    let rest = raw[pos + needle.len()..].trim_start();
    let Some(rest) = rest.strip_prefix(':') else {
        return out;
    };
    let rest = rest.trim_start();
    let Some(rest) = rest.strip_prefix('[') else {
        return out;
    };
    let mut chars = rest.chars();
    while let Some(ch) = chars.next() {
        match ch {
            ']' => break,
            '"' => {
                let mut item = String::new();
                let mut escaped = false;
                for c in chars.by_ref() {
                    if escaped {
                        item.push(c);
                        escaped = false;
                    } else if c == '\\' {
                        escaped = true;
                    } else if c == '"' {
                        break;
                    } else {
                        item.push(c);
                    }
                }
                if !item.is_empty() && item.len() <= 128 && !out.iter().any(|x| x == &item) {
                    out.push(item);
                    if out.len() >= 64 {
                        break;
                    }
                }
            }
            _ => {}
        }
    }
    out
}

fn json_contains_secret_key(raw: &str) -> bool {
    // Reject any JSON key containing sensitive substrings or \u escapes (fail-closed).
    const FORBIDDEN_KEY_SUBSTRINGS: &[&str] = &[
        "token",
        "secret",
        "password",
        "cookie",
        "authorization",
        "apikey",
        "api_key",
        "credential",
        "bearer",
    ];
    let bytes = raw.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] != b'"' {
            i += 1;
            continue;
        }
        let start = i + 1;
        i += 1;
        let mut escaped = false;
        let mut has_unicode_escape = false;
        while i < bytes.len() {
            let b = bytes[i];
            if escaped {
                if b == b'u' || b == b'U' {
                    has_unicode_escape = true;
                }
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                break;
            }
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let key_slice = &raw[start..i];
        i += 1;
        let mut j = i;
        while j < bytes.len() && bytes[j].is_ascii_whitespace() {
            j += 1;
        }
        if j < bytes.len() && bytes[j] == b':' {
            if has_unicode_escape {
                return true;
            }
            let lower_key = key_slice.to_ascii_lowercase();
            if FORBIDDEN_KEY_SUBSTRINGS
                .iter()
                .any(|sub| lower_key.contains(sub))
            {
                return true;
            }
        }
    }
    false
}

#[must_use]
pub fn migrate_legacy_safestart_json(raw_json: &str) -> Option<SafeStartState> {
    let trimmed = raw_json.trim();
    if !(trimmed.starts_with('{') && trimmed.ends_with('}')) {
        return None;
    }
    if json_contains_secret_key(trimmed) {
        return None;
    }
    let lkg_theme_id = extract_json_string_field(trimmed, "lkgThemeId")
        .or_else(|| extract_json_string_field(trimmed, "lkgThemeReleaseId"))
        .filter(|s| !s.is_empty() && s.len() <= 128);
    let startup_attempts = extract_json_u32_field(trimmed, "startupAttempts")
        .map(|n| n.min(10))
        .unwrap_or(0);
    let mut quarantined_ids = Vec::new();
    for field in [
        "quarantinedThemeIds",
        "quarantinedSurfaceIds",
        "quarantinedReleaseIds",
    ] {
        for item in extract_json_string_array(trimmed, field) {
            if !quarantined_ids.iter().any(|x| x == &item) && quarantined_ids.len() < 64 {
                quarantined_ids.push(item);
            }
        }
    }
    Some(SafeStartState {
        safe_mode: startup_attempts >= SafeStartState::MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE,
        startup_attempts,
        lkg_theme_id,
        quarantined_ids,
        emergency_stopped: false,
        last_recovery_reason: None,
    })
}

/// Parsed URL query route supporting all legacy React URLs (`?ui=classic`, `?ui=v8`,
/// `?ui=v8-sandbox`, `?tab=...`, `?sub=...`, `?chat=...`, `?space=...`, `?channel=...`,
/// `?task=...`, `?safe_mode=1`) mapped directly into the Rust-only client.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LegacyUrlRoute {
    pub section: Option<PrimarySection>,
    pub workspace_tab: Option<WorkspaceTab>,
    pub console_sub_tab: Option<ConsoleSubTab>,
    pub chat_id: Option<String>,
    pub space_id: Option<String>,
    pub channel_id: Option<String>,
    pub task_id: Option<String>,
    pub safe_mode: bool,
    pub migrated_from_legacy_ui: Option<String>,
}

/// Parses a URL query string (with or without leading `?`) into a [`LegacyUrlRoute`].
#[must_use]
pub fn parse_legacy_url_query(query: &str) -> LegacyUrlRoute {
    let trimmed = query.trim().trim_start_matches('?');
    let mut route = LegacyUrlRoute::default();
    if trimmed.is_empty() {
        return route;
    }

    for pair in trimmed.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        let key = k.trim().to_ascii_lowercase();
        let val = decode_query_component(v.trim());
        match key.as_str() {
            "ui" => {
                let lower = val.to_ascii_lowercase();
                if matches!(lower.as_str(), "classic" | "v8" | "v8-sandbox") {
                    route.migrated_from_legacy_ui = Some(lower.clone());
                    if lower == "classic" && route.section.is_none() {
                        route.section = Some(PrimarySection::Console);
                        route.workspace_tab = Some(WorkspaceTab::Console);
                    }
                }
            }
            "safe_mode" | "safemode" => {
                let lower = val.to_ascii_lowercase();
                if matches!(lower.as_str(), "1" | "true" | "yes") {
                    route.safe_mode = true;
                }
            }
            "tab" => {
                if let Some(wt) = WorkspaceTab::parse(&val) {
                    route.workspace_tab = Some(wt);
                    route.section = Some(match wt {
                        WorkspaceTab::Marketplace | WorkspaceTab::Installed => {
                            PrimarySection::Marketplace
                        }
                        WorkspaceTab::Console
                        | WorkspaceTab::Settings
                        | WorkspaceTab::Multimodal => PrimarySection::Console,
                    });
                }
            }
            "sub" => {
                if let Some(sub) = ConsoleSubTab::parse(&val) {
                    route.console_sub_tab = Some(sub);
                    if route.section.is_none() {
                        route.section = Some(PrimarySection::Console);
                    }
                    if route.workspace_tab.is_none() {
                        route.workspace_tab = Some(WorkspaceTab::Console);
                    }
                }
            }
            "chat" if is_safe_id(&val) => {
                route.chat_id = Some(val);
            }
            "space" if is_safe_id(&val) => {
                route.space_id = Some(val);
            }
            "channel" if is_safe_id(&val) => {
                route.channel_id = Some(val);
            }
            "task" if is_safe_id(&val) => {
                route.task_id = Some(val);
            }
            _ => {}
        }
    }
    route
}

fn is_safe_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b':' | b'.'))
}

fn decode_query_component(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
        } else if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && bytes[i + 1].is_ascii_hexdigit()
            && bytes[i + 2].is_ascii_hexdigit()
        {
            if let Ok(hex) = std::str::from_utf8(&bytes[i + 1..i + 3])
                && let Ok(byte) = u8::from_str_radix(hex, 16)
            {
                out.push(byte);
                i += 3;
                continue;
            }
            out.push(b'%');
            i += 1;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}


/// Pending explicit user confirmation for a destructive or security-sensitive workspace action.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PendingWorkspaceConfirmation {
    pub action_kind: String,
    pub target_id: String,
    pub title: String,
    pub detail: String,
    pub payload_json: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MarketplaceDetailSnapshot {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub source: String,
    pub version: String,
    pub summary: String,
    pub repository_url: String,
    pub capabilities: Vec<String>,
    pub raw_metadata: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillIngestJobSnapshot {
    pub job_id: String,
    pub source_type: String,
    pub status: String,
    pub stage_id: Option<String>,
    pub approval_id: Option<String>,
    pub risk_level: Option<String>,
    pub error: Option<String>,
    #[serde(default)]
    pub content_digest: Option<String>,
    #[serde(default)]
    pub policy_revision: Option<String>,
    #[serde(default)]
    pub expires_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StagedSkillFileEntry {
    pub path: String,
    pub size_bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StagedFilePreview {
    pub path: String,
    pub content: String,
    pub truncated: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillVersionEntry {
    #[serde(default)]
    pub release_id: String,
    #[serde(default)]
    pub content_digest: String,
    pub version: String,
    pub status: String,
    pub installed_at: String,
    pub active: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskDetailSnapshot {
    pub id: String,
    pub goal: String,
    pub state: String,
    pub profile: String,
    pub model: Option<String>,
    pub goal_revision: i64,
    pub deadline_at: Option<String>,
    pub output_summary: Option<String>,
    pub error: Option<String>,
    pub pending_approvals: Vec<TaskApprovalSummary>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskApprovalSummary {
    pub approval_id: String,
    pub task_id: String,
    pub action_type: String,
    pub status: String,
    pub request_sha256: String,
    pub record_version: i64,
    pub goal_revision: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BrowserSessionItem {
    pub session_id: String,
    pub task_id: String,
    pub status: String,
    pub current_url: String,
    pub takeover_active: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LiveSessionItem {
    pub session_id: String,
    pub status: String,
    pub target_url: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtractionRecordItem {
    pub extraction_id: String,
    pub url: String,
    pub status: String,
    pub summary: String,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceSessionItem {
    pub session_id: String,
    pub device_name: String,
    pub status: String,
    pub consent_granted: bool,
    pub paused: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConnectorItem {
    pub id: String,
    pub name: String,
    pub connector_type: String,
    pub status: String,
    pub enabled: bool,
    pub auth_mode: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct IntelligenceReportItem {
    pub id: String,
    pub title: String,
    pub severity: String,
    pub status: String,
    pub summary: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RadarItem {
    pub id: String,
    pub topic: String,
    pub score: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WatchItem {
    pub id: String,
    pub name: String,
    pub schedule: String,
    pub status: String,
    pub enabled: bool,
    pub last_run_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CampaignItem {
    pub id: String,
    pub name: String,
    pub status: String,
    pub progress: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NotificationBindingItem {
    pub id: String,
    pub channel_type: String,
    pub target: String,
    pub enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NotificationOutboxItem {
    pub id: String,
    pub channel_type: String,
    pub status: String,
    pub summary: String,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChangeSnapshotItem {
    pub id: String,
    pub watch_id: String,
    pub summary: String,
    pub severity: String,
    pub detected_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevProjectItem {
    pub id: String,
    pub name: String,
    pub repo_url: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevCycleItem {
    pub id: String,
    pub project_id: String,
    pub status: String,
    pub summary: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EventSubscriptionItem {
    pub id: String,
    pub target_url: String,
    pub event_types: Vec<String>,
    pub enabled: bool,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EventDeliveryItem {
    pub id: String,
    pub subscription_id: String,
    pub event_type: String,
    pub status: String,
    pub http_status: Option<u16>,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryItem {
    pub id: String,
    pub namespace: String,
    pub key: String,
    pub value_preview: String,
    pub classification: String,
    pub status: String,
    pub version: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryConsentItem {
    pub id: String,
    pub scope: String,
    pub granted: bool,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryRevisionItem {
    pub version: i64,
    pub action: String,
    pub summary: String,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GeneratedArtifactItem {
    pub id: String,
    pub title: String,
    pub kind: String,
    pub status: String,
    pub version: i64,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactPreviewSnapshot {
    pub artifact_id: String,
    pub title: String,
    pub mime_type: String,
    pub content: String,
    pub version: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactVersionItem {
    pub version: i64,
    pub summary: String,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MultimodalJobItem {
    pub job_id: String,
    pub artifact_id: String,
    pub status: String,
    pub summary: String,
}

/// Unified Rust-only state for Settings, Console (11 sub-tabs), Marketplace,
/// Installed Extensions, Multimodal Ingestion, Artifacts, and Safe-Start Recovery.
#[derive(Debug, Clone, Default)]
pub struct ProductWorkspaceState {
    pub active_tab: WorkspaceTab,
    pub active_console_sub_tab: ConsoleSubTab,
    /// Monotonic generation bumped on tab switch, purge, or logout to fence stale async responses.
    pub active_request_generation: u64,
    pub feedback_banner: Option<String>,
    pub error_banner: Option<String>,
    pub loading_section: Option<String>,
    pub pending_confirmation: Option<PendingWorkspaceConfirmation>,
    pub system_status: SystemStatusSnapshot,
    pub capabilities: Vec<CapabilityBadge>,
    // Console: Tasks & Approvals
    pub console_tasks: Vec<ConsoleTaskSummary>,
    pub console_tasks_query: String,
    pub console_tasks_status_filter: String,
    pub console_tasks_next_cursor: Option<String>,
    pub selected_task_id: Option<String>,
    pub selected_task_detail: Option<TaskDetailSnapshot>,
    pub console_section_summary: Option<String>,
    // Marketplace & Skill Ingestion
    pub marketplace_query: String,
    pub marketplace_source_filter: String,
    pub marketplace_kind_filter: String,
    pub marketplace_cursor: Option<String>,
    pub marketplace_next_cursor: Option<String>,
    pub marketplace_total: usize,
    pub marketplace_items: Vec<MarketplaceCatalogItem>,
    pub selected_marketplace_detail: Option<MarketplaceDetailSnapshot>,
    pub active_ingest_job: Option<SkillIngestJobSnapshot>,
    pub staged_files: Vec<StagedSkillFileEntry>,
    pub selected_file_preview: Option<StagedFilePreview>,
    // Installed Skills & MCP Providers
    pub installed_skills: Vec<InstalledSkillItem>,
    pub selected_skill_id: Option<String>,
    pub skill_versions: Vec<SkillVersionEntry>,
    pub mcp_providers: Vec<McpProviderItem>,
    pub selected_mcp_id: Option<String>,
    pub mcp_discovered_tools: Vec<String>,
    pub mcp_discovered_tools_json: String,
    pub mcp_discovered_schema_digest: Option<String>,
    pub mcp_discovered_provider_id: Option<String>,
    pub mcp_discovered_endpoint_url: Option<String>,
    // Console: Browser & Live
    pub browser_sessions: Vec<BrowserSessionItem>,
    pub live_sessions: Vec<LiveSessionItem>,
    // Console: Extraction
    pub extraction_records: Vec<ExtractionRecordItem>,
    // Console: Device Control
    pub device_sessions: Vec<DeviceSessionItem>,
    // Console: Connectors
    pub connectors: Vec<ConnectorItem>,
    // Console: Intelligence & Radar
    pub intelligence_reports: Vec<IntelligenceReportItem>,
    pub radar_items: Vec<RadarItem>,
    // Console: Automation, Notifications & Changes
    pub watches: Vec<WatchItem>,
    pub campaigns: Vec<CampaignItem>,
    pub notification_bindings: Vec<NotificationBindingItem>,
    pub notification_outbox: Vec<NotificationOutboxItem>,
    pub change_snapshots: Vec<ChangeSnapshotItem>,
    // Console: Development / ntlint
    pub dev_projects: Vec<DevProjectItem>,
    pub dev_cycles: Vec<DevCycleItem>,
    // Console: Events & Webhooks
    pub event_subscriptions: Vec<EventSubscriptionItem>,
    pub event_deliveries: Vec<EventDeliveryItem>,
    // Console: Memory & Policy
    pub memory_items: Vec<MemoryItem>,
    pub memory_consents: Vec<MemoryConsentItem>,
    pub selected_memory_id: Option<String>,
    pub memory_revisions: Vec<MemoryRevisionItem>,
    pub context_policy_summary: Option<String>,
    // Console: Artifacts
    pub generated_artifacts: Vec<GeneratedArtifactItem>,
    pub selected_artifact_preview: Option<ArtifactPreviewSnapshot>,
    pub artifact_versions: Vec<ArtifactVersionItem>,
    // Multimodal Ingestion
    pub multimodal_artifact: Option<MultimodalArtifactSummary>,
    pub multimodal_jobs: Vec<MultimodalJobItem>,
    pub multimodal_status_summary: Option<String>,
    // Safe-Start
    pub safe_start: SafeStartState,
}

impl ProductWorkspaceState {
    /// Increments and returns the workspace request generation fence.
    pub fn bump_request_generation(&mut self) -> u64 {
        self.active_request_generation = self.active_request_generation.saturating_add(1);
        self.active_request_generation
    }

    /// Purges all tenant-scoped workspace data on logout or account/workspace switch,
    /// preserving only local Safe-Start recovery markers and bumping the generation fence.
    pub fn purge(&mut self) {
        self.bump_request_generation();
        self.feedback_banner = None;
        self.error_banner = None;
        self.loading_section = None;
        self.pending_confirmation = None;
        self.system_status = SystemStatusSnapshot::default();
        self.capabilities.clear();
        self.console_tasks.clear();
        self.console_tasks_query.clear();
        self.console_tasks_status_filter.clear();
        self.console_tasks_next_cursor = None;
        self.selected_task_id = None;
        self.selected_task_detail = None;
        self.console_section_summary = None;
        self.marketplace_query.clear();
        self.marketplace_source_filter.clear();
        self.marketplace_kind_filter.clear();
        self.marketplace_cursor = None;
        self.marketplace_next_cursor = None;
        self.marketplace_total = 0;
        self.marketplace_items.clear();
        self.selected_marketplace_detail = None;
        self.active_ingest_job = None;
        self.staged_files.clear();
        self.selected_file_preview = None;
        self.installed_skills.clear();
        self.selected_skill_id = None;
        self.skill_versions.clear();
        self.mcp_providers.clear();
        self.selected_mcp_id = None;
        self.mcp_discovered_tools.clear();
        self.mcp_discovered_tools_json.clear();
        self.mcp_discovered_schema_digest = None;
        self.mcp_discovered_provider_id = None;
        self.mcp_discovered_endpoint_url = None;
        self.browser_sessions.clear();
        self.live_sessions.clear();
        self.extraction_records.clear();
        self.device_sessions.clear();
        self.connectors.clear();
        self.intelligence_reports.clear();
        self.radar_items.clear();
        self.watches.clear();
        self.campaigns.clear();
        self.notification_bindings.clear();
        self.notification_outbox.clear();
        self.change_snapshots.clear();
        self.dev_projects.clear();
        self.dev_cycles.clear();
        self.event_subscriptions.clear();
        self.event_deliveries.clear();
        self.memory_items.clear();
        self.memory_consents.clear();
        self.selected_memory_id = None;
        self.memory_revisions.clear();
        self.context_policy_summary = None;
        self.generated_artifacts.clear();
        self.selected_artifact_preview = None;
        self.artifact_versions.clear();
        self.multimodal_artifact = None;
        self.multimodal_jobs.clear();
        self.multimodal_status_summary = None;
        self.safe_start.emergency_stopped = false;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_url_query_maps_all_classic_and_v8_params() {
        let classic =
            parse_legacy_url_query("?ui=classic&tab=console&sub=browser&task=t_42&safe_mode=1");
        assert_eq!(classic.migrated_from_legacy_ui.as_deref(), Some("classic"));
        assert_eq!(classic.workspace_tab, Some(WorkspaceTab::Console));
        assert_eq!(classic.console_sub_tab, Some(ConsoleSubTab::Browser));
        assert_eq!(classic.task_id.as_deref(), Some("t_42"));
        assert!(classic.safe_mode);

        let v8 = parse_legacy_url_query("?ui=v8&space=sp_1&channel=ch_2&chat=conv_9");
        assert_eq!(v8.migrated_from_legacy_ui.as_deref(), Some("v8"));
        assert_eq!(v8.space_id.as_deref(), Some("sp_1"));
        assert_eq!(v8.channel_id.as_deref(), Some("ch_2"));
        assert_eq!(v8.chat_id.as_deref(), Some("conv_9"));

        let mkt = parse_legacy_url_query("?tab=marketplace");
        assert_eq!(mkt.workspace_tab, Some(WorkspaceTab::Marketplace));

        let mm = parse_legacy_url_query("?tab=multimodal");
        assert_eq!(mm.workspace_tab, Some(WorkspaceTab::Multimodal));
    }

    #[test]
    fn legacy_safestart_migration_keeps_non_secrets_and_rejects_secrets() {
        let valid = r#"{"lkgThemeId":"theme.ocean","startupAttempts":3,"quarantinedThemeIds":["bad.1","bad.2"]}"#;
        let migrated = migrate_legacy_safestart_json(valid).expect("valid legacy safestart");
        assert_eq!(migrated.lkg_theme_id.as_deref(), Some("theme.ocean"));
        assert_eq!(migrated.startup_attempts, 3);
        assert!(migrated.safe_mode);
        assert_eq!(migrated.quarantined_ids, vec!["bad.1", "bad.2"]);

        let secret = r#"{"lkgThemeId":"theme.ocean","accessToken":"secret-val"}"#;
        assert!(migrate_legacy_safestart_json(secret).is_none());

        let cookie = r#"{"session_cookie":"abc"}"#;
        assert!(migrate_legacy_safestart_json(cookie).is_none());
    }

    #[test]
    fn product_workspace_purge_clears_sensitive_session_data() {
        let mut ws = ProductWorkspaceState::default();
        ws.console_tasks.push(ConsoleTaskSummary {
            id: "t1".into(),
            goal: "Secret task".into(),
            state: "RUNNING".into(),
            profile: "default".into(),
            model: Some("gpt".into()),
            goal_revision: 1,
            created_at: "2026-12-08T00:00:00Z".into(),
        });
        ws.multimodal_artifact = Some(MultimodalArtifactSummary {
            artifact_id: "a1".into(),
            filename: "private.pdf".into(),
            mime_type: "application/pdf".into(),
            size_bytes: 2048,
            parse_status: "PARSED".into(),
            anchored_count: 2,
            unverified_count: 0,
            preview_chunks: vec!["Confidential".into()],
            last_answer: Some("Answer".into()),
                    ..Default::default()
        });
        ws.system_status.schema_version = Some(65);
        ws.purge();
        assert!(ws.console_tasks.is_empty());
        assert!(ws.multimodal_artifact.is_none());
        assert!(ws.system_status.schema_version.is_none());
    }

    #[test]
    fn decode_query_handles_multibyte_utf8_without_panic() {
        assert_eq!(decode_query_component("%E3%81%82"), "あ");
        assert_eq!(decode_query_component("%あ"), "%あ");
        let r = parse_legacy_url_query("?tab=%あ&chat=conv_1");
        assert_eq!(r.chat_id.as_deref(), Some("conv_1"));
    }

    #[test]
    fn legacy_safestart_migration_rejects_escaped_quote_and_unicode_secret_keys() {
        let escaped_quote = r#"{"lkgThemeId":"a\"b","accessToken":"secret"}"#;
        assert!(migrate_legacy_safestart_json(escaped_quote).is_none());

        let unicode_key = r#"{"\u0074oken":"secret","lkgThemeId":"clean"}"#;
        assert!(migrate_legacy_safestart_json(unicode_key).is_none());
    }
}
