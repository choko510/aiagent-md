//! Unified Agent Console renderer & parsers across all 11 sub-tabs:
//! Tasks & Approvals, Memory & Policy, Browser Takeover, Automation & Notify,
//! Device Control, Web Extraction, Artifacts, Connectors, Intelligence,
//! Events & Webhooks, and Development / ntlint.

use client_core::product_workspace::{
    BrowserSessionItem, CampaignItem, ConnectorItem, ConsoleSubTab,
    ConsoleTaskSummary, DevCycleItem, DevProjectItem, DeviceSessionItem, EventDeliveryItem,
    EventSubscriptionItem, ExtractionRecordItem, GeneratedArtifactItem, IntelligenceReportItem,
    MemoryConsentItem, MemoryItem, NotificationBindingItem, NotificationOutboxItem,
    ProductWorkspaceState, RadarItem, TaskApprovalSummary, TaskDetailSnapshot,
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

/// Returns the canonical Backend GET route for a given [`ConsoleSubTab`].
#[must_use]
pub const fn console_subtab_route(sub: ConsoleSubTab) -> &'static str {
    match sub {
        ConsoleSubTab::Tasks => routes::ROUTE_TASKS,
        ConsoleSubTab::Memory => routes::ROUTE_MEMORY_CONSENTS,
        ConsoleSubTab::Browser => routes::ROUTE_BROWSER_SESSIONS,
        ConsoleSubTab::Automation => routes::ROUTE_CAMPAIGNS,
        ConsoleSubTab::Device => routes::ROUTE_DEVICES,
        ConsoleSubTab::Extraction => routes::ROUTE_WEB_EXTRACTION_ARTIFACTS,
        ConsoleSubTab::Artifacts => routes::ROUTE_ARTIFACTS_GENERATED,
        ConsoleSubTab::Connectors => routes::ROUTE_CONNECTORS,
        ConsoleSubTab::Intelligence => routes::ROUTE_INTELLIGENCE_STATUS,
        ConsoleSubTab::Events => routes::ROUTE_EVENTS_SUBSCRIPTIONS,
        ConsoleSubTab::Development => routes::ROUTE_DEVELOPMENT_PROJECTS,
    }
}

#[must_use]
pub fn render_console_tab_html(ws: &ProductWorkspaceState) -> String {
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
        ConsoleSubTab::Tasks => render_tasks_subtab(ws),
        ConsoleSubTab::Memory => render_memory_subtab(ws),
        ConsoleSubTab::Browser => render_browser_subtab(ws),
        ConsoleSubTab::Automation => render_automation_subtab(ws),
        ConsoleSubTab::Device => render_device_subtab(ws),
        ConsoleSubTab::Extraction => render_extraction_subtab(ws),
        ConsoleSubTab::Artifacts => render_artifacts_subtab(ws),
        ConsoleSubTab::Connectors => render_connectors_subtab(ws),
        ConsoleSubTab::Intelligence => render_intelligence_subtab(ws),
        ConsoleSubTab::Events => render_events_subtab(ws),
        ConsoleSubTab::Development => render_development_subtab(ws),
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

fn render_tasks_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.console_tasks.is_empty() {
        rows.push_str("<li class=\"v8-muted\">タスクがありません。</li>");
    } else {
        for task in &ws.console_tasks {
            rows.push_str(&format!(
                "<li class=\"v8-task-row\" data-task-id=\"{id}\">\
                   <strong>{goal}</strong> <span>[{state}]</span> <small>(rev {rev}, {prof})</small>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"task_inspect\" data-target-id=\"{id}\">詳細</button>\
                   <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"pause\" data-task-id=\"{id}\">Pause</button>\
                   <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"resume\" data-task-id=\"{id}\">Resume</button>\
                   <button type=\"button\" class=\"v8-btn\" data-console-task-action=\"cancel\" data-task-id=\"{id}\">Cancel</button>\
                 </li>",
                id = escape_html(&task.id),
                goal = escape_html(&task.goal),
                state = escape_html(&task.state),
                rev = task.goal_revision,
                prof = escape_html(&task.profile),
            ));
        }
    }

    let detail_html = if let Some(ref det) = ws.selected_task_detail {
        let mut ap_rows = String::new();
        for ap in &det.pending_approvals {
            ap_rows.push_str(&format!(
                "<li data-approval-id=\"{aid}\"><strong>{atype}</strong> [{st}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"task_approval_decide\" data-target-id=\"{aid}\" data-extra=\"approve\" data-sha=\"{sha}\" data-rec-ver=\"{rv}\" data-goal-rev=\"{gr}\">承認</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-action=\"task_approval_decide\" data-target-id=\"{aid}\" data-extra=\"deny\" data-sha=\"{sha}\" data-rec-ver=\"{rv}\" data-goal-rev=\"{gr}\">却下</button>\
                 </li>",
                aid = escape_html(&ap.approval_id),
                atype = escape_html(&ap.action_type),
                st = escape_html(&ap.status),
                sha = escape_html(&ap.request_sha256),
                rv = ap.record_version,
                gr = ap.goal_revision,
            ));
        }
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-task-detail-card\" data-task-id=\"{tid}\">\
               <h4>Task Detail: {tid} [{st}] (rev {rev})</h4>\
               <p>{goal}</p>\
               <form id=\"v8-console-steer-task-form\" class=\"v8-inline-form\" data-task-id=\"{tid}\">\
                 <input id=\"v8-console-steer-input\" type=\"text\" placeholder=\"実行中タスクへ指示・Steerを入力...\" required />\
                 <button type=\"submit\" class=\"v8-btn\">Steer 送信</button>\
               </form>\
               <ul>{ap_rows}</ul>\
             </div>",
            tid = escape_html(&det.id),
            st = escape_html(&det.state),
            rev = det.goal_revision,
            goal = escape_html(&det.goal),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\">\
           <form id=\"v8-console-task-filter-form\" class=\"v8-inline-form\">\
             <input id=\"v8-console-task-search\" type=\"text\" value=\"{q}\" placeholder=\"タスク検索...\" />\
             <select id=\"v8-console-task-status\" aria-label=\"Task Status Filter\">\
               <option value=\"\">All States</option>\
               <option value=\"RUNNING\">RUNNING</option>\
               <option value=\"PAUSED\">PAUSED</option>\
               <option value=\"WAITING_APPROVAL\">WAITING_APPROVAL</option>\
               <option value=\"SUCCEEDED\">SUCCEEDED</option>\
               <option value=\"FAILED\">FAILED</option>\
               <option value=\"CANCELLED\">CANCELLED</option>\
             </select>\
             <button type=\"submit\" class=\"v8-btn\">絞り込み</button>\
           </form>\
           <form id=\"v8-console-create-task-form\" class=\"v8-inline-form\">\
             <input id=\"v8-console-task-goal\" type=\"text\" placeholder=\"新しいタスクの目標を入力...\" required />\
             <input id=\"v8-console-task-profile\" type=\"text\" placeholder=\"profile (default)\" />\
             <input id=\"v8-console-task-deadline\" type=\"text\" placeholder=\"deadline ISO8601 (任意)\" />\
             <button type=\"submit\" class=\"v8-btn\">タスク作成</button>\
           </form>\
           <ul class=\"v8-task-list\">{rows}</ul>\
           {detail_html}\
         </div>",
        q = escape_html(&ws.console_tasks_query),
    )
}

