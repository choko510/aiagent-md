//! Rust-only Product Workspace Hub renderer & payload parsers (`Settings`, `Console` 11 sub-tabs,
//! `Marketplace`, `Multimodal`) for `client-app-web`.
//!
//! Strictly CSP-compliant: zero inline `style="..."`, zero inline `<script>`, all dynamic text
//! escaped via [`client_view_model::escape_html`].

use client_core::{
    CapabilityBadge, ConsoleSubTab, ConsoleTaskSummary, InstalledSkillItem, MarketplaceCatalogItem,
    McpProviderItem, ProductWorkspaceState, WorkspaceTab,
};
use client_transport::routes;
use client_view_model::escape_html;

pub const ALL_CONSOLE_SUBTABS: [ConsoleSubTab; 11] = [
    ConsoleSubTab::Tasks,
    ConsoleSubTab::Memory,
    ConsoleSubTab::Browser,
    ConsoleSubTab::Automation,
    ConsoleSubTab::Device,
    ConsoleSubTab::Extraction,
    ConsoleSubTab::Artifacts,
    ConsoleSubTab::Connectors,
    ConsoleSubTab::Intelligence,
    ConsoleSubTab::Events,
    ConsoleSubTab::Development,
];

#[must_use]
pub const fn workspace_tab_label(tab: WorkspaceTab) -> &'static str {
    match tab {
        WorkspaceTab::Settings => "Settings",
        WorkspaceTab::Console => "Console",
        WorkspaceTab::Marketplace => "Marketplace",
        WorkspaceTab::Installed => "Installed",
        WorkspaceTab::Multimodal => "Multimodal",
    }
}

/// Returns the canonical Backend GET route for a given [`ConsoleSubTab`].
#[must_use]
pub const fn console_subtab_route(sub: ConsoleSubTab) -> &'static str {
    match sub {
        ConsoleSubTab::Tasks => routes::ROUTE_TASKS,
        ConsoleSubTab::Memory => routes::ROUTE_MEMORY_CONSENTS,
        ConsoleSubTab::Browser => routes::ROUTE_BROWSER_SESSIONS,
        ConsoleSubTab::Automation => routes::ROUTE_CAMPAIGNS,
        ConsoleSubTab::Device => routes::ROUTE_DEVICES,
        ConsoleSubTab::Extraction => routes::ROUTE_RESOURCES,
        ConsoleSubTab::Artifacts => routes::ROUTE_UI_ARTIFACTS,
        ConsoleSubTab::Connectors => routes::ROUTE_CONNECTORS,
        ConsoleSubTab::Intelligence => routes::ROUTE_STEP4_CAPABILITIES,
        ConsoleSubTab::Events => routes::ROUTE_EVENTS_SUBSCRIPTIONS,
        ConsoleSubTab::Development => routes::ROUTE_DEVELOPMENT_PROJECTS,
    }
}

