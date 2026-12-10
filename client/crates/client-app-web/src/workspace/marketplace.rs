//! Marketplace Catalog, Skill Ingestion/Staging/Approval/Install, Installed Skills Lifecycle,
//! and MCP Provider Management renderer & parsers.

use std::collections::BTreeSet;

use client_core::product_workspace::{
    InstalledSkillItem, MarketplaceCatalogItem, MarketplaceDetailSnapshot, McpProviderItem,
    ProductWorkspaceState, SkillIngestJobSnapshot, SkillVersionEntry, StagedSkillFileEntry,
};
use client_view_model::escape_html;

fn truncate_digest(digest: &str) -> String {
    let trimmed = digest.trim();
    if trimmed.chars().count() <= 20 {
        trimmed.to_owned()
    } else {
        let prefix: String = trimmed.chars().take(20).collect();
        format!("{prefix}…")
    }
}

fn format_risk_class(trust_level: &str, scan_blocking: bool) -> String {
    let trust = trust_level.trim();
    if scan_blocking {
        if trust.is_empty() {
            "blocking".to_owned()
        } else {
            format!("{trust} (blocking)")
        }
    } else if trust.is_empty() {
        "unassessed".to_owned()
    } else {
        trust.to_owned()
    }
}

fn extract_tool_names_from_json(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }
    let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) else {
        return Vec::new();
    };
    let Some(arr) = val.as_array() else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            item.as_str()
                .or_else(|| item.get("name").and_then(|v| v.as_str()))
                .map(ToOwned::to_owned)
        })
        .collect()
}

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
             <input id=\"v8-skill-clawhub-owner\" type=\"text\" placeholder=\"ClawHub Owner Handle\" required />\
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

struct SkillUpdateCandidate<'a> {
    release_id: &'a str,
    version: &'a str,
    content_digest: &'a str,
    risk_class: String,
    requested_capabilities: &'a [String],
}

