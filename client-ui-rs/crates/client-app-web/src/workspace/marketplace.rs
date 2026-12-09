//! Marketplace Catalog, Skill Ingestion/Staging/Approval/Install, Installed Skills Lifecycle,
//! and MCP Provider Management renderer & parsers.

use client_core::product_workspace::{
    InstalledSkillItem, MarketplaceCatalogItem, MarketplaceDetailSnapshot, McpProviderItem,
    ProductWorkspaceState, SkillIngestJobSnapshot, SkillVersionEntry, StagedSkillFileEntry,
};
use client_view_model::escape_html;

#[must_use]
pub fn render_marketplace_tab_html(ws: &ProductWorkspaceState) -> String {
    let catalog_section = render_catalog_section(ws);
    let ingest_section = render_skill_ingest_section(ws);
    let installed_section = render_installed_skills_section(ws);
    let mcp_section = render_mcp_providers_section(ws);

    format!(
        "<section id=\"v8-marketplace-view\" aria-label=\"Marketplace and Extensions\">\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-workspace-refresh=\"marketplace\">カタログ・拡張機能を再読込</button>\
           </div>\
           {catalog_section}\
           {ingest_section}\
           {installed_section}\
           {mcp_section}\
         </section>"
    )
}

fn render_catalog_section(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.marketplace_items.is_empty() {
        rows.push_str("<li class=\"v8-muted\">カタログ項目がありません。検索または再読込を実行してください。</li>");
    } else {
        for item in &ws.marketplace_items {
            rows.push_str(&format!(
                "<li class=\"v8-mkt-row\" data-mkt-item-id=\"{id}\">\
                   <strong>{name}</strong> <span>({kind} / {source} / v{ver})</span> — {summary}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mkt_detail\" data-target-id=\"{id}\">詳細</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mkt_stage_item\" data-target-id=\"{id}\">ステージ</button>\
                 </li>",
                id = escape_html(&item.id),
                name = escape_html(&item.name),
                kind = escape_html(&item.kind),
                source = escape_html(&item.source),
                ver = escape_html(&item.version),
                summary = escape_html(&item.summary),
            ));
        }
    }

    let pagination_html = if let Some(ref next_cur) = ws.marketplace_next_cursor {
        format!(
            "<div class=\"v8-pagination\">\
               <span>表示件数: {} / {}</span>\
               <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mkt_next_page\" data-target-id=\"{}\">次のページ</button>\
             </div>",
            ws.marketplace_items.len(),
            ws.marketplace_total.max(ws.marketplace_items.len()),
            escape_html(next_cur),
        )
    } else {
        String::new()
    };

    let detail_html = if let Some(ref det) = ws.selected_marketplace_detail {
        let caps = if det.capabilities.is_empty() {
            "none".to_owned()
        } else {
            det.capabilities.join(", ")
        };
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-mkt-detail-card\" data-detail-id=\"{id}\">\
               <h4>詳細: {name} (v{ver})</h4>\
               <p>{summary}</p>\
               <p class=\"v8-muted\">Source: {source} | Kind: {kind} | Capabilities: {caps}</p>\
               <div class=\"v8-toolbar\">\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mkt_stage_item\" data-target-id=\"{id}\">この項目をステージ</button>\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mkt_close_detail\" data-target-id=\"{id}\">閉じる</button>\
               </div>\
             </div>",
            id = escape_html(&det.id),
            name = escape_html(&det.name),
            ver = escape_html(&det.version),
            summary = escape_html(&det.summary),
            source = escape_html(&det.source),
            kind = escape_html(&det.kind),
            caps = escape_html(&caps),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-mkt-catalog-panel\">\
           <h3>Marketplace Catalog</h3>\
           <form id=\"v8-mkt-search-form\" class=\"v8-inline-form\">\
             <input id=\"v8-mkt-query\" type=\"text\" value=\"{q}\" placeholder=\"スキル・MCPを検索...\" />\
             <select id=\"v8-mkt-source\" aria-label=\"Source Filter\">\
               <option value=\"\">All Sources</option>\
               <option value=\"clawhub\">ClawHub</option>\
               <option value=\"github\">GitHub</option>\
               <option value=\"registry\">Registry</option>\
             </select>\
             <select id=\"v8-mkt-kind\" aria-label=\"Kind Filter\">\
               <option value=\"\">All Kinds</option>\
               <option value=\"skill\">Skill</option>\
               <option value=\"mcp\">MCP</option>\
             </select>\
             <button type=\"submit\" class=\"v8-btn\">検索</button>\
           </form>\
           <ul class=\"v8-list\">{rows}</ul>\
           {pagination_html}\
           {detail_html}\
         </div>",
        q = escape_html(&ws.marketplace_query),
    )
}

