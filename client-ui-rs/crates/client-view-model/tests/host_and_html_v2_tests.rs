use client_theme::{SemanticTokensV2, resolve_theme_v2};
use client_ui_model::{
    CATALOG_ID_V2, ComponentKindV2, SCHEMA_VERSION_V2, SlotId, SurfaceV2, UiNodeV2,
};
use client_view_model::{
    HostCompositionInput, HostSlotEntry, HtmlRenderContext, MAX_MOBILE_VISIBLE_EXTENSIONS,
    SlotPresentationMode, TargetPlatform, ViewportClass, project_host_view, render_surface_v2_html,
    render_unsupported_component_badge,
};
use serde_json::{Map, Value, json};
use std::collections::HashMap;

fn make_node(id: &str, kind: ComponentKindV2, children: Vec<&str>, props: Value) -> UiNodeV2 {
    UiNodeV2 {
        id: id.to_string(),
        kind,
        children: if children.is_empty() {
            None
        } else {
            Some(children.into_iter().map(ToString::to_string).collect())
        },
        props: props.as_object().cloned(),
        when: None,
        repeat: None,
    }
}

fn build_all_29_components_surface() -> SurfaceV2 {
    let nodes = vec![
        make_node(
            "root",
            ComponentKindV2::Column,
            vec![
                "n_row",
                "n_grid",
                "n_card",
                "n_text",
                "n_rich_text",
                "n_badge",
                "n_button",
                "n_text_input",
                "n_select",
                "n_toggle",
                "n_form",
                "n_tabs",
                "n_table",
                "n_chart",
                "n_progress",
                "n_divider",
                "n_image",
                "n_error",
                "n_metric",
                "n_callout",
                "n_key_value",
                "n_accordion",
                "n_list",
                "n_slider",
                "n_number_input",
                "n_datetime_input",
                "n_choice_group",
                "n_code_block",
            ],
            json!({ "gap": "md" }),
        ),
        make_node(
            "n_row",
            ComponentKindV2::Row,
            vec![],
            json!({ "gap": "sm" }),
        ),
        make_node(
            "n_grid",
            ComponentKindV2::Grid,
            vec![],
            json!({ "columns": 2 }),
        ),
        make_node(
            "n_card",
            ComponentKindV2::Card,
            vec![],
            json!({ "title": "Card Title" }),
        ),
        make_node(
            "n_text",
            ComponentKindV2::Text,
            vec![],
            json!({ "text": "Hello v2" }),
        ),
        make_node(
            "n_rich_text",
            ComponentKindV2::RichText,
            vec![],
            json!({ "markdown": "**Bold** text" }),
        ),
        make_node(
            "n_badge",
            ComponentKindV2::Badge,
            vec![],
            json!({ "label": "Active", "tone": "success" }),
        ),
        make_node(
            "n_button",
            ComponentKindV2::Button,
            vec![],
            json!({ "label": "Run", "actionId": "act_run", "variant": "primary" }),
        ),
        make_node(
            "n_text_input",
            ComponentKindV2::TextInput,
            vec![],
            json!({ "label": "Query", "placeholder": "Type here", "actionId": "act_query" }),
        ),
        make_node(
            "n_select",
            ComponentKindV2::Select,
            vec![],
            json!({ "label": "Mode", "options": ["Fast", "Deep"], "actionId": "act_mode" }),
        ),
        make_node(
            "n_toggle",
            ComponentKindV2::Toggle,
            vec![],
            json!({ "label": "Auto-compact", "checked": true, "actionId": "act_toggle" }),
        ),
        make_node(
            "n_form",
            ComponentKindV2::Form,
            vec![],
            json!({ "title": "Quick Form", "submitLabel": "Send", "actionId": "act_form" }),
        ),
        make_node(
            "n_tabs",
            ComponentKindV2::Tabs,
            vec![],
            json!({ "tabs": ["Overview", "Details"] }),
        ),
        make_node(
            "n_table",
            ComponentKindV2::Table,
            vec![],
            json!({ "columns": ["Key", "Val"], "rows": [["Tokens", "12k"]] }),
        ),
        make_node(
            "n_chart",
            ComponentKindV2::Chart,
            vec![],
            json!({ "title": "Usage", "series": [{"label": "Mon", "value": 10}, {"label": "Tue", "value": 25}] }),
        ),
        make_node(
            "n_progress",
            ComponentKindV2::Progress,
            vec![],
            json!({ "value": 64, "max": 100, "label": "Context" }),
        ),
        make_node("n_divider", ComponentKindV2::Divider, vec![], json!({})),
        make_node(
            "n_image",
            ComponentKindV2::Image,
            vec![],
            json!({ "alt": "Preview asset", "assetId": "asset_1" }),
        ),
        make_node(
            "n_error",
            ComponentKindV2::Error,
            vec![],
            json!({ "message": "Transient warning" }),
        ),
        make_node(
            "n_metric",
            ComponentKindV2::Metric,
            vec![],
            json!({ "label": "Cost", "value": "$0.14", "unit": "USD", "delta": "-5%" }),
        ),
        make_node(
            "n_callout",
            ComponentKindV2::Callout,
            vec![],
            json!({ "title": "Heads up", "text": "Quota near limit", "tone": "warning" }),
        ),
        make_node(
            "n_key_value",
            ComponentKindV2::KeyValue,
            vec![],
            json!({ "items": [{"key": "Model", "value": "Gemini"}, {"key": "Tier", "value": "1"}] }),
        ),
        make_node(
            "n_accordion",
            ComponentKindV2::Accordion,
            vec![],
            json!({ "title": "Advanced", "content": "Details inside" }),
        ),
        make_node(
            "n_list",
            ComponentKindV2::List,
            vec![],
            json!({ "items": ["Item A", "Item B"] }),
        ),
        make_node(
            "n_slider",
            ComponentKindV2::Slider,
            vec![],
            json!({ "label": "Temp", "min": 0, "max": 100, "value": 50, "actionId": "act_slider" }),
        ),
        make_node(
            "n_number_input",
            ComponentKindV2::NumberInput,
            vec![],
            json!({ "label": "Max Steps", "value": 5, "min": 1, "max": 20, "actionId": "act_num" }),
        ),
        make_node(
            "n_datetime_input",
            ComponentKindV2::DateTimeInput,
            vec![],
            json!({ "label": "Schedule", "value": "2026-12-09T10:00", "actionId": "act_dt" }),
        ),
        make_node(
            "n_choice_group",
            ComponentKindV2::ChoiceGroup,
            vec![],
            json!({ "label": "Format", "options": ["Concise", "Detailed"], "selected": "Concise", "actionId": "act_choice" }),
        ),
        make_node(
            "n_code_block",
            ComponentKindV2::CodeBlock,
            vec![],
            json!({ "language": "rust", "code": "fn main() { println!(\"hi\"); }" }),
        ),
    ];

    assert_eq!(nodes.len(), 29, "must cover all 29 UI IR v2 components");

    SurfaceV2 {
        schema_version: SCHEMA_VERSION_V2,
        catalog: CATALOG_ID_V2.to_string(),
        surface_id: "surf_all_29".to_string(),
        revision: 1,
        root: "root".to_string(),
        nodes,
        actions: Vec::new(),
        data_model: Some(Map::new()),
        title: Some("All 29 Components".to_string()),
        fallback_text: "Fallback".to_string(),
    }
}

