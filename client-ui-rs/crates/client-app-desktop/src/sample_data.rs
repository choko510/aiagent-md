use client_transport::{
    ActivityBadgeCounts, ActivityItemDto, ActivityResponseDto, ChannelDto, MessageDto,
    PersonalChatDto, SpaceDto, StudioPolicyDto, StudioStateDto,
};
use serde_json::{Value, json};

pub struct OfflineDataset {
    pub chats: Vec<PersonalChatDto>,
    pub spaces: Vec<SpaceDto>,
    pub channels: Vec<ChannelDto>,
    pub messages: Vec<MessageDto>,
    pub activity: ActivityResponseDto,
    pub studio: StudioStateDto,
    pub preview_surface: Value,
}

pub fn build_offline_dataset(message_count_override: Option<usize>) -> OfflineDataset {
    let chats = vec![
        PersonalChatDto {
            id: "chat-offline-1".into(),
            kind: Some("personal".into()),
            title: "北陸ドライブ検討 (Offline Sample)".into(),
            icon: Some("🚗".into()),
            accent: Some("indigo".into()),
            description: "Read-only offline sample personal chat".into(),
            pinned: true,
            archived: false,
            revision: 1,
            default_channel_id: Some("ch-offline-main".into()),
            created_at: Some("2026-12-06T00:00:00Z".into()),
            updated_at: Some("2026-12-06T00:10:00Z".into()),
        },
        PersonalChatDto {
            id: "chat-offline-2".into(),
            kind: Some("personal".into()),
            title: "契約監査メモ".into(),
            icon: Some("🛡".into()),
            accent: None,
            description: "Security boundary checklist".into(),
            pinned: false,
            archived: false,
            revision: 1,
            default_channel_id: Some("ch-offline-sec".into()),
            created_at: Some("2026-12-06T00:00:00Z".into()),
            updated_at: Some("2026-12-06T00:05:00Z".into()),
        },
    ];

    let spaces = vec![SpaceDto {
        id: "sp-offline-1".into(),
        kind: Some("space".into()),
        name: "Spaces V8 Desktop Preview".into(),
        icon: Some("✨".into()),
        accent: Some("cyan".into()),
        description: "Experimental Windows Native Client (Read-Only)".into(),
        pinned: true,
        archived: false,
        revision: 1,
        default_channel_id: Some("ch-offline-main".into()),
        channel_count: 2,
        created_at: Some("2026-12-06T00:00:00Z".into()),
        updated_at: Some("2026-12-06T00:10:00Z".into()),
    }];

    let channels = vec![
        ChannelDto {
            id: "ch-offline-main".into(),
            space_id: "sp-offline-1".into(),
            kind: "main".into(),
            name: "general".into(),
            description: "Primary read-only channel projection".into(),
            origin_channel_id: None,
            origin_message_id: None,
            is_default: true,
            pinned: true,
            archived: false,
            revision: 1,
            created_at: Some("2026-12-06T00:00:00Z".into()),
            updated_at: Some("2026-12-06T00:10:00Z".into()),
        },
        ChannelDto {
            id: "ch-offline-sec".into(),
            space_id: "sp-offline-1".into(),
            kind: "branch".into(),
            name: "security-audit".into(),
            description: "Non-bypass read-only security notes".into(),
            origin_channel_id: Some("ch-offline-main".into()),
            origin_message_id: None,
            is_default: false,
            pinned: false,
            archived: false,
            revision: 1,
            created_at: Some("2026-12-06T00:00:00Z".into()),
            updated_at: Some("2026-12-06T00:10:00Z".into()),
        },
    ];

    let preview_surface = sample_preview_surface();
    let messages = match message_count_override {
        Some(n) => generate_stress_messages(n),
        None => vec![
            MessageDto {
                id: "msg-sample-1".into(),
                space_id: "sp-offline-1".into(),
                channel_id: "ch-offline-main".into(),
                thread_id: None,
                role: "user".into(),
                content: "Windows Native Preview の状態と金沢周辺の積雪サマリを表示して。".into(),
                task_id: None,
                run_id: None,
                reply_to_message_id: None,
                delivery_status: None,
                artifact_ids: Vec::new(),
                ui_surface: None,
                proposal_id: None,
                idempotency_key: None,
                created_at: Some("2026-12-06T00:01:00Z".into()),
            },
            MessageDto {
                id: "msg-sample-2".into(),
                space_id: "sp-offline-1".into(),
                channel_id: "ch-offline-main".into(),
                thread_id: None,
                role: "assistant".into(),
                content: "Read-only preview モードで起動しました。以下は Canonical IR v1 による構造化カードです。承認操作は Trusted Web Approval でのみ実行されます。".into(),
                task_id: Some("task-sample-1".into()),
                run_id: Some("run-sample-1".into()),
                reply_to_message_id: None,
                delivery_status: None,
                artifact_ids: Vec::new(),
                ui_surface: Some(preview_surface.clone()),
                proposal_id: None,
                idempotency_key: None,
                created_at: Some("2026-12-06T00:01:17Z".into()),
            },
        ],
    };

    let activity = ActivityResponseDto {
        schema_version: Some("1.0".into()),
        filter: "all".into(),
        badge_counts: ActivityBadgeCounts {
            pending_approvals: 1,
            running_runs: 1,
            active_watches: 1,
        },
        items: vec![
            ActivityItemDto {
                id: "appr-sample-1".into(),
                kind: "approval".into(),
                task_id: Some("task-sample-1".into()),
                run_id: Some("run-sample-1".into()),
                watch_id: None,
                tool_key: Some("connector.hotel_inquiry".into()),
                title: "Send inquiry (Web Approval Only)".into(),
                status: "PENDING".into(),
                reconciliation_required: false,
                unknown_effect_count: 0,
                stale: false,
                timed_out: false,
                space_id: Some("sp-offline-1".into()),
                channel_id: Some("ch-offline-main".into()),
                chat_id: None,
                thread_id: None,
                created_at: Some("2026-12-06T00:02:00Z".into()),
                updated_at: Some("2026-12-06T00:02:00Z".into()),
            },
            ActivityItemDto {
                id: "run-sample-1".into(),
                kind: "run".into(),
                task_id: Some("task-sample-1".into()),
                run_id: Some("run-sample-1".into()),
                watch_id: None,
                tool_key: None,
                title: "Read-only projection sync".into(),
                status: "RUNNING".into(),
                reconciliation_required: false,
                unknown_effect_count: 0,
                stale: false,
                timed_out: false,
                space_id: Some("sp-offline-1".into()),
                channel_id: Some("ch-offline-main".into()),
                chat_id: None,
                thread_id: None,
                created_at: Some("2026-12-06T00:01:00Z".into()),
                updated_at: Some("2026-12-06T00:02:10Z".into()),
            },
        ],
    };

    let studio = StudioStateDto {
        schema_version: Some("1.0".into()),
        active_theme_release: None,
        active_widget_releases: Vec::new(),
        lkg_theme_release: None,
        revocation_epoch: 1,
        quarantine_events: Vec::new(),
        policy: StudioPolicyDto {
            wasm_enabled: false,
            tier2_disabled_reason: Some("WASM_DISABLED_WAVE5".into()),
        },
    };

    OfflineDataset {
        chats,
        spaces,
        channels,
        messages,
        activity,
        studio,
        preview_surface,
    }
}