fn render_skill_ingest_section(ws: &ProductWorkspaceState) -> String {
    let job_html = if let Some(ref job) = ws.active_ingest_job {
        let stage_id = job.stage_id.as_deref().unwrap_or("");
        let approval_id = job.approval_id.as_deref().unwrap_or("");
        let risk = job.risk_level.as_deref().unwrap_or("unassessed");
        let err_line = job
            .error
            .as_deref()
            .map(|e| format!("<p class=\"v8-error\">Error: {}</p>", escape_html(e)))
            .unwrap_or_default();
        let release_actions = if !stage_id.is_empty() {
            format!(
                "<button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_list_files\" data-target-id=\"{sid}\">ファイル一覧</button>\
                 <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_approve\" data-target-id=\"{sid}\" data-confirm-title=\"スキル承認の確認\" data-confirm-detail=\"リリース {sid} を承認しますか？\">承認 (Approve)</button>\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_install_release\" data-target-id=\"{sid}\" data-approval-id=\"{aid}\">インストール</button>",
                sid = escape_html(stage_id),
                aid = escape_html(approval_id),
            )
        } else {
            String::new()
        };
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-skill-ingest-job\" data-job-id=\"{jid}\">\
               <p><strong>Ingest Job:</strong> {jid} [{status}] (Source: {src}, Risk: {risk})</p>\
               {err_line}\
               <div class=\"v8-toolbar\">\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_poll_job\" data-target-id=\"{jid}\">状態更新</button>\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_cancel_job\" data-target-id=\"{jid}\">キャンセル</button>\
                 {release_actions}\
               </div>\
             </div>",
            jid = escape_html(&job.job_id),
            status = escape_html(&job.status),
            src = escape_html(&job.source_type),
            risk = escape_html(risk),
        )
    } else {
        String::new()
    };

    let files_html = if ws.staged_files.is_empty() {
        String::new()
    } else {
        let release_id = ws
            .active_ingest_job
            .as_ref()
            .and_then(|j| j.stage_id.as_deref())
            .unwrap_or("");
        let mut items = String::new();
        for f in &ws.staged_files {
            items.push_str(&format!(
                "<li><code>{}</code> ({} B)\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_preview_file\" data-target-id=\"{}\" data-extra=\"{}\">プレビュー</button>\
                 </li>",
                escape_html(&f.path),
                f.size_bytes,
                escape_html(release_id),
                escape_html(&f.path),
            ));
        }
        format!("<h4>Staged Files</h4><ul class=\"v8-list\">{items}</ul>")
    };

    let preview_html = if let Some(ref prev) = ws.selected_file_preview {
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-skill-file-preview\">\
               <h4>File Preview: <code>{}</code> {}</h4>\
               <pre class=\"v8-code-preview\">{}</pre>\
             </div>",
            escape_html(&prev.path),
            if prev.truncated { "(truncated)" } else { "" },
            escape_html(&prev.content),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-skill-ingest-panel\">\
           <h3>Skill Ingestion &amp; Staging</h3>\
           <form id=\"v8-skill-stage-github-form\" class=\"v8-inline-form\">\
             <input id=\"v8-skill-github-url\" type=\"url\" placeholder=\"GitHub リポジトリURL (https://github.com/org/repo)\" required />\
             <input id=\"v8-skill-github-ref\" type=\"text\" placeholder=\"ref / commit SHA (任意)\" />\
             <button type=\"submit\" class=\"v8-btn\">GitHubからステージ</button>\
           </form>\
           <form id=\"v8-skill-stage-clawhub-form\" class=\"v8-inline-form\">\
             <input id=\"v8-skill-clawhub-slug\" type=\"text\" placeholder=\"ClawHub スキルID / slug\" required />\
             <input id=\"v8-skill-clawhub-ver\" type=\"text\" placeholder=\"バージョン (任意)\" />\
             <button type=\"submit\" class=\"v8-btn\">ClawHubからステージ</button>\
           </form>\
           <form id=\"v8-skill-stage-zip-form\" class=\"v8-inline-form\">\
             <input id=\"v8-skill-zip-file\" type=\"file\" accept=\".zip,application/zip\" aria-label=\"Skill ZIP archive\" />\
             <button type=\"submit\" class=\"v8-btn\">ZIPをアップロード・ステージ</button>\
           </form>\
           {job_html}\
           {files_html}\
           {preview_html}\
         </div>"
    )
}