fn render_memory_subtab(ws: &ProductWorkspaceState) -> String {
    let mut mem_rows = String::new();
    if ws.memory_items.is_empty() {
        mem_rows.push_str("<li class=\"v8-muted\">メモリ項目がありません。タスクIDを指定して作成・取得できます。</li>");
    } else {
        for m in &ws.memory_items {
            mem_rows.push_str(&format!(
                "<li data-memory-id=\"{id}\">\
                   <strong>{ns}/{key}</strong> [{cls} / v{ver} / {st}] — {val}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"memory_revisions\" data-target-id=\"{id}\">履歴</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"memory_delete\" data-target-id=\"{id}\" data-confirm-title=\"メモリ削除確認\" data-confirm-detail=\"メモリ {key} を削除 (tombstone) しますか？\">削除</button>\
                 </li>",
                id = escape_html(&m.id),
                ns = escape_html(&m.namespace),
                key = escape_html(&m.key),
                cls = escape_html(&m.classification),
                ver = m.version,
                st = escape_html(&m.status),
                val = escape_html(&m.value_preview),
            ));
        }
    }

    let mut consent_rows = String::new();
    if ws.memory_consents.is_empty() {
        consent_rows.push_str("<li class=\"v8-muted\">同意レコードはありません。</li>");
    } else {
        for c in &ws.memory_consents {
            consent_rows.push_str(&format!(
                "<li data-consent-id=\"{id}\">\
                   <strong>{scope}</strong> — {state}\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"memory_consent_revoke\" data-target-id=\"{scope}\" data-confirm-title=\"同意撤回\" data-confirm-detail=\"{scope} へのメモリ共有同意を撤回しますか？\">撤回</button>\
                 </li>",
                id = escape_html(&c.id),
                scope = escape_html(&c.scope),
                state = if c.granted { "GRANTED" } else { "REVOKED" },
            ));
        }
    }

    let policy_note = ws
        .context_policy_summary
        .as_deref()
        .map(|s| format!("<p class=\"v8-muted\">Context Policy: {}</p>", escape_html(s)))
        .unwrap_or_default();

    format!(
        "<div class=\"v8-panel\" id=\"v8-memory-panel\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-ws-action=\"memory_reindex\" data-target-id=\"semantic\">Semantic Reindex 実行</button>\
           </div>\
           <h3>Consent Management</h3>\
           <form id=\"v8-memory-consent-form\" class=\"v8-inline-form\">\
             <input id=\"v8-memory-consent-recipient\" type=\"text\" placeholder=\"対象 recipient / scope\" required />\
             <button type=\"submit\" class=\"v8-btn\">同意を付与</button>\
           </form>\
           <ul class=\"v8-list\">{consent_rows}</ul>\
           <h3>Encrypted Task Memory</h3>\
           <form id=\"v8-memory-create-form\" class=\"v8-inline-form\">\
             <input id=\"v8-memory-task-id\" type=\"text\" placeholder=\"Task ID\" required />\
             <input id=\"v8-memory-key\" type=\"text\" placeholder=\"Key\" required />\
             <input id=\"v8-memory-value\" type=\"text\" placeholder=\"Content / Value\" required />\
             <button type=\"submit\" class=\"v8-btn\">メモリ作成</button>\
           </form>\
           <ul class=\"v8-list\">{mem_rows}</ul>\
           {policy_note}\
         </div>"
    )
}

fn render_browser_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.browser_sessions.is_empty() {
        rows.push_str("<li class=\"v8-muted\">アクティブなブラウザセッションはありません。</li>");
    } else {
        for s in &ws.browser_sessions {
            rows.push_str(&format!(
                "<li data-browser-session-id=\"{sid}\">\
                   <strong>{sid}</strong> [{st}] — {url}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"browser_takeover_start\" data-target-id=\"{sid}\">Takeover開始</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"browser_takeover_complete\" data-target-id=\"{sid}\">完了</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-action=\"browser_takeover_abort\" data-target-id=\"{sid}\">中断</button>\
                 </li>",
                sid = escape_html(&s.session_id),
                st = escape_html(&s.status),
                url = escape_html(&s.current_url),
            ));
        }
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-browser-panel\">\
           <h3>Browser Takeover Sessions</h3>\
           <p class=\"v8-muted\">Live Observe は既定で Fail-Closed (Hard-Off) です。Takeover 操作は明示的な認証・操作セッションでのみ開始します。</p>\
           <ul class=\"v8-list\">{rows}</ul>\
         </div>"
    )
}