/// Renders the complete `#v8-workspace-body` HTML for Settings, 11-subtab Console,
/// Marketplace/Installed Extensions, and Multimodal Ingestion & Grounded Q&A.
#[must_use]
pub fn render_workspace_hub_html(
    workspace_label: &str,
    session_epoch: u64,
    revocation_epoch: u64,
    theme_label: &str,
    ws: &ProductWorkspaceState,
) -> String {
    let ws_name = if workspace_label.is_empty() {
        "(default)"
    } else {
        workspace_label
    };
    let safe_mode_banner = if ws.safe_start.safe_mode {
        format!(
            "<div class=\"v8-warning-banner\" role=\"status\">Safe-Start 有効 ({}) — 拡張テーマを分離し内蔵ダークテーマで起動中</div>",
            escape_html(
                ws.safe_start
                    .last_recovery_reason
                    .as_deref()
                    .unwrap_or("safe_mode")
            )
        )
    } else {
        String::new()
    };

    let mut tabs_html = String::new();
    for tab in [
        WorkspaceTab::Settings,
        WorkspaceTab::Console,
        WorkspaceTab::Marketplace,
        WorkspaceTab::Multimodal,
    ] {
        let active = ws.active_tab == tab
            || (tab == WorkspaceTab::Marketplace && ws.active_tab == WorkspaceTab::Installed);
        tabs_html.push_str(&format!(
            "<button type=\"button\" class=\"v8-tab-btn\" data-workspace-tab=\"{}\" aria-selected=\"{}\">{}</button>",
            tab.as_str(),
            if active { "true" } else { "false" },
            escape_html(workspace_tab_label(tab)),
        ));
    }

    let body_html = match ws.active_tab {
        WorkspaceTab::Settings => {
            render_settings_tab_html(ws_name, session_epoch, revocation_epoch, theme_label, ws)
        }
        WorkspaceTab::Console => render_console_tab_html(ws),
        WorkspaceTab::Marketplace | WorkspaceTab::Installed => render_marketplace_tab_html(ws),
        WorkspaceTab::Multimodal => render_multimodal_tab_html(ws),
    };

    format!(
        "<div class=\"v8-workspace-hub\" data-active-tab=\"{}\">\
           <header class=\"v8-workspace-header\">\
             <h2>Workspace Hub — {}</h2>\
             <nav class=\"v8-workspace-tabs\" role=\"tablist\" aria-label=\"Workspace Tabs\">{tabs_html}</nav>\
           </header>\
           {safe_mode_banner}\
           <div class=\"v8-workspace-content\">{body_html}</div>\
         </div>",
        ws.active_tab.as_str(),
        escape_html(ws_name),
    )
}

fn render_settings_tab_html(
    ws_name: &str,
    session_epoch: u64,
    revocation_epoch: u64,
    theme_label: &str,
    ws: &ProductWorkspaceState,
) -> String {
    let schema = ws
        .system_status
        .schema_version
        .map(|v| v.to_string())
        .unwrap_or_else(|| "unknown".to_owned());
    let mut caps_html = String::new();
    if ws.capabilities.is_empty() {
        caps_html.push_str(
            "<li class=\"v8-muted\">能力情報を未取得です。「再読込」を押してください。</li>",
        );
    } else {
        for cap in &ws.capabilities {
            caps_html.push_str(&format!(
                "<li><strong>{}</strong>: {} ({})</li>",
                escape_html(&cap.name),
                escape_html(&cap.status),
                escape_html(&cap.detail),
            ));
        }
    }
    format!(
        "<section id=\"v8-settings-view\" aria-label=\"Settings and System Status\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-workspace-refresh=\"settings\">システム状態を再読込</button>\
             <button type=\"button\" class=\"v8-btn\" data-workspace-emergency-reset=\"1\">Safe-Start リセット (Ctrl+Alt+Shift+R)</button>\
           </div>\
           <dl class=\"v8-kv-list\">\
             <dt>Workspace</dt><dd>{}</dd>\
             <dt>Schema Version</dt><dd>{}</dd>\
             <dt>Session / Revocation Epoch</dt><dd>{session_epoch} / {revocation_epoch}</dd>\
             <dt>Active Theme</dt><dd>{}</dd>\
             <dt>Safe Mode</dt><dd>{}</dd>\
             <dt>Quarantined Releases</dt><dd>{}</dd>\
           </dl>\
           <h3>Capabilities</h3>\
           <ul class=\"v8-cap-list\">{caps_html}</ul>\
           <p class=\"v8-muted\">秘密情報（APIキー・トークン・パスワード）はブラウザへ表示・永続化しません。</p>\
         </section>",
        escape_html(ws_name),
        escape_html(&schema),
        escape_html(theme_label),
        if ws.safe_start.safe_mode { "ON" } else { "OFF" },
        ws.safe_start.quarantined_ids.len(),
    )
}