fn render_installed_skills_section(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.installed_skills.is_empty() {
        rows.push_str("<li class=\"v8-muted\">インストール済みスキルはありません。</li>");
    } else {
        for sk in &ws.installed_skills {
            let toggle_action = if sk.enabled {
                "skill_disable"
            } else {
                "skill_enable"
            };
            let toggle_label = if sk.enabled { "無効化" } else { "有効化" };
            rows.push_str(&format!(
                "<li class=\"v8-skill-row\" data-skill-id=\"{id}\">\
                   <strong>{name}</strong> v{ver} [{status}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"{toggle_action}\" data-target-id=\"{id}\">{toggle_label}</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_update\" data-target-id=\"{id}\">更新</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_history\" data-target-id=\"{id}\">履歴</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_remove\" data-target-id=\"{id}\" data-confirm-title=\"スキル削除の確認\" data-confirm-detail=\"スキル {name} を削除しますか？\">削除</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"skill_revoke\" data-target-id=\"{id}\" data-confirm-title=\"スキル失効の確認\" data-confirm-detail=\"スキル {name} を即時失効させますか？\">失効 (Revoke)</button>\
                 </li>",
                id = escape_html(&sk.id),
                name = escape_html(&sk.name),
                ver = escape_html(&sk.version),
                status = escape_html(&sk.status),
            ));
        }
    }

    let history_html = if let Some(ref sid) = ws.selected_skill_id
        && !ws.skill_versions.is_empty()
    {
        let mut vrows = String::new();
        for v in &ws.skill_versions {
            vrows.push_str(&format!(
                "<li>v{} [{}] ({})\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_rollback\" data-target-id=\"{}\" data-extra=\"{}\" data-confirm-title=\"ロールバック確認\" data-confirm-detail=\"バージョン {} へロールバックしますか？\">ロールバック</button>\
                 </li>",
                escape_html(&v.version),
                escape_html(&v.status),
                escape_html(&v.installed_at),
                escape_html(sid),
                escape_html(&v.version),
                escape_html(&v.version),
            ));
        }
        format!(
            "<div class=\"v8-detail-card\" id=\"v8-skill-history-card\"><h4>Version History ({})</h4><ul class=\"v8-list\">{vrows}</ul></div>",
            escape_html(sid)
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-installed-skills-panel\">\
           <h3>Installed Skills</h3>\
           <ul class=\"v8-list\">{rows}</ul>\
           {history_html}\
         </div>"
    )
}

fn render_mcp_providers_section(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.mcp_providers.is_empty() {
        rows.push_str("<li class=\"v8-muted\">登録済みMCPプロバイダはありません。</li>");
    } else {
        for p in &ws.mcp_providers {
            let toggle_action = if p.enabled {
                "mcp_disable"
            } else {
                "mcp_enable"
            };
            let toggle_label = if p.enabled { "無効化" } else { "有効化" };
            rows.push_str(&format!(
                "<li class=\"v8-mcp-row\" data-mcp-id=\"{id}\">\
                   <strong>{name}</strong> ({ep}) [{status}]\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"mcp_approve\" data-target-id=\"{id}\" data-confirm-title=\"MCP承認\" data-confirm-detail=\"プロバイダ {name} を承認しますか？\">承認</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_pin\" data-target-id=\"{id}\">ピン留め</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"{toggle_action}\" data-target-id=\"{id}\">{toggle_label}</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_upgrade\" data-target-id=\"{id}\">アップグレード</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_select_cred\" data-target-id=\"{id}\">認証情報</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"mcp_revoke\" data-target-id=\"{id}\" data-confirm-title=\"MCP失効\" data-confirm-detail=\"プロバイダ {name} を失効しますか？\">失効</button>\
                 </li>",
                id = escape_html(&p.id),
                name = escape_html(&p.name),
                ep = escape_html(&p.endpoint),
                status = escape_html(&p.status),
            ));
        }
    }

    let discovered_html = if ws.mcp_discovered_tools.is_empty() {
        String::new()
    } else {
        let tools = ws
            .mcp_discovered_tools
            .iter()
            .map(|t| format!("<li><code>{}</code></li>", escape_html(t)))
            .collect::<Vec<_>>()
            .join("");
        format!("<div class=\"v8-detail-card\"><h4>Discovered MCP Tools</h4><ul>{tools}</ul></div>")
    };

    let cred_form = if let Some(ref pid) = ws.selected_mcp_id {
        format!(
            "<form id=\"v8-mcp-cred-form\" class=\"v8-inline-form\" data-mcp-id=\"{pid}\">\
               <input id=\"v8-mcp-cred-key\" type=\"text\" placeholder=\"Header / Env 名 (例: Authorization)\" required />\
               <input id=\"v8-mcp-cred-secret\" type=\"password\" autocomplete=\"off\" placeholder=\"シークレット値 (送信後即消去)\" required />\
               <button type=\"submit\" class=\"v8-btn\">認証情報を登録 ({pid})</button>\
             </form>",
            pid = escape_html(pid),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-mcp-providers-panel\">\
           <h3>MCP Providers</h3>\
           <form id=\"v8-mcp-discover-form\" class=\"v8-inline-form\">\
             <input id=\"v8-mcp-discover-url\" type=\"url\" placeholder=\"MCP エンドポイントURLを探索 (https://...)\" required />\
             <button type=\"submit\" class=\"v8-btn\">Discover</button>\
           </form>\
           <form id=\"v8-mcp-register-form\" class=\"v8-inline-form\">\
             <input id=\"v8-mcp-reg-name\" type=\"text\" placeholder=\"プロバイダ名\" required />\
             <input id=\"v8-mcp-reg-url\" type=\"url\" placeholder=\"エンドポイントURL (https://...)\" required />\
             <select id=\"v8-mcp-reg-transport\" aria-label=\"Transport\">\
               <option value=\"streamable_http\">Streamable HTTP</option>\
               <option value=\"sse\">SSE</option>\
             </select>\
             <button type=\"submit\" class=\"v8-btn\">MCPプロバイダ登録</button>\
           </form>\
           {discovered_html}\
           {cred_form}\
           <ul class=\"v8-list\">{rows}</ul>\
         </div>"
    )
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
pub fn parse_marketplace_detail_json(raw: &str) -> Option<MarketplaceDetailSnapshot> {
    let val = serde_json::from_str::<serde_json::Value>(raw).ok()?;
    let item = val.get("item").unwrap_or(&val);
    let id = item.get("id").and_then(|v| v.as_str())?.to_owned();
    let capabilities = item
        .get("capabilities")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(ToOwned::to_owned))
                .take(32)
                .collect()
        })
        .unwrap_or_default();
    Some(MarketplaceDetailSnapshot {
        id: id.clone(),
        name: item
            .get("name")
            .or_else(|| item.get("title"))
            .and_then(|v| v.as_str())
            .unwrap_or(&id)
            .to_owned(),
        kind: item
            .get("kind")
            .and_then(|v| v.as_str())
            .unwrap_or("extension")
            .to_owned(),
        source: item
            .get("source")
            .and_then(|v| v.as_str())
            .unwrap_or("registry")
            .to_owned(),
        version: item
            .get("version")
            .and_then(|v| v.as_str())
            .unwrap_or("0.0.0")
            .to_owned(),
        summary: item
            .get("summary")
            .or_else(|| item.get("description"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_owned(),
        repository_url: item
            .get("repository_url")
            .or_else(|| item.get("repoUrl"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_owned(),
        capabilities,
        raw_metadata: String::new(),
    })
}

#[must_use]
pub fn parse_skill_ingest_job_json(raw: &str, default_source: &str) -> Option<SkillIngestJobSnapshot> {
    let val = serde_json::from_str::<serde_json::Value>(raw).ok()?;
    let job = val.get("job").unwrap_or(&val);
    let job_id = job
        .get("job_id")
        .or_else(|| job.get("jobId"))
        .or_else(|| job.get("id"))
        .and_then(|v| v.as_str())
        .unwrap_or("ingest-job")
        .to_owned();
    let stage_id = job
        .get("release_id")
        .or_else(|| job.get("releaseId"))
        .or_else(|| job.get("stage_id"))
        .or_else(|| val.get("release_id"))
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned);
    Some(SkillIngestJobSnapshot {
        job_id,
        source_type: job
            .get("source_type")
            .or_else(|| job.get("source"))
            .and_then(|v| v.as_str())
            .unwrap_or(default_source)
            .to_owned(),
        status: job
            .get("status")
            .or_else(|| job.get("state"))
            .and_then(|v| v.as_str())
            .unwrap_or("STAGED")
            .to_owned(),
        stage_id,
        approval_id: job
            .get("approval_id")
            .or_else(|| val.get("approval_id"))
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
        risk_level: job
            .get("risk_level")
            .or_else(|| job.get("risk"))
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
        error: job
            .get("error")
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned),
    })
}

#[must_use]
pub fn parse_staged_files_json(raw: &str) -> Vec<StagedSkillFileEntry> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("files")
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
            let path = item
                .as_str()
                .or_else(|| item.get("path").and_then(|v| v.as_str()))?
                .to_owned();
            let size_bytes = item
                .get("size_bytes")
                .or_else(|| item.get("size"))
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let sha256 = item
                .get("sha256")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned();
            Some(StagedSkillFileEntry {
                path,
                size_bytes,
                sha256,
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
        .get("installations")
        .or_else(|| val.get("skills"))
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
                .get("installation_id")
                .or_else(|| item.get("id"))
                .or_else(|| item.get("skill_id"))
                .and_then(|v| v.as_str())?
                .to_owned();
            let name = item
                .get("name")
                .or_else(|| item.get("slug"))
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
pub fn parse_skill_versions_json(raw: &str) -> Vec<SkillVersionEntry> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let arr = val
        .get("history")
        .or_else(|| val.get("versions"))
        .or_else(|| val.get("items"))
        .and_then(|v| v.as_array())
        .or_else(|| val.as_array());
    let Some(items) = arr else {
        return Vec::new();
    };
    items
        .iter()
        .take(50)
        .map(|item| SkillVersionEntry {
            version: item
                .get("version")
                .or_else(|| item.get("release_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("1.0.0")
                .to_owned(),
            status: item
                .get("status")
                .or_else(|| item.get("action"))
                .and_then(|v| v.as_str())
                .unwrap_or("recorded")
                .to_owned(),
            installed_at: item
                .get("installed_at")
                .or_else(|| item.get("created_at"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned(),
            active: item.get("active").and_then(|v| v.as_bool()).unwrap_or(false),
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