fn render_automation_subtab(ws: &ProductWorkspaceState) -> String {
    let mut camp_rows = String::new();
    if ws.campaigns.is_empty() {
        camp_rows.push_str("<li class=\"v8-muted\">キャンペーンはありません。</li>");
    } else {
        for c in &ws.campaigns {
            camp_rows.push_str(&format!(
                "<li data-campaign-id=\"{id}\">\
                   <strong>{name}</strong> [{st}] {prog}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"campaign_pause\" data-target-id=\"{id}\">Pause</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"campaign_resume\" data-target-id=\"{id}\">Resume</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-action=\"campaign_cancel\" data-target-id=\"{id}\">Cancel</button>\
                 </li>",
                id = escape_html(&c.id),
                name = escape_html(&c.name),
                st = escape_html(&c.status),
                prog = escape_html(&c.progress),
            ));
        }
    }

    let mut bind_rows = String::new();
    if ws.notification_bindings.is_empty() {
        bind_rows.push_str("<li class=\"v8-muted\">通知バインディングはありません。</li>");
    } else {
        for b in &ws.notification_bindings {
            bind_rows.push_str(&format!(
                "<li data-binding-id=\"{id}\">\
                   <strong>{ch}</strong>: {tgt} [{st}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"notify_consent\" data-target-id=\"{id}\">同意</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"notify_optout\" data-target-id=\"{id}\">オプトアウト</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"notify_delete_binding\" data-target-id=\"{id}\" data-confirm-title=\"バインディング削除\" data-confirm-detail=\"通知先 {tgt} を削除しますか？\">削除</button>\
                 </li>",
                id = escape_html(&b.id),
                ch = escape_html(&b.channel_type),
                tgt = escape_html(&b.target),
                st = if b.enabled { "enabled" } else { "disabled" },
            ));
        }
    }

    let mut outbox_rows = String::new();
    for o in &ws.notification_outbox {
        outbox_rows.push_str(&format!(
            "<li><strong>{}</strong> [{}] — {}</li>",
            escape_html(&o.channel_type),
            escape_html(&o.status),
            escape_html(&o.summary),
        ));
    }

    format!(
        "<div class=\"v8-panel\" id=\"v8-automation-panel\">\
           <h3>Campaigns</h3>\
           <form id=\"v8-campaign-create-form\" class=\"v8-inline-form\">\
             <input id=\"v8-campaign-name\" type=\"text\" placeholder=\"キャンペーン名\" required />\
             <input id=\"v8-campaign-goal\" type=\"text\" placeholder=\"目標 / テンプレート\" required />\
             <button type=\"submit\" class=\"v8-btn\">キャンペーン作成</button>\
           </form>\
           <ul class=\"v8-list\">{camp_rows}</ul>\
           <h3>Notification Bindings &amp; Dispatch</h3>\
           <form id=\"v8-notify-binding-form\" class=\"v8-inline-form\">\
             <select id=\"v8-notify-channel\" aria-label=\"Channel\">\
               <option value=\"webhook\">webhook</option>\
               <option value=\"email\">email</option>\
               <option value=\"slack\">slack</option>\
             </select>\
             <input id=\"v8-notify-target\" type=\"text\" placeholder=\"通知先 (URL / アドレス)\" required />\
             <button type=\"submit\" class=\"v8-btn\">バインディング作成</button>\
           </form>\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-ws-action=\"notify_dispatch\" data-target-id=\"pending\">未送信通知をDispatch</button>\
           </div>\
           <ul class=\"v8-list\">{bind_rows}</ul>\
           <h4>Outbox ({})</h4>\
           <ul class=\"v8-list\">{outbox_rows}</ul>\
         </div>",
        ws.notification_outbox.len(),
    )
}

fn render_device_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.device_sessions.is_empty() {
        rows.push_str("<li class=\"v8-muted\">ペアリング済みデバイスはありません。</li>");
    } else {
        for d in &ws.device_sessions {
            rows.push_str(&format!(
                "<li data-device-id=\"{id}\">\
                   <strong>{name}</strong> [{st}] (Consent: {consent})\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"device_consent\" data-target-id=\"{id}\">同意付与</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"device_pause\" data-target-id=\"{id}\">Pause</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"device_resume\" data-target-id=\"{id}\">Resume</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"device_revoke\" data-target-id=\"{id}\" data-confirm-title=\"デバイス失効\" data-confirm-detail=\"デバイス {name} を失効しますか？\">失効</button>\
                 </li>",
                id = escape_html(&d.session_id),
                name = escape_html(&d.device_name),
                st = escape_html(&d.status),
                consent = if d.consent_granted { "YES" } else { "NO" },
            ));
        }
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-device-panel\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-emergency-stop\" data-console-device-estop=\"1\">デバイス緊急停止</button>\
           </div>\
           <form id=\"v8-device-pair-form\" class=\"v8-inline-form\">\
             <input id=\"v8-device-name\" type=\"text\" placeholder=\"デバイス名 (例: MacBook-Pro)\" required />\
             <button type=\"submit\" class=\"v8-btn\">ペアリング開始</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
         </div>"
    )
}

