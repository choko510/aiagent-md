use client_render_egui::{
    AuthStatus, PendingApprovalBanner, RenderOutput, SurfaceRenderState, SurfaceRenderer,
    TrustedShellChrome, TrustedShellEvents, TrustedShellState, apply_theme_to_egui,
};
use client_theme::{ProtectedShellInvariants, builtin_dark, builtin_snapshots};
use client_ui_model::{ComponentKind, RejectCode, validate_surface_str, validate_surface_value};
use egui::RawInput;
use serde_json::json;
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

fn fixture_path(name: &str) -> PathBuf {
    let from_ws = Path::new("../../ui-shared/fixtures/ir-v1").join(name);
    if from_ws.exists() {
        return from_ws;
    }
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../ui-shared/fixtures/ir-v1")
        .join(name)
}

fn run_headless(
    ctx: &egui::Context,
    mut f: impl FnMut(&mut egui::Ui),
) -> egui::FullOutput {
    let input = RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(1280.0, 800.0),
        )),
        ..Default::default()
    };
    ctx.run_ui(input, |ui| {
        egui::CentralPanel::default().show(ui, |ui| {
            egui::ScrollArea::vertical().show(ui, |ui| {
                f(ui);
            });
        });
    })
}

#[test]
fn headless_renders_valid_fixtures_and_all_19_components() {
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    apply_theme_to_egui(&ctx, &theme);

    let mut seen_kinds = HashSet::new();

    // 1. Usage dashboard fixture across all 3 tabs (overview=Chart, breakdown=Table, diagnostics=Error)
    let dash_raw = fs::read_to_string(fixture_path("valid_usage_dashboard.json")).unwrap();
    let dash = validate_surface_str(&dash_raw).value.unwrap();
    let mut dash_state = SurfaceRenderState::default();

    for tab_id in ["overview", "breakdown", "diagnostics"] {
        dash_state
            .active_tabs
            .insert("main-tabs".to_string(), tab_id.to_string());
        let mut out = RenderOutput::default();
        let full = run_headless(&ctx, |ui| {
            out = SurfaceRenderer::render_surface(ui, &dash, &theme, &mut dash_state);
        });
        assert!(!full.shapes.is_empty());
        assert!(!out.rendered_fallback);
        for k in out.rendered_kinds {
            seen_kinds.insert(k);
        }
        full.drop_without_applying_deltas();
    }

    // 2. Travel itinerary fixture (Image artifact placeholder, RichText, Form, TextInput, Divider, Select, Toggle, Button)
    let travel_raw = fs::read_to_string(fixture_path("valid_travel_itinerary_widget.json")).unwrap();
    let travel = validate_surface_str(&travel_raw).value.unwrap();
    let mut travel_state = SurfaceRenderState::default();
    let mut out_travel = RenderOutput::default();
    let full_travel = run_headless(&ctx, |ui| {
        out_travel = SurfaceRenderer::render_surface(ui, &travel, &theme, &mut travel_state);
    });
    assert!(!full_travel.shapes.is_empty());
    assert!(!out_travel.rendered_fallback);
    for k in out_travel.rendered_kinds {
        seen_kinds.insert(k);
    }
    full_travel.drop_without_applying_deltas();

    // Verify all 19 catalog components rendered across the two official fixtures!
    let all_19: HashSet<ComponentKind> = ComponentKind::ALL.into_iter().collect();
    assert_eq!(seen_kinds, all_19);
}