/// Canonical IR v1 surface covering text, rich text, card, badge, progress, chart, table, and error fallback posture.
pub fn sample_preview_surface() -> Value {
    json!({
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "desktop-preview-surface",
        "revision": 1,
        "root": "root",
        "title": "Spaces V8 — Read-Only Native IR Projection",
        "fallbackText": "Read-only preview fallback: open Trusted Web UI for full interactions.",
        "dataModel": {
            "summary": {
                "renderer": "egui glow (Windows Native Preview)",
                "posture": "READ_ONLY_NON_BYPASS",
                "completion": 78
            }
        },
        "actions": [
            {
                "id": "act-inspect",
                "kind": "ReadProjection",
                "label": "Inspect Projection"
            }
        ],
        "nodes": [
            {
                "id": "root",
                "kind": "Column",
                "props": { "gap": "sm" },
                "children": ["hdr-row", "card-metrics", "div-1", "chart-lat"]
            },
            {
                "id": "hdr-row",
                "kind": "Row",
                "props": { "gap": "sm", "wrap": true },
                "children": ["badge-exp", "badge-ro", "txt-renderer"]
            },
            {
                "id": "badge-exp",
                "kind": "Badge",
                "props": { "label": "EXPERIMENTAL", "tone": "warning" }
            },
            {
                "id": "badge-ro",
                "kind": "Badge",
                "props": { "label": "READ-ONLY", "tone": "info" }
            },
            {
                "id": "txt-renderer",
                "kind": "Text",
                "props": { "binding": "summary.renderer", "variant": "subheading" }
            },
            {
                "id": "card-metrics",
                "kind": "Card",
                "props": { "title": "Safe-Start & Transport Boundary", "subtitle": "No local DB / No shell / No approval bypass" },
                "children": ["rt-notes", "prog-sync", "btn-inspect"]
            },
            {
                "id": "rt-notes",
                "kind": "RichText",
                "props": { "markdown": "- `client-theme`: Safe-Start + LKG + quarantine\n- `client-transport`: HTTP/1.1 GET + bounded SSE (`<= 32`)" }
            },
            {
                "id": "prog-sync",
                "kind": "Progress",
                "props": { "label": "Projection Integrity", "binding": "summary.completion", "max": 100 }
            },
            {
                "id": "btn-inspect",
                "kind": "Button",
                "props": { "label": "Refresh Read-Only Projection", "actionId": "act-inspect", "variant": "secondary" }
            },
            {
                "id": "div-1",
                "kind": "Divider",
                "props": { "orientation": "horizontal", "label": "Latency Sample" }
            },
            {
                "id": "chart-lat",
                "kind": "Chart",
                "props": {
                    "chartType": "bar",
                    "title": "Frame Budget (ms)",
                    "xLabel": "Sample",
                    "series": [{
                        "name": "glow",
                        "points": [
                            { "x": "1", "y": 4.2 },
                            { "x": "2", "y": 5.1 },
                            { "x": "3", "y": 4.8 }
                        ]
                    }]
                }
            }
        ]
    })
}