fn render_extraction_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.extraction_records.is_empty() {
        rows.push_str("<li class=\"v8-muted\">Web抽出アーティファクトはありません。</li>");
    } else {
        for r in &ws.extraction_records {
            rows.push_str(&format!(
                "<li data-extraction-id=\"{id}\">\
                   <strong>{url}</strong> [{st}] — {sum}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"extraction_run\" data-target-id=\"{id}\">抽出実行</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"extraction_revoke\" data-target-id=\"{id}\" data-confirm-title=\"抽出データ失効\" data-confirm-detail=\"抽出アーティファクト {id} を失効しますか？\">失効</button>\
                 </li>",
                id = escape_html(&r.extraction_id),
                url = escape_html(&r.url),
                st = escape_html(&r.status),
                sum = escape_html(&r.summary),
            ));
        }
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-extraction-panel\">\
           <h3>Web Extraction</h3>\
           <form id=\"v8-extraction-form\" class=\"v8-inline-form\">\
             <input id=\"v8-extraction-url\" type=\"url\" placeholder=\"抽出対象URL (https://...)\" required />\
             <button type=\"submit\" class=\"v8-btn\">アーティファクト登録</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
         </div>"
    )
}

fn render_artifacts_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.generated_artifacts.is_empty() {
        rows.push_str("<li class=\"v8-muted\">生成済みアーティファクトはありません。</li>");
    } else {
        for a in &ws.generated_artifacts {
            rows.push_str(&format!(
                "<li data-artifact-id=\"{id}\">\
                   <strong>{title}</strong> ({kind} / v{ver}) [{st}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"artifact_preview\" data-target-id=\"{id}\">プレビュー</button>\
                   <a class=\"v8-btn\" href=\"/v1/artifacts/generated/{id}/download\" download>ダウンロード</a>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"artifact_delete\" data-target-id=\"{id}\" data-confirm-title=\"アーティファクト削除\" data-confirm-detail=\"{title} を削除しますか？\">削除</button>\
                 </li>",
                id = escape_html(&a.id),
                title = escape_html(&a.title),
                kind = escape_html(&a.kind),
                ver = a.version,
                st = escape_html(&a.status),
            ));
        }
    }

    let preview_html = if let Some(ref prev) = ws.selected_artifact_preview {
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-artifact-preview-card\" data-artifact-id=\"{aid}\">\
               <h4>Preview: {title} (v{ver}, {mime})</h4>\
               <pre class=\"v8-code-preview\">{body}</pre>\
               <form id=\"v8-artifact-revise-form\" class=\"v8-inline-form\" data-artifact-id=\"{aid}\">\
                 <input id=\"v8-artifact-revise-prompt\" type=\"text\" placeholder=\"改訂指示を入力...\" required />\
                 <button type=\"submit\" class=\"v8-btn\">改訂版を生成 (Revise)</button>\
               </form>\
             </div>",
            aid = escape_html(&prev.artifact_id),
            title = escape_html(&prev.title),
            ver = prev.version,
            mime = escape_html(&prev.mime_type),
            body = escape_html(&prev.content),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-artifacts-panel\">\
           <h3>Artifact Generator</h3>\
           <form id=\"v8-artifact-generate-form\" class=\"v8-inline-form\">\
             <input id=\"v8-artifact-title\" type=\"text\" placeholder=\"タイトル\" required />\
             <select id=\"v8-artifact-kind\" aria-label=\"Artifact Kind\">\
               <option value=\"html\">HTML Report</option>\
               <option value=\"pdf\">PDF</option>\
               <option value=\"docx\">DOCX</option>\
               <option value=\"xlsx\">XLSX</option>\
               <option value=\"pptx\">PPTX</option>\
               <option value=\"svg\">SVG</option>\
               <option value=\"png\">PNG</option>\
             </select>\
             <input id=\"v8-artifact-prompt\" type=\"text\" placeholder=\"生成内容 / プロンプト\" required />\
             <button type=\"submit\" class=\"v8-btn\">アーティファクト生成</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
           {preview_html}\
         </div>"
    )
}

fn render_connectors_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.connectors.is_empty() {
        rows.push_str("<li class=\"v8-muted\">コネクタプロバイダはありません。</li>");
    } else {
        for c in &ws.connectors {
            let toggle_action = if c.enabled {
                "connector_disable"
            } else {
                "connector_enable"
            };
            let toggle_label = if c.enabled { "無効化" } else { "有効化" };
            rows.push_str(&format!(
                "<li data-connector-id=\"{id}\">\
                   <strong>{name}</strong> ({ctype} / {auth}) [{st}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"connector_review\" data-target-id=\"{id}\">Review</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"connector_activate\" data-target-id=\"{id}\">Activate</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"connector_publish\" data-target-id=\"{id}\">Publish</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"{toggle_action}\" data-target-id=\"{id}\">{toggle_label}</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"connector_test\" data-target-id=\"{id}\">Test</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"connector_oauth_start\" data-target-id=\"{id}\">OAuth</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"connector_revoke\" data-target-id=\"{id}\" data-confirm-title=\"コネクタ失効\" data-confirm-detail=\"コネクタ {name} を失効しますか？\">失効</button>\
                 </li>",
                id = escape_html(&c.id),
                name = escape_html(&c.name),
                ctype = escape_html(&c.connector_type),
                auth = escape_html(&c.auth_mode),
                st = escape_html(&c.status),
            ));
        }
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-connectors-panel\">\
           <h3>Connectors</h3>\
           <form id=\"v8-connector-create-form\" class=\"v8-inline-form\">\
             <input id=\"v8-connector-name\" type=\"text\" placeholder=\"コネクタ名\" required />\
             <input id=\"v8-connector-url\" type=\"url\" placeholder=\"Base URL (https://...)\" required />\
             <select id=\"v8-connector-auth\" aria-label=\"Auth Mode\">\
               <option value=\"api_key\">API Key</option>\
               <option value=\"oauth2_pkce\">OAuth2 PKCE</option>\
               <option value=\"none\">None</option>\
             </select>\
             <button type=\"submit\" class=\"v8-btn\">マニフェストをステージ</button>\
           </form>\
           <form id=\"v8-connector-apikey-form\" class=\"v8-inline-form\">\
             <input id=\"v8-connector-cred-id\" type=\"text\" placeholder=\"Provider ID\" required />\
             <input id=\"v8-connector-cred-secret\" type=\"password\" autocomplete=\"off\" placeholder=\"API Key (送信後即消去)\" required />\
             <button type=\"submit\" class=\"v8-btn\">API Key登録</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
         </div>"
    )
}