fn render_console_tab_html(ws: &ProductWorkspaceState) -> String {
    let mut subtabs_html = String::new();
    for sub in ALL_CONSOLE_SUBTABS {
        let active = ws.active_console_sub_tab == sub;
        subtabs_html.push_str(&format!(
            "<button type=\"button\" class=\"v8-subtab-btn\" data-console-subtab=\"{}\" aria-selected=\"{}\">{}</button>",
            sub.as_str(),
            if active { "true" } else { "false" },
            escape_html(sub.label()),
        ));
    }

    let sub_body = match ws.active_console_sub_tab {
        ConsoleSubTab::Tasks => {
            let mut rows = String::new();
            if ws.console_tasks.is_empty() {
                rows.push_str("<li class=\"v8-muted\">タスクがありません。</li>");
            } else {
                for task in &ws.console_tasks {
                    rows.push_str(&format!(
                        "<li class=\"v8-task-row\" data-task-id=\"{id}\">\
                           <strong>{goal}</strong> <span>[{state}]</span>\
                           <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"pause\" data-task-id=\"{id}\">Pause</button>\
                           <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"resume\" data-task-id=\"{id}\">Resume</button>\
                           <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"cancel\" data-task-id=\"{id}\">Cancel</button>\
                         </li>",
                        id = escape_html(&task.id),
                        goal = escape_html(&task.goal),
                        state = escape_html(&task.state),
                    ));
                }
            }
            format!(
                "<form id=\"v8-console-create-task-form\" class=\"v8-inline-form\">\
                   <input id=\"v8-console-task-goal\" type=\"text\" placeholder=\"新しいタスクの目標を入力...\" required />\
                   <button type=\"submit\" class=\"v8-btn\">タスク作成</button>\
                 </form>\
                 <ul class=\"v8-task-list\">{rows}</ul>"
            )
        }
        ConsoleSubTab::Device => {
            let snapshot = ws
                .console_section_summary
                .as_deref()
                .unwrap_or("デバイス状態を取得するには「再読込」を押してください。");
            format!(
                "<div class=\"v8-toolbar\">\
                   <button type=\"button\" class=\"v8-emergency-stop\" data-console-device-estop=\"1\">デバイス緊急停止</button>\
                 </div>\
                 <pre class=\"v8-json-preview\">{}</pre>",
                escape_html(snapshot),
            )
        }
        other => {
            let route = console_subtab_route(other);
            let snapshot = ws
                .console_section_summary
                .as_deref()
                .unwrap_or("データを取得するには「再読込」を押してください。");
            format!(
                "<p class=\"v8-muted\">API Endpoint: <code>{}</code></p>\
                 <pre class=\"v8-json-preview\">{}</pre>",
                escape_html(route),
                escape_html(snapshot),
            )
        }
    };

    format!(
        "<section id=\"v8-console-view\" aria-label=\"Agent Console\" data-subtab=\"{}\">\
           <nav class=\"v8-console-subtabs\" role=\"tablist\" aria-label=\"Console Subtabs\">{subtabs_html}</nav>\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-workspace-refresh=\"console\">現在のサブタブを再読込</button>\
           </div>\
           {sub_body}\
         </section>",
        ws.active_console_sub_tab.as_str(),
    )
}