fn render_skill_update_picker(ws: &ProductWorkspaceState) -> String {
    let Some(ref inst_id) = ws.skill_update_picker_installation_id else {
        return String::new();
    };
    let escaped_inst_id = escape_html(inst_id);
    let Some(sk) = ws.installed_skills.iter().find(|s| s.id == *inst_id) else {
        return format!(
            "<div class=\"v8-detail-card\" id=\"v8-skill-update-picker\" data-installation-id=\"{escaped_inst_id}\">\
               <h4>スキル更新リリースの選択</h4>\
               <p class=\"v8-muted\">対象のインストール済みスキルが見つかりませんでした。</p>\
               <div class=\"v8-toolbar\">\
                 <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_close_update_picker\" data-target-id=\"{escaped_inst_id}\">閉じる</button>\
               </div>\
             </div>"
        );
    };

    let mut seen = BTreeSet::new();
    let mut candidates: Vec<SkillUpdateCandidate<'_>> = Vec::new();

    if let Some(history) = ws.skill_history_by_installation.get(inst_id) {
        for entry in history {
            if entry.release_id.is_empty() || entry.release_id == sk.release_id {
                continue;
            }
            if !entry.skill_name.is_empty() && !entry.skill_name.eq_ignore_ascii_case(&sk.name) {
                continue;
            }
            if seen.insert(entry.release_id.as_str()) {
                candidates.push(SkillUpdateCandidate {
                    release_id: &entry.release_id,
                    version: &entry.version,
                    content_digest: &entry.content_digest,
                    risk_class: format_risk_class(&entry.trust_level, entry.scan_blocking),
                    requested_capabilities: &entry.requested_capabilities,
                });
            }
        }
    }

    for rel in ws.staged_releases_by_id.values() {
        if rel.release_id.is_empty() || rel.release_id == sk.release_id {
            continue;
        }
        if rel.skill_name.is_empty() || !rel.skill_name.eq_ignore_ascii_case(&sk.name) {
            continue;
        }
        if seen.insert(rel.release_id.as_str()) {
            candidates.push(SkillUpdateCandidate {
                release_id: &rel.release_id,
                version: &rel.version,
                content_digest: &rel.content_digest,
                risk_class: format_risk_class(&rel.trust_level, rel.scan_blocking),
                requested_capabilities: &rel.requested_capabilities,
            });
        }
    }

    let body_html = if candidates.is_empty() {
        format!(
            "<p class=\"v8-muted\">スキル <strong>{}</strong> に適用可能な別リリース（ステージ済みまたは履歴内）がありません。先に新しいリリースをステージしてください。</p>",
            escape_html(&sk.name),
        )
    } else {
        let mut items = String::new();
        for cand in &candidates {
            let caps = if cand.requested_capabilities.is_empty() {
                "none".to_owned()
            } else {
                cand.requested_capabilities.join(", ")
            };
            let digest_html = if cand.content_digest.is_empty() {
                String::new()
            } else {
                format!(
                    " | Digest: <code>{}</code>",
                    escape_html(&truncate_digest(cand.content_digest)),
                )
            };
            items.push_str(&format!(
                "<li class=\"v8-skill-update-candidate\" data-release-id=\"{rel_id}\">\
                   <strong>v{ver}</strong> (<code>{rel_id}</code>){digest_html} | Risk: {risk} | Capabilities: {caps}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_update\" data-target-id=\"{escaped_inst_id}\" data-extra=\"{rel_id}\">このリリースへ更新</button>\
                 </li>",
                rel_id = escape_html(cand.release_id),
                ver = escape_html(cand.version),
                risk = escape_html(&cand.risk_class),
                caps = escape_html(&caps),
            ));
        }
        format!("<ul class=\"v8-list\">{items}</ul>")
    };

    format!(
        "<div class=\"v8-detail-card\" id=\"v8-skill-update-picker\" data-installation-id=\"{escaped_inst_id}\">\
           <h4>更新ターゲット選択: {name} (現在 v{cur_ver})</h4>\
           {body_html}\
           <div class=\"v8-toolbar\">\
             <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_close_update_picker\" data-target-id=\"{escaped_inst_id}\">閉じる</button>\
           </div>\
         </div>",
        name = escape_html(&sk.name),
        cur_ver = escape_html(&sk.version),
    )
}