fn render_intelligence_subtab(ws: &ProductWorkspaceState) -> String {
    let mut r_rows = String::new();
    if ws.intelligence_reports.is_empty() {
        r_rows.push_str("<li class=\"v8-muted\">分析レポートはまだありません。</li>");
    } else {
        for r in &ws.intelligence_reports {
            r_rows.push_str(&format!(
                "<li data-analysis-id=\"{id}\">\
                   <strong>{title}</strong> [{sev} / {st}] — {sum}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"intelligence_override\" data-target-id=\"{id}\">Override</button>\
                 </li>",
                id = escape_html(&r.id),
                title = escape_html(&r.title),
                sev = escape_html(&r.severity),
                st = escape_html(&r.status),
                sum = escape_html(&r.summary),
            ));
        }
    }
    let mut radar_rows = String::new();
    for item in &ws.radar_items {
        radar_rows.push_str(&format!(
            "<li><strong>{}</strong> [{}] (score: {})</li>",
            escape_html(&item.topic),
            escape_html(&item.status),
            escape_html(&item.score),
        ));
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-intelligence-panel\">\
           <h3>Intelligence &amp; Radar</h3>\
           <form id=\"v8-intelligence-analyze-form\" class=\"v8-inline-form\">\
             <input id=\"v8-intelligence-query\" type=\"text\" placeholder=\"分析対象トピック / クエリ\" required />\
             <button type=\"submit\" class=\"v8-btn\">Analyze 実行</button>\
           </form>\
           <form id=\"v8-intelligence-radar-form\" class=\"v8-inline-form\">\
             <input id=\"v8-intelligence-radar-topic\" type=\"text\" placeholder=\"Radar 監視計画トピック\" required />\
             <button type=\"submit\" class=\"v8-btn\">Radar Plan 作成</button>\
           </form>\
           <h4>Analyses</h4><ul class=\"v8-list\">{r_rows}</ul>\
           <h4>Radar</h4><ul class=\"v8-list\">{radar_rows}</ul>\
         </div>"
    )
}

fn render_events_subtab(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.event_subscriptions.is_empty() {
        rows.push_str("<li class=\"v8-muted\">イベント購読はありません。</li>");
    } else {
        for s in &ws.event_subscriptions {
            let toggle_action = if s.enabled {
                "event_pause"
            } else {
                "event_resume"
            };
            let toggle_label = if s.enabled { "Pause" } else { "Resume" };
            rows.push_str(&format!(
                "<li data-event-sub-id=\"{id}\">\
                   <strong>{url}</strong> [{st}] ({types})\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"event_dry_run\" data-target-id=\"{id}\">Dry-Run</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"{toggle_action}\" data-target-id=\"{id}\">{toggle_label}</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"event_rotate_secret\" data-target-id=\"{id}\" data-confirm-title=\"シークレットローテーション\" data-confirm-detail=\"Webhook {id} の署名シークレットを再生成しますか？\">Rotate Secret</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"event_delete\" data-target-id=\"{id}\" data-confirm-title=\"購読削除\" data-confirm-detail=\"Webhook購読 {id} を削除しますか？\">削除</button>\
                 </li>",
                id = escape_html(&s.id),
                url = escape_html(&s.target_url),
                st = escape_html(&s.status),
                types = escape_html(&s.event_types.join(", ")),
            ));
        }
    }
    let mut del_rows = String::new();
    for d in &ws.event_deliveries {
        del_rows.push_str(&format!(
            "<li><strong>{}</strong> [{}] HTTP {} ({})</li>",
            escape_html(&d.event_type),
            escape_html(&d.status),
            d.http_status
                .map(|c| c.to_string())
                .unwrap_or_else(|| "-".to_owned()),
            escape_html(&d.created_at),
        ));
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-events-panel\">\
           <h3>Event Subscriptions &amp; Webhooks</h3>\
           <form id=\"v8-event-sub-form\" class=\"v8-inline-form\">\
             <input id=\"v8-event-target-url\" type=\"url\" placeholder=\"Webhook URL (https://...)\" required />\
             <input id=\"v8-event-types\" type=\"text\" placeholder=\"イベント種別 (例: task.completed,approval.requested)\" required />\
             <button type=\"submit\" class=\"v8-btn\">購読を作成</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
           <h4>Deliveries</h4><ul class=\"v8-list\">{del_rows}</ul>\
         </div>"
    )
}