#[test]
fn html_surface_renders_all_29_components_with_cui_t18_compliance() {
    let surface = build_all_29_components_surface();
    let ctx = HtmlRenderContext::new("ext.all29", "All 29 Demo", Some(SlotId::WorkspacePanels));
    let html = render_surface_v2_html(&surface, &ctx);

    let lower = html.to_ascii_lowercase();
    assert!(!lower.contains("<script"), "must never emit <script>");
    assert!(!lower.contains(" style="), "must never emit inline style=");
    assert!(!lower.contains(" onclick="), "must never emit onclick=");
    assert!(!lower.contains(" onerror="), "must never emit onerror=");
    assert!(!lower.contains(" onload="), "must never emit onload=");
    assert!(
        !lower.contains("javascript:"),
        "must never emit javascript:"
    );

    assert!(html.contains("data-ext-id=\"ext.all29\""));
    assert!(html.contains("data-action=\"act_run\""));
    assert!(html.contains("cui-touch-target"));
    assert!(html.contains("role=\"region\""));
    assert!(html.contains("role=\"progressbar\""));
    assert!(html.contains("role=\"tablist\""));
    assert!(html.contains("role=\"radiogroup\""));
    assert!(html.contains("cui-metric"));
    assert!(html.contains("cui-callout"));
    assert!(html.contains("cui-kv"));
    assert!(html.contains("cui-accordion"));
    assert!(html.contains("cui-list"));
    assert!(html.contains("cui-slider"));
    assert!(html.contains("cui-number-input"));
    assert!(html.contains("cui-datetime-input"));
    assert!(html.contains("cui-choice-group"));
    assert!(html.contains("cui-codeblock"));
}