fn render_installed_skills_section(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.installed_skills.is_empty() {
        rows.push_str("<li class=\"v8-muted\">インストール済みスキルはありません。</li>");
    } else {
        for sk in &ws.installed_skills {
            let toggle_btn = if sk.enabled {
                format!(
                    "<button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_disable\" data-target-id=\"{id}\">無効化</button>",
                    id = escape_html(&sk.id),
                )
            } else {
                format!(
                    "<button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_enable\" data-target-id=\"{id}\" data-confirm-title=\"スキル有効化の確認\" data-confirm-detail=\"スキル {name} (rev {rev}) を承認して有効化しますか？\">有効化</button>",
                    id = escape_html(&sk.id),
                    name = escape_html(&sk.name),
                    rev = sk.record_version,
                )
            };
            rows.push_str(&format!(
                "<li class=\"v8-skill-row\" data-skill-id=\"{id}\" data-record-version=\"{rev}\">\
                   <strong>{name}</strong> v{ver} [{status}] (rev {rev})\
                   {toggle_btn}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_open_update_picker\" data-target-id=\"{id}\">更新</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"skill_history\" data-target-id=\"{id}\">履歴</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_remove\" data-target-id=\"{id}\" data-confirm-title=\"スキル削除の確認\" data-confirm-detail=\"スキル {name} を削除しますか？\">削除</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"skill_revoke\" data-target-id=\"{id}\" data-confirm-title=\"スキル失効の確認\" data-confirm-detail=\"スキル {name} を即時失効させますか？\">失効 (Revoke)</button>\
                 </li>",
                id = escape_html(&sk.id),
                name = escape_html(&sk.name),
                ver = escape_html(&sk.version),
                status = escape_html(&sk.status),
                rev = sk.record_version,
            ));
        }
    }

    let update_picker_html = render_skill_update_picker(ws);

    let history_html = if let Some(ref sid) = ws.selected_skill_id {
        let entries: &[SkillVersionEntry] = ws
            .skill_history_by_installation
            .get(sid)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        if entries.is_empty() {
            String::new()
        } else {
            let installed_release_id = ws
                .installed_skills
                .iter()
                .find(|s| s.id == *sid)
                .map(|s| s.release_id.as_str())
                .unwrap_or("");
            let mut vrows = String::new();
            for v in entries {
                let is_active = if !installed_release_id.is_empty() {
                    v.release_id == installed_release_id
                } else {
                    v.active
                };
                let active_badge = if is_active { " [Active]" } else { "" };
                let rel_html = if v.release_id.is_empty() {
                    String::new()
                } else {
                    format!(" (<code>{}</code>)", escape_html(&v.release_id))
                };
                let digest_html = if v.content_digest.is_empty() {
                    String::new()
                } else {
                    format!(
                        " Digest: <code>{}</code>",
                        escape_html(&truncate_digest(&v.content_digest)),
                    )
                };
                let rollback_btn = if !is_active
                    && !v.release_id.is_empty()
                    && v.release_id != installed_release_id
                {
                    format!(
                        "<button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"skill_rollback\" data-target-id=\"{}\" data-extra=\"{}\" data-confirm-title=\"ロールバック確認\" data-confirm-detail=\"バージョン {} へロールバックしますか？\">ロールバック</button>",
                        escape_html(sid),
                        escape_html(&v.release_id),
                        escape_html(&v.version),
                    )
                } else {
                    String::new()
                };
                vrows.push_str(&format!(
                    "<li>v{ver}{rel_html} [{status}]{active_badge}{digest_html} ({installed_at}){rollback_btn}</li>",
                    ver = escape_html(&v.version),
                    status = escape_html(&v.status),
                    installed_at = escape_html(&v.installed_at),
                ));
            }
            format!(
                "<div class=\"v8-detail-card\" id=\"v8-skill-history-card\"><h4>Version History ({})</h4><ul class=\"v8-list\">{vrows}</ul></div>",
                escape_html(sid),
            )
        }
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-panel\" id=\"v8-installed-skills-panel\">\
           <h3>Installed Skills</h3>\
           <ul class=\"v8-list\">{rows}</ul>\
           {update_picker_html}\
           {history_html}\
         </div>"
    )
}

