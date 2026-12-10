use client_render_egui::{
    SlotStripItem, SurfaceV2RenderState, apply_theme_v2_to_egui, hex_to_color32,
    render_extension_slot_strip, render_protected_shell_v2_chrome, render_surface_v2,
};
use client_theme::{DensityV2, SemanticTokensV2, ThemeLayerPatchV2, resolve_theme_v2};
use client_ui_model::{
    CATALOG_ID_V2, ComponentKindV2, SCHEMA_VERSION_V2, SlotId, SurfaceV2, UiNodeV2,
};
use serde_json::{Map, Value, json};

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

fn build_all_29_surface() -> SurfaceV2 {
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
            json!({}),
        ),
        make_node("n_row", ComponentKindV2::Row, vec![], json!({})),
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
            json!({ "title": "Card" }),
        ),
        make_node(
            "n_text",
            ComponentKindV2::Text,
            vec![],
            json!({ "text": "Hello" }),
        ),
        make_node(
            "n_rich_text",
            ComponentKindV2::RichText,
            vec![],
            json!({ "markdown": "MD" }),
        ),
        make_node(
            "n_badge",
            ComponentKindV2::Badge,
            vec![],
            json!({ "label": "OK", "tone": "success" }),
        ),
        make_node(
            "n_button",
            ComponentKindV2::Button,
            vec![],
            json!({ "label": "Go", "actionId": "act_go" }),
        ),
        make_node(
            "n_text_input",
            ComponentKindV2::TextInput,
            vec![],
            json!({ "label": "Name" }),
        ),
        make_node(
            "n_select",
            ComponentKindV2::Select,
            vec![],
            json!({ "label": "Env", "options": ["Dev", "Prod"] }),
        ),
        make_node(
            "n_toggle",
            ComponentKindV2::Toggle,
            vec![],
            json!({ "label": "Live" }),
        ),
        make_node(
            "n_form",
            ComponentKindV2::Form,
            vec![],
            json!({ "title": "Form" }),
        ),
        make_node(
            "n_tabs",
            ComponentKindV2::Tabs,
            vec![],
            json!({ "tabs": ["One", "Two"] }),
        ),
        make_node(
            "n_table",
            ComponentKindV2::Table,
            vec![],
            json!({ "columns": ["A"], "rows": [["1"]] }),
        ),
        make_node(
            "n_chart",
            ComponentKindV2::Chart,
            vec![],
            json!({ "title": "Chart", "series": [{"label": "A", "value": 10}] }),
        ),
        make_node(
            "n_progress",
            ComponentKindV2::Progress,
            vec![],
            json!({ "value": 50, "max": 100 }),
        ),
        make_node("n_divider", ComponentKindV2::Divider, vec![], json!({})),
        make_node(
            "n_image",
            ComponentKindV2::Image,
            vec![],
            json!({ "alt": "Logo" }),
        ),
        make_node(
            "n_error",
            ComponentKindV2::Error,
            vec![],
            json!({ "message": "Err" }),
        ),
        make_node(
            "n_metric",
            ComponentKindV2::Metric,
            vec![],
            json!({ "label": "CPU", "value": "12%" }),
        ),
        make_node(
            "n_callout",
            ComponentKindV2::Callout,
            vec![],
            json!({ "title": "Note", "text": "Info", "tone": "info" }),
        ),
        make_node(
            "n_key_value",
            ComponentKindV2::KeyValue,
            vec![],
            json!({ "items": [{"key": "K", "value": "V"}] }),
        ),
        make_node(
            "n_accordion",
            ComponentKindV2::Accordion,
            vec![],
            json!({ "title": "More", "content": "Body" }),
        ),
        make_node(
            "n_list",
            ComponentKindV2::List,
            vec![],
            json!({ "items": ["A", "B"] }),
        ),
        make_node(
            "n_slider",
            ComponentKindV2::Slider,
            vec![],
            json!({ "label": "Gain", "min": 0, "max": 10, "value": 5 }),
        ),
        make_node(
            "n_number_input",
            ComponentKindV2::NumberInput,
            vec![],
            json!({ "label": "Count", "value": 3 }),
        ),
        make_node(
            "n_datetime_input",
            ComponentKindV2::DateTimeInput,
            vec![],
            json!({ "label": "When", "value": "2026-12-09" }),
        ),
        make_node(
            "n_choice_group",
            ComponentKindV2::ChoiceGroup,
            vec![],
            json!({ "label": "Pick", "options": ["X", "Y"] }),
        ),
        make_node(
            "n_code_block",
            ComponentKindV2::CodeBlock,
            vec![],
            json!({ "language": "rust", "code": "let x = 1;" }),
        ),
    ];

    SurfaceV2 {
        schema_version: SCHEMA_VERSION_V2,
        catalog: CATALOG_ID_V2.to_string(),
        surface_id: "surf_egui_all_29".to_string(),
        revision: 1,
        root: "root".to_string(),
        nodes,
        actions: Vec::new(),
        data_model: Some(Map::new()),
        title: Some("All 29 egui".to_string()),
        fallback_text: "Fallback".to_string(),
    }
}