#[test]
fn html_surface_escapes_xss_payloads_and_renders_notification_provenance_chrome() {
    let surface = SurfaceV2 {
        schema_version: SCHEMA_VERSION_V2,
        catalog: CATALOG_ID_V2.to_string(),
        surface_id: "surf_xss".to_string(),
        revision: 1,
        root: "root".to_string(),
        nodes: vec![make_node(
            "root",
            ComponentKindV2::Text,
            vec![],
            json!({ "text": "<script>alert(1)</script><img src=x onerror=alert(2)>" }),
        )],
        actions: Vec::new(),
        data_model: None,
        title: Some("\"><svg onload=alert(3)>".to_string()),
        fallback_text: "Safe fallback".to_string(),
    };

    let ctx = HtmlRenderContext::new(
        "ext.notifier",
        "Alert <Bot>",
        Some(SlotId::NotificationsItems),
    );
    let html = render_surface_v2_html(&surface, &ctx);

    assert!(!html.contains("<script>"));
    assert!(!html.contains("<img src=x"));
    assert!(!html.contains("<svg onload"));
    assert!(html.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));
    assert!(
        html.contains("[Extension: Alert &lt;Bot&gt;]"),
        "notifications.items must render escaped host provenance chrome"
    );

    let fallback = render_unsupported_component_badge("<UnknownWidget>", "ext.bad");
    assert!(fallback.contains("cui-unsupported"));
    assert!(fallback.contains("&lt;UnknownWidget&gt;"));
    assert!(!fallback.contains("<UnknownWidget>"));
}