#[test]
fn headless_renders_line_chart_paged_table_and_all_builtin_themes() {
    let ctx = egui::Context::default();
    let rows: Vec<_> = (0..15)
        .map(|i| json!({ "name": format!("row-{i}"), "val": i * 10 }))
        .collect();

    let surface_json = json!({
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "surf-line-and-table",
        "revision": 1,
        "root": "root",
        "fallbackText": "fallback",
        "actions": [],
        "nodes": [
            { "id": "root", "kind": "Column", "children": ["line-chart", "paged-table", "vdiv", "md"] },
            {
                "id": "line-chart",
                "kind": "Chart",
                "props": {
                    "chartType": "line",
                    "title": "Latency",
                    "xLabel": "Step",
                    "yLabel": "ms",
                    "series": [{
                        "name": "p95",
                        "points": [
                            { "x": "1", "y": 12.5 },
                            { "x": "2", "y": 16.0 },
                            { "x": "3", "y": 14.2 }
                        ]
                    }]
                }
            },
            {
                "id": "paged-table",
                "kind": "Table",
                "props": {
                    "caption": "Paged Rows",
                    "pageSize": 5,
                    "columns": [
                        { "key": "name", "label": "Name" },
                        { "key": "val", "label": "Value", "align": "end" }
                    ],
                    "rows": rows
                }
            },
            { "id": "vdiv", "kind": "Divider", "props": { "orientation": "vertical" } },
            {
                "id": "md",
                "kind": "RichText",
                "props": { "markdown": "# Heading\n## Sub\n- bullet\n```\ncode()\n```" }
            }
        ]
    });

    let surf = validate_surface_value(&surface_json).value.unwrap();
    let mut state = SurfaceRenderState::default();

    for theme in builtin_snapshots() {
        apply_theme_to_egui(&ctx, &theme);
        let mut out = RenderOutput::default();
        let full = run_headless(&ctx, |ui| {
            out = SurfaceRenderer::render_surface(ui, &surf, &theme, &mut state);
        });
        assert!(!full.shapes.is_empty());
        assert!(out.rendered_kinds.contains(&ComponentKind::Chart));
        assert!(out.rendered_kinds.contains(&ComponentKind::Table));
        full.drop_without_applying_deltas();
    }
}

#[test]
fn headless_trusted_shell_chrome_enforces_non_hideable_bounds() {
    let ctx = egui::Context::default();
    let inv = ProtectedShellInvariants::builtin_default();
    assert!(inv.palette.verify_wcag_contrast());
    assert!(!inv.allow_hide_approval_or_stop);
    assert!(!inv.allow_mutate_layout_shell);
    assert_eq!(inv.protected_button_opacity, 1.0);

    let state = TrustedShellState {
        auth_status: AuthStatus::NeedsReauth {
            reason: "Session expired".to_string(),
        },
        pending_approval: Some(PendingApprovalBanner {
            approval_id: "appr-1".to_string(),
            tool_key: "connector.hotel_inquiry".to_string(),
            summary: "Send inquiry to Ryokan".to_string(),
        }),
        emergency_stop_active: false,
    };

    let mut events = TrustedShellEvents::default();
    let full = run_headless(&ctx, |ui| {
        events = TrustedShellChrome::render(ui, &state, &inv);
    });
    assert!(!full.shapes.is_empty());

    let auth_rect = events.rendered_auth_rect.expect("auth rect rendered");
    let stop_rect = events.rendered_stop_rect.expect("stop rect rendered");
    let appr_rect = events
        .rendered_approval_rect
        .expect("approval rect rendered");

    assert!(auth_rect.width() >= 100.0 && auth_rect.height() >= 24.0);
    assert!(stop_rect.width() >= 130.0 && stop_rect.height() >= 30.0);
    assert!(appr_rect.width() > 0.0 && appr_rect.height() > 0.0);

    full.drop_without_applying_deltas();
}

#[test]
fn headless_malformed_surface_degrades_gracefully_to_fallback_text() {
    let ctx = egui::Context::default();
    let theme = builtin_dark();
    let mut state = SurfaceRenderState::default();

    let malformed_raw = r#"{"schemaVersion":99,"catalog":"evil.v9","fallbackText":"安全なフォールバックテキスト","nodes":[{"id":"r","kind":"RawHtmlEmbed"}]}"#;
    let res = validate_surface_str(malformed_raw);
    assert!(!res.valid);
    assert_eq!(res.reject_code, Some(RejectCode::INVALID_SCHEMA_VERSION));

    let mut out = RenderOutput::default();
    let full = run_headless(&ctx, |ui| {
        out = SurfaceRenderer::render_or_fallback(
            ui,
            &res,
            Some("安全なフォールバックテキスト"),
            &theme,
            &mut state,
        );
    });
    assert!(out.rendered_fallback);
    assert!(out.rendered_kinds.is_empty());
    assert!(!full.shapes.is_empty());
    full.drop_without_applying_deltas();

    // Completely invalid JSON without fallback hint also renders cleanly without panicking
    let broken_res = validate_surface_str("{not json");
    assert!(!broken_res.valid);
    let mut out2 = RenderOutput::default();
    let full2 = run_headless(&ctx, |ui| {
        out2 = SurfaceRenderer::render_or_fallback(ui, &broken_res, None, &theme, &mut state);
    });
    assert!(out2.rendered_fallback);
    assert!(!full2.shapes.is_empty());
    full2.drop_without_applying_deltas();
}