fn render_development_subtab(ws: &ProductWorkspaceState) -> String {
    let mut proj_rows = String::new();
    if ws.dev_projects.is_empty() {
        proj_rows.push_str("<li class=\"v8-muted\">開発プロジェクトはありません。</li>");
    } else {
        for p in &ws.dev_projects {
            proj_rows.push_str(&format!(
                "<li data-dev-project-id=\"{id}\">\
                   <strong>{name}</strong> ({repo}) [{st}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"dev_start_cycle\" data-target-id=\"{id}\">サイクル開始</button>\
                 </li>",
                id = escape_html(&p.id),
                name = escape_html(&p.name),
                repo = escape_html(&p.repo_url),
                st = escape_html(&p.status),
            ));
        }
    }
    let mut cyc_rows = String::new();
    for c in &ws.dev_cycles {
        cyc_rows.push_str(&format!(
            "<li data-dev-cycle-id=\"{id}\">\
               <strong>{id}</strong> [{st}] — {sum}\
               <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-action=\"dev_stop_cycle\" data-target-id=\"{id}\">停止</button>\
             </li>",
            id = escape_html(&c.id),
            st = escape_html(&c.status),
            sum = escape_html(&c.summary),
        ));
    }
    format!(
        "<div class=\"v8-panel\" id=\"v8-development-panel\">\
           <h3>Development / ntlint Projects</h3>\
           <form id=\"v8-dev-project-form\" class=\"v8-inline-form\">\
             <input id=\"v8-dev-project-name\" type=\"text\" placeholder=\"プロジェクト名\" required />\
             <input id=\"v8-dev-project-repo\" type=\"text\" placeholder=\"リポジトリURL (https://...)\" required />\
             <button type=\"submit\" class=\"v8-btn\">プロジェクト作成</button>\
           </form>\
           <ul class=\"v8-list\">{proj_rows}</ul>\
           <h4>Cycles</h4><ul class=\"v8-list\">{cyc_rows}</ul>\
         </div>"
    )
}

// ============================================================================
// Typed Parsers for Console Subtabs
// ============================================================================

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
                .get("goalSummary")
                .or_else(|| item.get("goal"))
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

fn parse_i64_or_str(obj: &serde_json::Value, camel: &str, snake: &str) -> Option<i64> {
    obj.get(camel)
        .or_else(|| obj.get(snake))
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse::<i64>().ok())))
}