fn splitmix64(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9e37_79b9_7f4a_7c15);
    let mut z = *state;
    z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    z ^ (z >> 31)
}

/// Deterministic variable-length message generator matching `history_stress_spec.json` (seed 20261206).
pub fn generate_stress_messages(count: usize) -> Vec<MessageDto> {
    let mut seed: u64 = 20_261_206;
    let mut out = Vec::with_capacity(count);
    for i in 0..count {
        let r = splitmix64(&mut seed);
        let role = if i % 3 == 0 { "user" } else { "assistant" };
        let bucket = (r % 100) as usize;
        let content = if bucket < 25 {
            format!("金沢駅周辺の雪道状況と駐車場の空き予定を整理して (#{i})。")
        } else if bucket < 40 {
            format!(
                "Verify variable-height prefix-sum cache invalidation on viewport resize (#{i})."
            )
        } else if bucket < 65 {
            format!(
                "### 北陸ドライブ検討メモ #{i}\n- 予防的通行止めの確認\n- 立体駐車場の高さ制限 (`1.55m` / `2.1m`)\n- GUI 異常時も独立停止可能"
            )
        } else if bucket < 85 {
            format!(
                "実装比較スニペット #{i}:\n```rust\nlet range = virt.visible_range(scroll_y, viewport_h, 4);\n```"
            )
        } else {
            format!(
                "比較表 #{i}:\n| 項目 | React DOM | egui Native |\n|---|---|---|\n| 可変長10k | 仮想リスト | prefix-sum cache |"
            )
        };

        out.push(MessageDto {
            id: format!("msg-stress-{i:05}"),
            space_id: "sp-offline-1".into(),
            channel_id: "ch-offline-main".into(),
            thread_id: None,
            role: role.into(),
            content,
            task_id: None,
            run_id: None,
            reply_to_message_id: None,
            delivery_status: None,
            artifact_ids: Vec::new(),
            ui_surface: None,
            proposal_id: None,
            idempotency_key: None,
            created_at: Some("2026-12-06T00:00:00Z".into()),
        });
    }
    out
}