#[test]
fn host_projection_adapts_desktop_vs_mobile_and_enforces_safe_mode_and_mobile_cap() {
    let (theme, _) = resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
    let mut slots: HashMap<SlotId, Vec<HostSlotEntry>> = HashMap::new();

    slots.insert(
        SlotId::WorkspacePanels,
        vec![HostSlotEntry {
            extension_id: "ext.progress".to_string(),
            contribution_id: "panel".to_string(),
            display_name: "Agent Progress".to_string(),
            slot: SlotId::WorkspacePanels,
            surface_id: Some("s1".to_string()),
            surface: None,
            priority: 100,
            shortcut: Some("alt+p".to_string()),
            route: None,
            command: None,
        }],
    );
    slots.insert(
        SlotId::ChatHeaderActions,
        vec![HostSlotEntry {
            extension_id: "ext.translate".to_string(),
            contribution_id: "act".to_string(),
            display_name: "Translator".to_string(),
            slot: SlotId::ChatHeaderActions,
            surface_id: None,
            surface: None,
            priority: 80,
            shortcut: Some("alt+t".to_string()),
            route: None,
            command: None,
        }],
    );
    slots.insert(
        SlotId::HomeLayout,
        vec![HostSlotEntry {
            extension_id: "ext.home".to_string(),
            contribution_id: "home".to_string(),
            display_name: "Custom Home".to_string(),
            slot: SlotId::HomeLayout,
            surface_id: None,
            surface: None,
            priority: 70,
            shortcut: None,
            route: None,
            command: None,
        }],
    );
    slots.insert(
        SlotId::NotificationsItems,
        vec![HostSlotEntry {
            extension_id: "ext.cost".to_string(),
            contribution_id: "notif".to_string(),
            display_name: "Cost Tracker".to_string(),
            slot: SlotId::NotificationsItems,
            surface_id: None,
            surface: None,
            priority: 60,
            shortcut: None,
            route: None,
            command: None,
        }],
    );

    let input = HostCompositionInput {
        config_revision: 3,
        safe_mode: false,
        safe_mode_reason: None,
        slots,
        theme: theme.clone(),
    };

    // Desktop projection
    let desktop = project_host_view(&input, TargetPlatform::Desktop, 1440);
    assert_eq!(desktop.viewport_class, ViewportClass::Desktop);
    assert!(!desktop.interaction.hover_to_tap_or_long_press);
    assert_eq!(desktop.interaction.grid_columns, 3);
    assert_eq!(
        desktop.slots[&SlotId::WorkspacePanels].presentation,
        SlotPresentationMode::Inline
    );
    assert_eq!(
        desktop.slots[&SlotId::ChatHeaderActions].presentation,
        SlotPresentationMode::Inline
    );
    assert!(desktop.slots[&SlotId::HomeLayout].standard_ui_fallback_available);
    assert_eq!(
        desktop.slots[&SlotId::NotificationsItems].visible_items[0]
            .provenance_badge
            .as_deref(),
        Some("[Extension: Cost Tracker]")
    );

    // Mobile narrow projection
    let mobile = project_host_view(&input, TargetPlatform::Android, 375);
    assert_eq!(mobile.viewport_class, ViewportClass::CompactMobile);
    assert!(mobile.interaction.hover_to_tap_or_long_press);
    assert_eq!(mobile.interaction.min_touch_target_px, 44);
    assert_eq!(mobile.interaction.grid_columns, 1);
    assert_eq!(
        mobile.slots[&SlotId::WorkspacePanels].presentation,
        SlotPresentationMode::BottomSheet
    );
    assert_eq!(
        mobile.slots[&SlotId::ChatHeaderActions].presentation,
        SlotPresentationMode::OverflowMenu
    );
    assert_eq!(
        mobile.slots[&SlotId::HomeLayout].presentation,
        SlotPresentationMode::SingleColumnStack
    );
    assert_eq!(mobile.slots[&SlotId::HomeLayout].columns, 1);

    // Mobile 12-extension visible cap
    let mut many_slots: HashMap<SlotId, Vec<HostSlotEntry>> = HashMap::new();
    let entries: Vec<HostSlotEntry> = (0..16)
        .map(|i| HostSlotEntry {
            extension_id: format!("ext.item-{i:02}"),
            contribution_id: format!("c-{i:02}"),
            display_name: format!("Ext {i}"),
            slot: SlotId::HomeWidgets,
            surface_id: None,
            surface: None,
            priority: 100 - i,
            shortcut: None,
            route: None,
            command: None,
        })
        .collect();
    many_slots.insert(SlotId::HomeWidgets, entries);
    let many_input = HostCompositionInput {
        config_revision: 4,
        safe_mode: false,
        safe_mode_reason: None,
        slots: many_slots,
        theme: theme.clone(),
    };
    let mobile_capped = project_host_view(&many_input, TargetPlatform::Ios, 390);
    assert!(mobile_capped.total_visible_extensions <= MAX_MOBILE_VISIBLE_EXTENSIONS);
    assert!(
        mobile_capped.mobile_cap_overflowed > 0
            || !mobile_capped.slots[&SlotId::HomeWidgets]
                .overflow_items
                .is_empty()
    );

    // Safe Mode: extensions suppressed, recovery banner independent of Extension Host
    let safe_input = HostCompositionInput {
        config_revision: 5,
        safe_mode: true,
        safe_mode_reason: Some("3 consecutive crashes".to_string()),
        slots: input.slots,
        theme,
    };
    let safe_view = project_host_view(&safe_input, TargetPlatform::Desktop, 1280);
    assert!(safe_view.safe_mode.active);
    assert!(safe_view.safe_mode.independent_of_extension_host);
    assert!(safe_view.safe_mode.can_run_bisect);
    assert!(safe_view.safe_mode.can_rollback_lkg);
    assert_eq!(safe_view.total_visible_extensions, 0);
    assert!(
        safe_view
            .slots
            .values()
            .all(|slot| slot.visible_items.is_empty() && slot.overflow_items.is_empty())
    );
}