fn render_marketplace_tab_html(ws: &ProductWorkspaceState) -> String {
    let mut cat_html = String::new();
    if ws.marketplace_items.is_empty() {
        cat_html.push_str("<li class=\"v8-muted\">カタログ未取得です。</li>");
    } else {
        for item in &ws.marketplace_items {
            cat_html.push_str(&format!(
                "<li><strong>{}</strong> ({} / v{}) — {}</li>",
                escape_html(&item.name),
                escape_html(&item.kind),
                escape_html(&item.version),
                escape_html(&item.summary),
            ));
        }
    }

    let mut skills_html = String::new();
    if ws.installed_skills.is_empty() {
        skills_html.push_str("<li class=\"v8-muted\">インストール済みスキルはありません。</li>");
    } else {
        for sk in &ws.installed_skills {
            skills_html.push_str(&format!(
                "<li><strong>{}</strong> v{} [{}]</li>",
                escape_html(&sk.name),
                escape_html(&sk.version),
                escape_html(&sk.status),
            ));
        }
    }

    let mut mcp_html = String::new();
    if ws.mcp_providers.is_empty() {
        mcp_html.push_str("<li class=\"v8-muted\">登録済みMCPプロバイダはありません。</li>");
    } else {
        for p in &ws.mcp_providers {
            mcp_html.push_str(&format!(
                "<li><strong>{}</strong> ({}) [{}]</li>",
                escape_html(&p.name),
                escape_html(&p.endpoint),
                escape_html(&p.status),
            ));
        }
    }

    format!(
        "<section id=\"v8-marketplace-view\" aria-label=\"Marketplace and Extensions\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-workspace-refresh=\"marketplace\">カタログ・拡張機能を再読込</button>\
           </div>\
           <h3>Marketplace Catalog</h3><ul>{cat_html}</ul>\
           <h3>Installed Skills</h3><ul>{skills_html}</ul>\
           <h3>MCP Providers</h3><ul>{mcp_html}</ul>\
         </section>"
    )
}

fn render_multimodal_tab_html(ws: &ProductWorkspaceState) -> String {
    let status_html = ws
        .multimodal_status_summary
        .as_deref()
        .map(|s| format!("<pre class=\"v8-hub-meta\" data-testid=\"multimodal-status-summary\">{}</pre>", escape_html(s)))
        .unwrap_or_default();
    let art_html = if let Some(ref art) = ws.multimodal_artifact {
        let chunks = if art.preview_chunks.is_empty() {
            "<li class=\"v8-muted\">チャンク未抽出</li>".to_owned()
        } else {
            art.preview_chunks
                .iter()
                .map(|c| format!("<li>{}</li>", escape_html(c)))
                .collect::<Vec<_>>()
                .join("")
        };
        let answer_html = art
            .last_answer
            .as_deref()
            .map(|a| {
                format!(
                    "<div class=\"v8-mm-answer\"><h4>Grounded Answer</h4><p>{}</p></div>",
                    escape_html(a)
                )
            })
            .unwrap_or_default();
        format!(
            "<div class=\"v8-mm-artifact\" data-artifact-id=\"{}\">\
               <p><strong>{}</strong> ({}, {} B) — Status: {} (Anchored: {}, Unverified: {})</p>\
               <ul>{chunks}</ul>\
               <form id=\"v8-multimodal-ask-form\" data-artifact-id=\"{}\">\
                 <input id=\"v8-multimodal-question\" type=\"text\" placeholder=\"このファイルについて質問する...\" required />\
                 <button type=\"submit\" class=\"v8-btn\">Grounded Q&amp;A 実行</button>\
               </form>\
               {answer_html}\
             </div>",
            escape_html(&art.artifact_id),
            escape_html(&art.filename),
            escape_html(&art.mime_type),
            art.size_bytes,
            escape_html(&art.parse_status),
            art.anchored_count,
            art.unverified_count,
            escape_html(&art.artifact_id),
        )
    } else {
        "<p class=\"v8-muted\">マルチモーダル成果物が選択されていません。チャットからファイルを添付または再読込してください。</p>".to_owned()
    };

    format!(
        "<section id=\"v8-multimodal-view\" aria-label=\"Multimodal Ingestion and Q&A\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-workspace-refresh=\"multimodal\">マルチモーダル能力を再読込</button>\
           </div>\
           {status_html}{art_html}\
         </section>"
    )
}