#[must_use]
pub fn parse_task_detail_json(raw: &str) -> Option<TaskDetailSnapshot> {
    let val = serde_json::from_str::<serde_json::Value>(raw).ok()?;
    let t = val.get("task").unwrap_or(&val);
    let id = t
        .get("id")
        .or_else(|| t.get("task_id"))
        .and_then(|v| v.as_str())?
        .to_owned();
    let approvals = t
        .get("pending_approvals")
        .or_else(|| val.get("approvals"))
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|a| {
                    Some(TaskApprovalSummary {
                        approval_id: a
                            .get("approval_id")
                            .or_else(|| a.get("id"))
                            .and_then(|v| v.as_str())?
                            .to_owned(),
                        task_id: id.clone(),
                        action_type: a
                            .get("action_type")
                            .or_else(|| a.get("summary"))
                            .or_else(|| a.get("tool"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("approval")
                            .to_owned(),
                        status: a
                            .get("status")
                            .or_else(|| a.get("decision"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("PENDING")
                            .to_owned(),
                        request_sha256: a
                            .get("requestSha256")
                            .or_else(|| a.get("request_sha256"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        record_version: parse_i64_or_str(a, "recordVersion", "record_version")
                            .unwrap_or(1),
                        goal_revision: parse_i64_or_str(a, "goalRevision", "goal_revision")
                            .unwrap_or(1),
                    })
                })
                .collect()
        })
        .unwrap_or_default();
    Some(TaskDetailSnapshot {
        id,
        goal: t
            .get("goalText")
            .or_else(|| t.get("goal"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_owned(),
        state: t
            .get("state")
            .or_else(|| t.get("status"))
            .and_then(|v| v.as_str())
            .unwrap_or("UNKNOWN")
            .to_owned(),
        profile: t
            .get("profile")
            .and_then(|v| v.as_str())
            .unwrap_or("default")
            .to_owned(),
        model: t.get("model").and_then(|v| v.as_str()).map(ToOwned::to_owned),
        goal_revision: parse_i64_or_str(t, "goalRevision", "goal_revision").unwrap_or(1),
        deadline_at: t
            .get("deadlineAt")
            .or_else(|| t.get("deadline_at"))
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
        output_summary: t
            .get("output_summary")
            .or_else(|| val.pointer("/run/result"))
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
        error: t
            .get("error")
            .or_else(|| val.pointer("/run/errorCode"))
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
        pending_approvals: approvals,
    })
}

pub fn apply_console_subtab_payload(ws: &mut ProductWorkspaceState, sub: ConsoleSubTab, raw: &str) {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return;
    };
    let arr_of = |keys: &[&str]| -> Vec<serde_json::Value> {
        for k in keys {
            if let Some(a) = val.get(*k).and_then(|v| v.as_array()) {
                return a.clone();
            }
        }
        val.as_array().cloned().unwrap_or_default()
    };

    match sub {
        ConsoleSubTab::Tasks => {
            ws.console_tasks = parse_console_tasks_json(raw);
            ws.console_tasks_next_cursor = val
                .get("next_cursor")
                .or_else(|| val.get("nextCursor"))
                .and_then(|v| v.as_str())
                .map(ToOwned::to_owned);
        }
        ConsoleSubTab::Memory => {
            ws.memory_consents = arr_of(&["consents", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let scope = v
                        .get("recipient")
                        .or_else(|| v.get("scope"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(MemoryConsentItem {
                        id: v
                            .get("id")
                            .and_then(|x| x.as_str())
                            .unwrap_or(&scope)
                            .to_owned(),
                        scope,
                        granted: v
                            .get("granted")
                            .or_else(|| v.get("active"))
                            .and_then(|x| x.as_bool())
                            .unwrap_or(true),
                        updated_at: v
                            .get("updated_at")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                    })
                })
                .collect();
            let mems = arr_of(&["memories", "memory_items"]);
            if !mems.is_empty() {
                ws.memory_items = mems
                    .into_iter()
                    .take(100)
                    .filter_map(|v| {
                        let id = v
                            .get("id")
                            .or_else(|| v.get("memory_id"))
                            .and_then(|x| x.as_str())?
                            .to_owned();
                        Some(MemoryItem {
                            id,
                            namespace: v
                                .get("namespace")
                                .and_then(|x| x.as_str())
                                .unwrap_or("default")
                                .to_owned(),
                            key: v
                                .get("key")
                                .and_then(|x| x.as_str())
                                .unwrap_or("entry")
                                .to_owned(),
                            value_preview: v
                                .get("value")
                                .or_else(|| v.get("content"))
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .chars()
                                .take(160)
                                .collect(),
                            classification: v
                                .get("classification")
                                .and_then(|x| x.as_str())
                                .unwrap_or("internal")
                                .to_owned(),
                            status: v
                                .get("status")
                                .and_then(|x| x.as_str())
                                .unwrap_or("active")
                                .to_owned(),
                            version: v.get("version").and_then(|x| x.as_i64()).unwrap_or(1),
                        })
                    })
                    .collect();
            }
        }
        ConsoleSubTab::Browser => {
            ws.browser_sessions = arr_of(&["sessions", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let sid = v
                        .get("session_id")
                        .or_else(|| v.get("sessionId"))
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(BrowserSessionItem {
                        session_id: sid,
                        task_id: v
                            .get("task_id")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        status: v
                            .get("status")
                            .or_else(|| v.get("state"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("OPEN")
                            .to_owned(),
                        current_url: v
                            .get("current_url")
                            .or_else(|| v.get("url"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        takeover_active: v
                            .get("takeover_active")
                            .and_then(|x| x.as_bool())
                            .unwrap_or(false),
                    })
                })
                .collect();
        }
        ConsoleSubTab::Automation => {
            ws.campaigns = arr_of(&["campaigns", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("id")
                        .or_else(|| v.get("campaign_id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(CampaignItem {
                        id: id.clone(),
                        name: v
                            .get("name")
                            .or_else(|| v.get("title"))
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        status: v
                            .get("status")
                            .or_else(|| v.get("state"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("ACTIVE")
                            .to_owned(),
                        progress: v
                            .get("progress")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                    })
                })
                .collect();
            let bindings = arr_of(&["bindings"]);
            if !bindings.is_empty() {
                ws.notification_bindings = bindings
                    .into_iter()
                    .take(100)
                    .filter_map(|v| {
                        let id = v
                            .get("id")
                            .or_else(|| v.get("binding_id"))
                            .and_then(|x| x.as_str())?
                            .to_owned();
                        Some(NotificationBindingItem {
                            id,
                            channel_type: v
                                .get("channel_type")
                                .or_else(|| v.get("channel"))
                                .and_then(|x| x.as_str())
                                .unwrap_or("webhook")
                                .to_owned(),
                            target: v
                                .get("target")
                                .or_else(|| v.get("destination"))
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                            enabled: v
                                .get("enabled")
                                .and_then(|x| x.as_bool())
                                .unwrap_or(true),
                        })
                    })
                    .collect();
            }
            let outbox = arr_of(&["notifications", "outbox"]);
            if !outbox.is_empty() {
                ws.notification_outbox = outbox
                    .into_iter()
                    .take(100)
                    .filter_map(|v| {
                        Some(NotificationOutboxItem {
                            id: v.get("id").and_then(|x| x.as_str())?.to_owned(),
                            channel_type: v
                                .get("channel")
                                .and_then(|x| x.as_str())
                                .unwrap_or("webhook")
                                .to_owned(),
                            status: v
                                .get("status")
                                .and_then(|x| x.as_str())
                                .unwrap_or("PENDING")
                                .to_owned(),
                            summary: v
                                .get("title")
                                .or_else(|| v.get("body"))
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                            created_at: v
                                .get("created_at")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                        })
                    })
                    .collect();
            }

        }
        ConsoleSubTab::Device => {
            ws.device_sessions = arr_of(&["devices", "sessions", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("device_id")
                        .or_else(|| v.get("deviceId"))
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(DeviceSessionItem {
                        session_id: id.clone(),
                        device_name: v
                            .get("name")
                            .or_else(|| v.get("device_name"))
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("PAIRED")
                            .to_owned(),
                        consent_granted: v
                            .get("consent_granted")
                            .and_then(|x| x.as_bool())
                            .unwrap_or(false),
                        paused: v.get("paused").and_then(|x| x.as_bool()).unwrap_or(false),
                    })
                })
                .collect();
        }
        ConsoleSubTab::Extraction => {
            ws.extraction_records = arr_of(&["artifacts", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("artifact_id")
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(ExtractionRecordItem {
                        extraction_id: id,
                        url: v
                            .get("url")
                            .or_else(|| v.get("source_url"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("ADMITTED")
                            .to_owned(),
                        summary: v
                            .get("summary")
                            .or_else(|| v.get("title"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        created_at: v
                            .get("createdAt")
                            .or_else(|| v.get("created_at"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                    })
                })
                .collect();
        }
        ConsoleSubTab::Artifacts => {
            ws.generated_artifacts = arr_of(&["artifacts", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("artifactId")
                        .or_else(|| v.get("artifact_id"))
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(GeneratedArtifactItem {
                        id: id.clone(),
                        title: v
                            .get("title")
                            .or_else(|| v.get("fileName"))
                            .or_else(|| v.get("filename"))
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        kind: v
                            .get("kind")
                            .or_else(|| v.get("format"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("markdown")
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("READY")
                            .to_owned(),
                        version: v.get("version").and_then(|x| x.as_i64()).unwrap_or(1),
                        created_at: v
                            .get("createdAt")
                            .or_else(|| v.get("created_at"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                    })
                })
                .collect();
        }
        ConsoleSubTab::Connectors => {
            ws.connectors = arr_of(&["providers", "connectors", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("provider_id")
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(ConnectorItem {
                        id: id.clone(),
                        name: v
                            .get("name")
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        connector_type: v
                            .get("connector_type")
                            .or_else(|| v.get("kind"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("http")
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("staged")
                            .to_owned(),
                        enabled: v.get("enabled").and_then(|x| x.as_bool()).unwrap_or(false),
                        auth_mode: v
                            .get("auth_mode")
                            .and_then(|x| x.as_str())
                            .unwrap_or("api_key")
                            .to_owned(),
                    })
                })
                .collect();
        }
        ConsoleSubTab::Intelligence => {
            ws.intelligence_reports = arr_of(&["analyses", "mappings", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("id")
                        .or_else(|| v.get("analysis_id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(IntelligenceReportItem {
                        id: id.clone(),
                        title: v
                            .get("title")
                            .or_else(|| v.get("topic"))
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        severity: v
                            .get("severity")
                            .and_then(|x| x.as_str())
                            .unwrap_or("info")
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("completed")
                            .to_owned(),
                        summary: v
                            .get("summary")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                    })
                })
                .collect();
            let radar = arr_of(&["radar", "plans"]);
            if !radar.is_empty() {
                ws.radar_items = radar
                    .into_iter()
                    .take(50)
                    .filter_map(|v| {
                        let id = v.get("id").and_then(|x| x.as_str())?.to_owned();
                        Some(RadarItem {
                            id: id.clone(),
                            topic: v
                                .get("topic")
                                .and_then(|x| x.as_str())
                                .unwrap_or(&id)
                                .to_owned(),
                            score: v
                                .get("score")
                                .map(|x| x.to_string())
                                .unwrap_or_else(|| "-".to_owned()),
                            status: v
                                .get("status")
                                .and_then(|x| x.as_str())
                                .unwrap_or("active")
                                .to_owned(),
                        })
                    })
                    .collect();
            }
        }
        ConsoleSubTab::Events => {
            ws.event_subscriptions = arr_of(&["subscriptions", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("subscriptionId")
                        .or_else(|| v.get("subscription_id"))
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    let event_types = v
                        .get("eventTypes")
                        .or_else(|| v.get("event_types"))
                        .and_then(|x| x.as_array())
                        .map(|a| {
                            a.iter()
                                .filter_map(|e| e.as_str().map(ToOwned::to_owned))
                                .collect()
                        })
                        .unwrap_or_default();
                    Some(EventSubscriptionItem {
                        id,
                        target_url: v
                            .get("displayHint")
                            .or_else(|| v.get("providerStableIdentity"))
                            .or_else(|| v.get("target_url"))
                            .or_else(|| v.get("url"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        event_types,
                        enabled: v
                            .get("enabled")
                            .and_then(|x| x.as_bool())
                            .unwrap_or_else(|| v.get("status").and_then(|x| x.as_str()) != Some("paused")),
                        status: v
                            .get("status")
                            .or_else(|| v.get("state"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("active")
                            .to_owned(),
                    })
                })
                .collect();
            let dels = arr_of(&["deliveries"]);
            if !dels.is_empty() {
                ws.event_deliveries = dels
                    .into_iter()
                    .take(100)
                    .filter_map(|v| {
                        Some(EventDeliveryItem {
                            id: v.get("id").and_then(|x| x.as_str())?.to_owned(),
                            subscription_id: v
                                .get("subscription_id")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                            event_type: v
                                .get("event_type")
                                .and_then(|x| x.as_str())
                                .unwrap_or("event")
                                .to_owned(),
                            status: v
                                .get("status")
                                .and_then(|x| x.as_str())
                                .unwrap_or("delivered")
                                .to_owned(),
                            http_status: v
                                .get("http_status")
                                .and_then(|x| x.as_u64())
                                .and_then(|n| u16::try_from(n).ok()),
                            created_at: v
                                .get("created_at")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                        })
                    })
                    .collect();
            }
        }
        ConsoleSubTab::Development => {
            if val.get("cycles").is_none() || val.get("projects").is_some() {
            ws.dev_projects = arr_of(&["projects", "items"])
                .into_iter()
                .take(100)
                .filter_map(|v| {
                    let id = v
                        .get("projectId")
                        .or_else(|| v.get("project_id"))
                        .or_else(|| v.get("id"))
                        .and_then(|x| x.as_str())?
                        .to_owned();
                    Some(DevProjectItem {
                        id: id.clone(),
                        name: v
                            .get("name")
                            .and_then(|x| x.as_str())
                            .unwrap_or(&id)
                            .to_owned(),
                        repo_url: v
                            .get("repository")
                            .or_else(|| v.get("repo_url"))
                            .or_else(|| v.get("repository_url"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_owned(),
                        status: v
                            .get("status")
                            .and_then(|x| x.as_str())
                            .unwrap_or("active")
                            .to_owned(),
                    })
                })
                .collect();
            }
            let cycs = arr_of(&["cycles"]);
            if !cycs.is_empty() {
                ws.dev_cycles = cycs
                    .into_iter()
                    .take(100)
                    .filter_map(|v| {
                        let id = v
                            .get("cycle_id")
                            .or_else(|| v.get("id"))
                            .and_then(|x| x.as_str())?
                            .to_owned();
                        Some(DevCycleItem {
                            id,
                            project_id: v
                                .get("project_id")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                            status: v
                                .get("status")
                                .and_then(|x| x.as_str())
                                .unwrap_or("running")
                                .to_owned(),
                            summary: v
                                .get("summary")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_owned(),
                        })
                    })
                    .collect();
            }
        }
    }
}