#[test]
fn apply_theme_v2_to_egui_maps_semantic_tokens_and_density() {
    let patch = ThemeLayerPatchV2 {
        background: Some("#10141A".to_string()),
        foreground: Some("#F0F6FC".to_string()),
        accent: Some("#2F81F7".to_string()),
        density: Some(DensityV2::Spacious),
        ..Default::default()
    };
    let (resolved, _) = resolve_theme_v2(
        &SemanticTokensV2::builtin_dark(),
        Some(&patch),
        None,
        None,
        true,
    );

    let ctx = egui::Context::default();
    apply_theme_v2_to_egui(&ctx, &resolved);

    let visuals = ctx.style_of(egui::Theme::Dark).visuals.clone();
    assert_eq!(
        visuals.panel_fill,
        hex_to_color32(&resolved.tokens.background)
    );
    assert_eq!(
        visuals.selection.bg_fill,
        hex_to_color32(&resolved.tokens.accent)
    );
}

#[test]
fn render_surface_v2_renders_all_29_components_in_headless_egui() {
    let (theme, _) = resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
    let surface = build_all_29_surface();
    let mut state = SurfaceV2RenderState::default();
    let ctx = egui::Context::default();

    let mut rendered_nodes = 0;
    let mut rendered_kinds = Vec::new();
    let mut full = ctx.run_ui(egui::RawInput::default(), |ui| {
        let out = render_surface_v2(ui, &surface, &theme, &mut state);
        rendered_nodes = out.rendered_nodes;
        rendered_kinds = out.rendered_kinds;
    });
    full.textures_delta.clear();

    assert_eq!(rendered_nodes, 29);
    assert_eq!(rendered_kinds.len(), 29);
    assert!(rendered_kinds.contains(&ComponentKindV2::Metric));
    assert!(rendered_kinds.contains(&ComponentKindV2::CodeBlock));
    assert!(rendered_kinds.contains(&ComponentKindV2::DateTimeInput));
}

#[test]
fn render_extension_slot_strip_and_protected_shell_v2_chrome_work_headless() {
    let (theme, _) = resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
    let surface = SurfaceV2 {
        schema_version: SCHEMA_VERSION_V2,
        catalog: CATALOG_ID_V2.to_string(),
        surface_id: "surf_notif".to_string(),
        revision: 1,
        root: "n1".to_string(),
        nodes: vec![make_node(
            "n1",
            ComponentKindV2::Text,
            vec![],
            json!({ "text": "Budget alert" }),
        )],
        actions: Vec::new(),
        data_model: None,
        title: None,
        fallback_text: "Alert".to_string(),
    };

    let mut state = SurfaceV2RenderState::default();
    let ctx = egui::Context::default();
    let mut provenance_rendered = false;
    let mut ext_count = 0;

    let mut full = ctx.run_ui(egui::RawInput::default(), |ui| {
        let _events = render_protected_shell_v2_chrome(
            ui,
            &theme.protected_shell,
            true,
            Some("safe mode test"),
        );
        let items = [SlotStripItem {
            extension_id: "ext.cost-tracker",
            display_name: "Cost Tracker",
            surface: &surface,
        }];
        let strip =
            render_extension_slot_strip(ui, SlotId::NotificationsItems, &items, &theme, &mut state);
        provenance_rendered = strip.provenance_chrome_rendered;
        ext_count = strip.rendered_extensions;
    });
    full.textures_delta.clear();

    assert!(
        provenance_rendered,
        "notifications.items must render provenance chrome"
    );
    assert_eq!(ext_count, 1);
}