fn render_mcp_discovery_card(ws: &ProductWorkspaceState) -> String {
    let has_per_provider = !ws.mcp_discovery_by_provider.is_empty();
    let has_adhoc_snap = ws.mcp_adhoc_discovery.is_some();
    let has_adhoc_tools = !ws.mcp_discovered_tools.is_empty();

    if !has_per_provider && !has_adhoc_snap && !has_adhoc_tools {
        return String::new();
    }

    let mut sections = String::new();

    for (pid, snap) in &ws.mcp_discovery_by_provider {
        let match_badge = match snap.matches_pinned_schema {
            Some(true) => " [Pinned Schema Match]",
            Some(false) => " [Schema Drift]",
            None => "",
        };
        let digest_html = if snap.schema_digest.is_empty() {
            String::new()
        } else {
            format!(
                " | Schema: <code>{}</code>",
                escape_html(&truncate_digest(&snap.schema_digest)),
            )
        };
        let tools_html = if snap.tool_names.is_empty() {
            "<li class=\"v8-muted\">ツールなし</li>".to_owned()
        } else {
            snap.tool_names
                .iter()
                .map(|t| format!("<li><code>{}</code></li>", escape_html(t)))
                .collect::<Vec<_>>()
                .join("")
        };
        sections.push_str(&format!(
            "<div class=\"v8-mcp-discovery-entry\" data-mcp-id=\"{pid}\">\
               <p><strong>{pid}</strong> ({ep}){digest_html}{match_badge}</p>\
               <ul class=\"v8-list\">{tools_html}</ul>\
             </div>",
            pid = escape_html(pid),
            ep = escape_html(&snap.endpoint_url),
        ));
    }

    if let Some(ref adhoc) = ws.mcp_adhoc_discovery {
        let digest_html = if adhoc.schema_digest.is_empty() {
            String::new()
        } else {
            format!(
                " | Schema: <code>{}</code>",
                escape_html(&truncate_digest(&adhoc.schema_digest)),
            )
        };
        let tools_html = if adhoc.tool_names.is_empty() {
            "<li class=\"v8-muted\">ツールなし</li>".to_owned()
        } else {
            adhoc
                .tool_names
                .iter()
                .map(|t| format!("<li><code>{}</code></li>", escape_html(t)))
                .collect::<Vec<_>>()
                .join("")
        };
        sections.push_str(&format!(
            "<div class=\"v8-mcp-discovery-entry\" data-mcp-adhoc=\"1\">\
               <p><strong>Ad-hoc Discovery</strong> ({ep}){digest_html}</p>\
               <ul class=\"v8-list\">{tools_html}</ul>\
             </div>",
            ep = escape_html(&adhoc.endpoint_url),
        ));
    } else if has_adhoc_tools {
        let ep_html = ws
            .mcp_discovered_endpoint_url
            .as_deref()
            .filter(|s| !s.is_empty())
            .map(|ep| format!(" ({})", escape_html(ep)))
            .unwrap_or_default();
        let digest_html = ws
            .mcp_discovered_schema_digest
            .as_deref()
            .filter(|s| !s.is_empty())
            .map(|d| {
                format!(
                    " | Schema: <code>{}</code>",
                    escape_html(&truncate_digest(d))
                )
            })
            .unwrap_or_default();
        let tools_html = ws
            .mcp_discovered_tools
            .iter()
            .map(|t| format!("<li><code>{}</code></li>", escape_html(t)))
            .collect::<Vec<_>>()
            .join("");
        sections.push_str(&format!(
            "<div class=\"v8-mcp-discovery-entry\" data-mcp-adhoc=\"1\">\
               <p><strong>Discovered MCP Tools</strong>{ep_html}{digest_html}</p>\
               <ul class=\"v8-list\">{tools_html}</ul>\
             </div>"
        ));
    }

    format!(
        "<div class=\"v8-detail-card\" id=\"v8-mcp-discovery-card\">\
           <h4>MCP Discovery Snapshots</h4>\
           {sections}\
         </div>"
    )
}

fn render_mcp_upgrade_panel(ws: &ProductWorkspaceState) -> String {
    let Some(ref draft) = ws.mcp_upgrade_draft else {
        return String::new();
    };
    let pid = escape_html(&draft.provider_id);
    let existing = ws
        .mcp_providers
        .iter()
        .find(|p| p.provider_id == draft.provider_id || p.id == draft.provider_id);

    let diff_html = if let Some(ref disc) = draft.discovered
        && !disc.tool_names.is_empty()
    {
        let baseline_tools: Vec<String> = existing
            .map(|p| extract_tool_names_from_json(&p.pinned_tools_json))
            .filter(|v| !v.is_empty())
            .or_else(|| {
                ws.mcp_discovery_by_provider
                    .get(&draft.provider_id)
                    .map(|s| s.tool_names.clone())
            })
            .unwrap_or_default();
        let old_set: BTreeSet<&str> = baseline_tools.iter().map(String::as_str).collect();
        let new_set: BTreeSet<&str> = disc.tool_names.iter().map(String::as_str).collect();
        let added: Vec<&str> = new_set.difference(&old_set).copied().collect();
        let removed: Vec<&str> = old_set.difference(&new_set).copied().collect();

        let added_text = if added.is_empty() {
            "none".to_owned()
        } else {
            added.join(", ")
        };
        let removed_text = if removed.is_empty() {
            "none".to_owned()
        } else {
            removed.join(", ")
        };
        let digest_line = if disc.schema_digest.is_empty() {
            String::new()
        } else {
            format!(
                "<p class=\"v8-muted\">Discovered Schema Digest: <code>{}</code></p>",
                escape_html(&truncate_digest(&disc.schema_digest)),
            )
        };
        format!(
            "<div class=\"v8-mcp-schema-diff\" data-testid=\"mcp-upgrade-schema-diff\">\
               {digest_line}\
               <p>Added tools: <code>{added}</code> | Removed tools: <code>{removed}</code></p>\
             </div>",
            added = escape_html(&added_text),
            removed = escape_html(&removed_text),
        )
    } else {
        String::new()
    };

    format!(
        "<div class=\"v8-detail-card\" id=\"v8-mcp-upgrade-panel\" data-mcp-id=\"{pid}\">\
           <h4>MCP プロバイダ アップグレード ({pid})</h4>\
           <form id=\"v8-mcp-upgrade-form\" class=\"v8-inline-form\" data-mcp-id=\"{pid}\">\
             <input id=\"v8-mcp-upgrade-endpoint\" type=\"url\" value=\"{ep}\" placeholder=\"新エンドポイントURL (https://...)\" required />\
             <input id=\"v8-mcp-upgrade-version\" type=\"text\" value=\"{ver}\" placeholder=\"新バージョン (latest不可)\" required />\
             <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_upgrade_discover\" data-target-id=\"{pid}\">新エンドポイントを探索</button>\
             <button type=\"submit\" class=\"v8-btn\">アップグレード確認へ</button>\
             <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_close_upgrade\" data-target-id=\"{pid}\">閉じる</button>\
           </form>\
           {diff_html}\
         </div>",
        ep = escape_html(&draft.endpoint_url),
        ver = escape_html(&draft.pinned_version),
    )
}