#[must_use]
pub fn parse_console_tasks_json(raw: &str) -> Vec<ConsoleTaskSummary> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("tasks")
        .or_else(|| val.get("items"))
        .and_then(|v| v.as_array())
        .or_else(|| val.as_array());
    let Some(items) = arr else {
        return Vec::new();
    };
    items
        .iter()
        .take(200)
        .filter_map(|item| {
            let id = item
                .get("id")
                .or_else(|| item.get("task_id"))
                .and_then(|v| v.as_str())?
                .to_owned();
            let goal = item
                .get("goal")
                .or_else(|| item.get("title"))
                .and_then(|v| v.as_str())
                .unwrap_or("(untitled)")
                .to_owned();
            let state = item
                .get("state")
                .or_else(|| item.get("status"))
                .and_then(|v| v.as_str())
                .unwrap_or("UNKNOWN")
                .to_owned();
            let profile = item
                .get("profile")
                .and_then(|v| v.as_str())
                .unwrap_or("default")
                .to_owned();
            let model = item
                .get("model")
                .and_then(|v| v.as_str())
                .map(ToOwned::to_owned);
            let goal_revision = item
                .get("goal_revision")
                .and_then(|v| v.as_i64())
                .unwrap_or(1);
            let created_at = item
                .get("created_at")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned();
            Some(ConsoleTaskSummary {
                id,
                goal,
                state,
                profile,
                model,
                goal_revision,
                created_at,
            })
        })
        .collect()
}

#[must_use]
pub fn parse_capabilities_json(raw: &str) -> Vec<CapabilityBadge> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let Some(obj) = val
        .get("capabilities")
        .and_then(|v| v.as_object())
        .or_else(|| val.as_object())
    else {
        return Vec::new();
    };
    obj.iter()
        .take(64)
        .map(|(k, v)| {
            let enabled = v
                .as_bool()
                .or_else(|| v.get("enabled").and_then(|b| b.as_bool()))
                .unwrap_or(false);
            let status = if enabled { "ON" } else { "OFF" }.to_owned();
            let detail = v
                .get("detail")
                .or_else(|| v.get("mode"))
                .and_then(|s| s.as_str())
                .unwrap_or(if enabled { "available" } else { "disabled" })
                .to_owned();
            CapabilityBadge {
                name: k.clone(),
                status,
                detail,
            }
        })
        .collect()
}

#[must_use]
pub fn parse_marketplace_catalog_json(raw: &str) -> Vec<MarketplaceCatalogItem> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("items")
        .or_else(|| val.get("catalog"))
        .and_then(|v| v.as_array())
        .or_else(|| val.as_array());
    let Some(items) = arr else {
        return Vec::new();
    };
    items
        .iter()
        .take(200)
        .filter_map(|item| {
            let id = item.get("id").and_then(|v| v.as_str())?.to_owned();
            let name = item
                .get("name")
                .or_else(|| item.get("title"))
                .and_then(|v| v.as_str())
                .unwrap_or(&id)
                .to_owned();
            let kind = item
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("extension")
                .to_owned();
            let source = item
                .get("source")
                .and_then(|v| v.as_str())
                .unwrap_or("registry")
                .to_owned();
            let version = item
                .get("version")
                .and_then(|v| v.as_str())
                .unwrap_or("0.0.0")
                .to_owned();
            let summary = item
                .get("summary")
                .or_else(|| item.get("description"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned();
            Some(MarketplaceCatalogItem {
                id,
                name,
                kind,
                source,
                version,
                summary,
            })
        })
        .collect()
}

#[must_use]
pub fn parse_installed_skills_json(raw: &str) -> Vec<InstalledSkillItem> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("skills")
        .or_else(|| val.get("items"))
        .and_then(|v| v.as_array())
        .or_else(|| val.as_array());
    let Some(items) = arr else {
        return Vec::new();
    };
    items
        .iter()
        .take(200)
        .filter_map(|item| {
            let id = item
                .get("id")
                .or_else(|| item.get("skill_id"))
                .and_then(|v| v.as_str())?
                .to_owned();
            let name = item
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or(&id)
                .to_owned();
            let version = item
                .get("version")
                .and_then(|v| v.as_str())
                .unwrap_or("1.0.0")
                .to_owned();
            let enabled = item
                .get("enabled")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            let status = item
                .get("status")
                .and_then(|v| v.as_str())
                .unwrap_or(if enabled { "enabled" } else { "disabled" })
                .to_owned();
            Some(InstalledSkillItem {
                id,
                name,
                version,
                enabled,
                status,
            })
        })
        .collect()
}