fn render_mcp_providers_section(ws: &ProductWorkspaceState) -> String {
    let mut rows = String::new();
    if ws.mcp_providers.is_empty() {
        rows.push_str("<li class=\"v8-muted\">登録済みMCPプロバイダはありません。</li>");
    } else {
        for p in &ws.mcp_providers {
            let raw_id = if p.provider_id.is_empty() {
                &p.id
            } else {
                &p.provider_id
            };
            let id = escape_html(raw_id);
            let name = escape_html(&p.name);
            let ep = escape_html(&p.endpoint);
            let status = escape_html(&p.status);
            let ver_html = if p.pinned_version.is_empty() {
                String::new()
            } else {
                format!(" v{}", escape_html(&p.pinned_version))
            };
            let manifest_html = if p.manifest_digest.is_empty() {
                String::new()
            } else {
                format!(
                    " Manifest: <code>{}</code>",
                    escape_html(&truncate_digest(&p.manifest_digest)),
                )
            };
            let schema_html = if p.schema_digest.is_empty() {
                String::new()
            } else {
                format!(
                    " Schema: <code>{}</code>",
                    escape_html(&truncate_digest(&p.schema_digest)),
                )
            };
            let toggle_btn = if p.enabled {
                format!(
                    "<button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_disable\" data-target-id=\"{id}\">無効化</button>"
                )
            } else {
                format!(
                    "<button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"mcp_enable\" data-target-id=\"{id}\" data-confirm-title=\"MCP有効化\" data-confirm-detail=\"プロバイダ {name} を有効化しますか？\">有効化</button>"
                )
            };
            rows.push_str(&format!(
                "<li class=\"v8-mcp-row\" data-mcp-id=\"{id}\" data-record-version=\"{rev}\">\
                   <strong>{name}</strong>{ver_html} ({ep}) [{status}] (rev {rev}){manifest_html}{schema_html}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_verify\" data-target-id=\"{id}\">検証 (Discover)</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"mcp_approve\" data-target-id=\"{id}\" data-confirm-title=\"MCP承認\" data-confirm-detail=\"プロバイダ {name} を承認しますか？\">承認</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-confirm-kind=\"mcp_pin\" data-target-id=\"{id}\" data-confirm-title=\"MCPピン留め\" data-confirm-detail=\"プロバイダ {name} をピン留めしますか？\">ピン留め</button>\
                   {toggle_btn}\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_open_upgrade\" data-target-id=\"{id}\">アップグレード</button>\
                   <button type=\"button\" class=\"v8-btn\" data-ws-action=\"mcp_select_cred\" data-target-id=\"{id}\">認証情報</button>\
                   <button type=\"button\" class=\"v8-btn v8-danger\" data-ws-confirm-kind=\"mcp_revoke\" data-target-id=\"{id}\" data-confirm-title=\"MCP失効\" data-confirm-detail=\"プロバイダ {name} を失効しますか？\">失効</button>\
                 </li>",
                rev = p.record_version,
            ));
        }
    }

    let discovered_html = render_mcp_discovery_card(ws);
    let upgrade_panel_html = render_mcp_upgrade_panel(ws);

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
             <input id=\"v8-mcp-reg-version\" type=\"text\" value=\"1.0.0\" placeholder=\"ピン留めバージョン (例: 1.0.0)\" required />\
             <select id=\"v8-mcp-reg-transport\" aria-label=\"Transport\">\
               <option value=\"streamable_http\">Streamable HTTP</option>\
               <option value=\"sse\">SSE</option>\
             </select>\
             <select id=\"v8-mcp-auth-mode\" name=\"authMode\" aria-label=\"Auth Mode\">\
               <option value=\"none\" selected>Auth: None</option>\
               <option value=\"bearer\">Auth: Bearer Token</option>\
               <option value=\"api_key_header\">Auth: API Key Header</option>\
             </select>\
             <button type=\"submit\" class=\"v8-btn\">MCPプロバイダ登録</button>\
           </form>\
           {discovered_html}\
           {upgrade_panel_html}\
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
            let owner_handle = item
                .get("ownerHandle")
                .or_else(|| item.get("owner_handle"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_owned();
            let slug = item
                .get("slug")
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
                owner_handle,
                slug,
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
pub fn parse_skill_ingest_job_json(
    raw: &str,
    default_source: &str,
) -> Option<SkillIngestJobSnapshot> {
    crate::workspace_contracts::parse_skill_ingest_response(raw, default_source).ok()
}

#[must_use]
pub fn parse_staged_files_json(raw: &str) -> Vec<StagedSkillFileEntry> {
    crate::workspace_contracts::parse_skill_files_response(raw).unwrap_or_default()
}

#[must_use]
pub fn parse_installed_skills_json(raw: &str) -> Vec<InstalledSkillItem> {
    crate::workspace_contracts::parse_skill_installations_response(raw).unwrap_or_default()
}

#[must_use]
pub fn parse_skill_versions_json(raw: &str) -> Vec<SkillVersionEntry> {
    crate::workspace_contracts::parse_skill_history_response(raw).unwrap_or_default()
}

#[must_use]
pub fn parse_mcp_providers_json(raw: &str) -> Vec<McpProviderItem> {
    crate::workspace_contracts::parse_mcp_providers_response(raw).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;
    use client_core::product_workspace::{
        McpDiscoverySnapshot, McpUpgradeDraft, SkillReleaseSnapshot,
    };

    #[test]
    fn skill_update_picker_filters_strictly_by_skill_and_deduplicates() {
        let mut ws = ProductWorkspaceState::default();
        ws.installed_skills.push(InstalledSkillItem {
            id: "inst-1".into(),
            name: "AlphaSkill".into(),
            version: "1.0.0".into(),
            enabled: true,
            status: "active".into(),
            release_id: "rel-100".into(),
            record_version: 2,
            content_digest: "sha256:111122223333444455556666".into(),
            ..Default::default()
        });
        ws.skill_update_picker_installation_id = Some("inst-1".into());
        ws.skill_history_by_installation.insert(
            "inst-1".into(),
            vec![
                SkillVersionEntry {
                    release_id: "rel-100".into(),
                    version: "1.0.0".into(),
                    status: "active".into(),
                    installed_at: "2026-12-01T00:00:00Z".into(),
                    active: true,
                    skill_name: "AlphaSkill".into(),
                    ..Default::default()
                },
                SkillVersionEntry {
                    release_id: "rel-110".into(),
                    version: "1.1.0".into(),
                    status: "approved".into(),
                    installed_at: "2026-12-05T00:00:00Z".into(),
                    active: false,
                    skill_name: "AlphaSkill".into(),
                    content_digest: "sha256:aaaaabbbbbcccccdddddeeeee".into(),
                    trust_level: "verified".into(),
                    requested_capabilities: vec!["net.http".into()],
                    ..Default::default()
                },
            ],
        );
        // Same release as history (should deduplicate), a newer staged release for same skill,
        // and an unrelated skill + empty-name release (both must be excluded).
        ws.staged_releases_by_id.insert(
            "rel-110".into(),
            SkillReleaseSnapshot {
                release_id: "rel-110".into(),
                skill_name: "AlphaSkill".into(),
                version: "1.1.0".into(),
                ..Default::default()
            },
        );
        ws.staged_releases_by_id.insert(
            "rel-120".into(),
            SkillReleaseSnapshot {
                release_id: "rel-120".into(),
                skill_name: "alphaskill".into(),
                version: "1.2.0".into(),
                content_digest: "sha256:999988887777666655554444".into(),
                trust_level: "community".into(),
                scan_blocking: true,
                requested_capabilities: vec!["fs.read".into(), "net.http".into()],
                ..Default::default()
            },
        );
        ws.staged_releases_by_id.insert(
            "rel-other".into(),
            SkillReleaseSnapshot {
                release_id: "rel-other".into(),
                skill_name: "BetaSkill".into(),
                version: "9.9.9".into(),
                ..Default::default()
            },
        );
        ws.staged_releases_by_id.insert(
            "rel-nameless".into(),
            SkillReleaseSnapshot {
                release_id: "rel-nameless".into(),
                skill_name: String::new(),
                version: "8.8.8".into(),
                ..Default::default()
            },
        );

        let html = render_marketplace_tab_html(&ws);
        assert!(html.contains("data-ws-action=\"skill_open_update_picker\""));
        assert!(html.contains("id=\"v8-skill-update-picker\""));
        assert!(html.contains(
            "data-ws-confirm-kind=\"skill_update\" data-target-id=\"inst-1\" data-extra=\"rel-110\""
        ));
        assert!(html.contains(
            "data-ws-confirm-kind=\"skill_update\" data-target-id=\"inst-1\" data-extra=\"rel-120\""
        ));
        assert!(html.contains("community (blocking)"));
        assert!(html.contains("fs.read, net.http"));
        assert!(html.contains("data-ws-action=\"skill_close_update_picker\""));
        // Deduplicated: rel-110 button appears once.
        assert_eq!(html.matches("data-extra=\"rel-110\"").count(), 1);
        // Active release and unrelated skills must never appear as update targets.
        assert!(!html.contains("data-extra=\"rel-100\""));
        assert!(!html.contains("rel-other"));
        assert!(!html.contains("rel-nameless"));
        assert!(!html.contains("style="));
        assert!(!html.contains("<script"));
    }

    #[test]
    fn skill_history_marks_active_and_hides_rollback_for_current_release() {
        let mut ws = ProductWorkspaceState::default();
        ws.installed_skills.push(InstalledSkillItem {
            id: "inst-1".into(),
            name: "AlphaSkill".into(),
            version: "1.1.0".into(),
            enabled: true,
            status: "active".into(),
            release_id: "rel-110".into(),
            record_version: 3,
            ..Default::default()
        });
        ws.selected_skill_id = Some("inst-1".into());
        ws.skill_history_by_installation.insert(
            "inst-1".into(),
            vec![
                SkillVersionEntry {
                    release_id: "rel-110".into(),
                    version: "1.1.0".into(),
                    status: "active".into(),
                    content_digest: "sha256:111122223333444455556666".into(),
                    installed_at: "2026-12-06T00:00:00Z".into(),
                    active: true,
                    ..Default::default()
                },
                SkillVersionEntry {
                    release_id: "rel-100".into(),
                    version: "1.0.0".into(),
                    status: "inactive".into(),
                    content_digest: "sha256:aaaaabbbbbcccccdddddeeeee".into(),
                    installed_at: "2026-12-01T00:00:00Z".into(),
                    active: false,
                    ..Default::default()
                },
            ],
        );

        let html = render_marketplace_tab_html(&ws);
        assert!(html.contains("id=\"v8-skill-history-card\""));
        assert!(html.contains("[Active]"));
        assert!(html.contains("data-ws-confirm-kind=\"skill_rollback\" data-target-id=\"inst-1\" data-extra=\"rel-100\""));
        assert!(!html.contains("data-extra=\"rel-110\""));
    }

    #[test]
    fn mcp_lifecycle_renders_actions_discovery_and_upgrade_diff() {
        let mut ws = ProductWorkspaceState::default();
        ws.mcp_providers.push(McpProviderItem {
            id: "mcp-1".into(),
            provider_id: "mcp-1".into(),
            name: "DocsMCP".into(),
            endpoint: "https://mcp.example.test/v1".into(),
            enabled: false,
            approved: true,
            status: "pinned".into(),
            pinned_version: "1.2.0".into(),
            record_version: 4,
            manifest_digest: "sha256:1234567890abcdef1234567890".into(),
            schema_digest: "sha256:fedcba0987654321fedcba0987".into(),
            pinned_tools_json: r#"[{"name":"search_docs"},{"name":"legacy_tool"}]"#.into(),
        });
        ws.mcp_discovery_by_provider.insert(
            "mcp-1".into(),
            McpDiscoverySnapshot {
                provider_id: "mcp-1".into(),
                endpoint_url: "https://mcp.example.test/v1".into(),
                schema_digest: "sha256:fedcba0987654321fedcba0987".into(),
                tool_names: vec!["search_docs".into(), "legacy_tool".into()],
                matches_pinned_schema: Some(true),
                ..Default::default()
            },
        );
        ws.mcp_upgrade_draft = Some(McpUpgradeDraft {
            provider_id: "mcp-1".into(),
            endpoint_url: "https://mcp.example.test/v2".into(),
            pinned_version: "2.0.0".into(),
            discovered: Some(McpDiscoverySnapshot {
                provider_id: "mcp-1".into(),
                endpoint_url: "https://mcp.example.test/v2".into(),
                schema_digest: "sha256:newschema1234567890abcdef".into(),
                tool_names: vec!["search_docs".into(), "fetch_page".into()],
                ..Default::default()
            }),
        });
        ws.selected_mcp_id = Some("mcp-1".into());

        let html = render_marketplace_tab_html(&ws);
        assert!(html.contains("data-ws-action=\"mcp_verify\""));
        assert!(html.contains("data-ws-confirm-kind=\"mcp_approve\""));
        assert!(html.contains("data-ws-confirm-kind=\"mcp_pin\""));
        assert!(html.contains("data-ws-confirm-kind=\"mcp_enable\""));
        assert!(html.contains("data-ws-action=\"mcp_open_upgrade\""));
        assert!(html.contains("data-ws-action=\"mcp_select_cred\""));
        assert!(html.contains("data-ws-confirm-kind=\"mcp_revoke\""));
        assert!(html.contains("id=\"v8-mcp-discovery-card\""));
        assert!(html.contains("id=\"v8-mcp-upgrade-panel\""));
        assert!(html.contains("id=\"v8-mcp-upgrade-form\""));
        assert!(html.contains("id=\"v8-mcp-upgrade-endpoint\""));
        assert!(html.contains("id=\"v8-mcp-upgrade-version\""));
        assert!(html.contains("data-ws-action=\"mcp_upgrade_discover\""));
        assert!(html.contains("data-ws-action=\"mcp_close_upgrade\""));
        assert!(html.contains("Added tools: <code>fetch_page</code>"));
        assert!(html.contains("Removed tools: <code>legacy_tool</code>"));
        assert!(html.contains("id=\"v8-mcp-cred-form\""));
        assert!(html.contains("type=\"password\" autocomplete=\"off\""));
        assert!(!html.contains("style="));
        assert!(!html.contains("<script"));
    }
}