#[must_use]
pub fn parse_mcp_providers_json(raw: &str) -> Vec<McpProviderItem> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("providers")
        .or_else(|| val.get("items"))
        .and_then(|v| v.as_array())
        .or_else(|| val.as_array());
    let Some(items) = arr else {
        return Vec::new();
    };
    items
        .iter()
        .take(200)
        .filter_map(|item| {
            let id = item
                .get("id")
                .or_else(|| item.get("provider_id"))
                .and_then(|v| v.as_str())?
                .to_owned();
            let name = item
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or(&id)
                .to_owned();
            let endpoint = item
                .get("endpoint")
                .or_else(|| item.get("url"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned();
            let enabled = item
                .get("enabled")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            let approved = item
                .get("approved")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let status = item
                .get("status")
                .and_then(|v| v.as_str())
                .unwrap_or("registered")
                .to_owned();
            Some(McpProviderItem {
                id,
                name,
                endpoint,
                enabled,
                approved,
                status,
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::WebAppController;

    #[test]
    fn workspace_hub_renders_all_tabs_and_11_console_subtabs() {
        let ws = ProductWorkspaceState {
            active_tab: WorkspaceTab::Console,
            ..Default::default()
        };
        let html = render_workspace_hub_html("ws-prod", 2, 1, "Dark", &ws);
        assert!(html.contains(r#"data-workspace-tab="settings""#));
        assert!(html.contains(r#"data-workspace-tab="console""#));
        assert!(html.contains(r#"data-workspace-tab="marketplace""#));
        assert!(html.contains(r#"data-workspace-tab="multimodal""#));
        for sub in ALL_CONSOLE_SUBTABS {
            let needle = format!(r#"data-console-subtab="{}""#, sub.as_str());
            assert!(html.contains(&needle), "missing subtab {}", sub.as_str());
        }
        assert!(!html.contains("style="), "strict CSP forbids inline style");
    }

    #[test]
    fn legacy_url_query_routes_classic_console_and_safe_mode() {
        let mut ctrl = WebAppController::new();
        let _ = ctrl.apply_legacy_url_query("?ui=classic&tab=console&sub=device&safe_mode=1");
        assert!(ctrl.state.workspace.safe_start.safe_mode);
        assert_eq!(ctrl.state.workspace.active_tab, WorkspaceTab::Console);
        assert_eq!(
            ctrl.state.workspace.active_console_sub_tab,
            ConsoleSubTab::Device
        );
        let html = ctrl.render_workspace_body_html();
        assert!(html.contains("data-console-device-estop"));
        assert!(html.contains("Safe-Start"));
    }

    #[test]
    fn parsers_handle_real_backend_shapes() {
        let tasks =
            parse_console_tasks_json(r#"{"tasks":[{"id":"t1","goal":"Build","state":"RUNNING"}]}"#);
        assert_eq!(tasks.len(), 1);
        assert_eq!(tasks[0].id, "t1");
        assert_eq!(tasks[0].state, "RUNNING");

        let caps = parse_capabilities_json(
            r#"{"capabilities":{"browser":{"enabled":true,"detail":"ready"}}}"#,
        );
        assert_eq!(caps.len(), 1);
        assert_eq!(caps[0].status, "ON");

        let cat = parse_marketplace_catalog_json(
            r#"{"items":[{"id":"ext1","name":"Ext 1","kind":"skill","version":"1.2.0"}]}"#,
        );
        assert_eq!(cat.len(), 1);
        assert_eq!(cat[0].name, "Ext 1");
    }
}
