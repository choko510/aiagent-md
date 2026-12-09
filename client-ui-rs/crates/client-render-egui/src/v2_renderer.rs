use crate::binding::{resolve_binding, value_to_display_string};
use client_theme::{
    DensityV2, EffectiveColorScheme, ProtectedShellTokens, ResolvedThemeV2, parse_hex_rgb,
};
use client_ui_model::{
    ComponentKindV2, EvalBudget, MAX_DEPTH, SlotId, SurfaceV2, UiNodeV2, eval_expr,
    parse_expr_value,
};
use egui::{Color32, CornerRadius, Frame, Margin, RichText, Stroke, Visuals};
use serde_json::{Map, Value};
use std::collections::HashMap;

pub fn hex_to_color32(hex: &str) -> Color32 {
    if let Some((r, g, b)) = parse_hex_rgb(hex) {
        let a = if hex.len() == 9 {
            u8::from_str_radix(&hex[7..9], 16).unwrap_or(255)
        } else {
            255
        };
        Color32::from_rgba_unmultiplied(r, g, b, a)
    } else {
        Color32::from_rgb(128, 128, 128)
    }
}

/// Applies a resolved Theme v2 (`ResolvedThemeV2`) to an `egui::Context` using semantic tokens.
pub fn apply_theme_v2_to_egui(ctx: &egui::Context, resolved: &ResolvedThemeV2) {
    let t = &resolved.tokens;
    let mut visuals = match resolved.effective_color_scheme {
        EffectiveColorScheme::Light => Visuals::light(),
        EffectiveColorScheme::Dark => Visuals::dark(),
    };

    let bg = hex_to_color32(&t.background);
    let fg = hex_to_color32(&t.foreground);
    let surf = hex_to_color32(&t.surface);
    let elev = hex_to_color32(&t.surface_elevated);
    let accent = hex_to_color32(&t.accent);
    let accent_fg = hex_to_color32(&t.accent_foreground);
    let border = hex_to_color32(&t.border);

    let r_sm = t.radius_sm_px.round().clamp(0.0, 255.0) as u8;
    let r_md = t.radius_md_px.round().clamp(0.0, 255.0) as u8;
    let r_lg = t.radius_lg_px.round().clamp(0.0, 255.0) as u8;

    visuals.panel_fill = bg;
    visuals.window_fill = surf;
    visuals.extreme_bg_color = elev;
    visuals.selection.bg_fill = accent;
    visuals.selection.stroke = Stroke::new(
        resolved.protected_shell.min_focus_outline_px.max(1.5),
        accent_fg,
    );

    visuals.widgets.noninteractive.bg_fill = surf;
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0, fg);
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0, border);
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(r_sm);

    visuals.widgets.inactive.bg_fill = elev;
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0, fg);
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0, border);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(r_md);

    visuals.widgets.hovered.bg_fill = elev;
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0, fg);
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.5, accent);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(r_md);

    visuals.widgets.active.bg_fill = accent;
    visuals.widgets.active.fg_stroke = Stroke::new(1.0, accent_fg);
    visuals.widgets.active.corner_radius = CornerRadius::same(r_md);

    visuals.window_corner_radius = CornerRadius::same(r_lg);
    visuals.window_stroke = Stroke::new(1.0, border);

    let egui_theme = match resolved.effective_color_scheme {
        EffectiveColorScheme::Light => egui::Theme::Light,
        EffectiveColorScheme::Dark => egui::Theme::Dark,
    };
    let density_mult = match t.density {
        DensityV2::Compact => 0.75,
        DensityV2::Comfortable => 1.0,
        DensityV2::Spacious => 1.35,
    };
    let spacing = (t.spacing_unit_px * 2.0 * density_mult).clamp(4.0, 24.0);

    ctx.set_theme(egui_theme);
    ctx.set_visuals_of(egui_theme, visuals);
    ctx.style_mut_of(egui_theme, |style| {
        style.spacing.item_spacing = egui::vec2(spacing, spacing);
    });
}

#[derive(Debug, Clone, Default)]
pub struct SurfaceV2RenderState {
    pub text_values: HashMap<String, String>,
    pub bool_values: HashMap<String, bool>,
    pub number_values: HashMap<String, f64>,
    pub choice_values: HashMap<String, String>,
    pub active_tabs: HashMap<String, usize>,
}

#[derive(Debug, Clone, Default)]
pub struct SurfaceV2RenderOutput {
    pub rendered_nodes: usize,
    pub rendered_kinds: Vec<ComponentKindV2>,
    pub triggered_actions: Vec<String>,
}

fn resolve_text_prop(
    props: Option<&Map<String, Value>>,
    key: &str,
    data_model: &Value,
    budget: &mut EvalBudget,
) -> String {
    let Some(p) = props else {
        return String::new();
    };
    if let Some(expr_val) = p.get("expr")
        && let Ok(ast) = parse_expr_value(expr_val)
        && let Ok(val) = eval_expr(&ast, data_model, budget)
    {
        return value_to_display_string(&val);
    }
    if let Some(binding) = p.get("binding").and_then(Value::as_str)
        && let Some(val) = resolve_binding(data_model.as_object(), binding)
    {
        return value_to_display_string(val);
    }
    p.get(key)
        .map(value_to_display_string)
        .unwrap_or_default()
}

fn prop_str<'a>(props: Option<&'a Map<String, Value>>, key: &str) -> &'a str {
    props
        .and_then(|p| p.get(key))
        .and_then(Value::as_str)
        .unwrap_or("")
}

fn prop_f64(props: Option<&Map<String, Value>>, key: &str, default: f64) -> f64 {
    props
        .and_then(|p| p.get(key))
        .and_then(Value::as_f64)
        .filter(|f| f.is_finite())
        .unwrap_or(default)
}

fn tone_color(tone: &str, theme: &ResolvedThemeV2) -> Color32 {
    match tone {
        "danger" => hex_to_color32(&theme.tokens.danger),
        "warning" => hex_to_color32(&theme.tokens.warning),
        "success" => hex_to_color32(&theme.tokens.success),
        "info" => hex_to_color32(&theme.tokens.accent),
        _ => hex_to_color32(&theme.tokens.foreground),
    }
}

/// Renders all 29 UI IR v2 components (`aiagent.rich.v2`) into an `egui::Ui`.
pub fn render_surface_v2(
    ui: &mut egui::Ui,
    surface: &SurfaceV2,
    theme: &ResolvedThemeV2,
    state: &mut SurfaceV2RenderState,
) -> SurfaceV2RenderOutput {
    let mut node_map: HashMap<&str, &UiNodeV2> = HashMap::with_capacity(surface.nodes.len());
    for n in &surface.nodes {
        node_map.insert(n.id.as_str(), n);
    }

    let data_model = surface
        .data_model
        .as_ref()
        .map(|m| Value::Object(m.clone()))
        .unwrap_or(Value::Null);
    let mut budget = EvalBudget::default();
    let mut out = SurfaceV2RenderOutput::default();

    if let Some(title) = &surface.title {
        ui.label(
            RichText::new(title)
                .strong()
                .size(theme.tokens.font_size_base_px + 1.0)
                .color(hex_to_color32(&theme.tokens.foreground)),
        );
    }

    if let Some(root) = node_map.get(surface.root.as_str()) {
        render_node_v2(
            ui,
            root,
            &node_map,
            &data_model,
            theme,
            state,
            &mut budget,
            1,
            &mut out,
        );
    } else {
        ui.label(RichText::new(&surface.fallback_text).color(hex_to_color32(&theme.tokens.warning)));
    }

    out
}

#[allow(clippy::too_many_arguments)]
fn render_children_v2(
    ui: &mut egui::Ui,
    node: &UiNodeV2,
    node_map: &HashMap<&str, &UiNodeV2>,
    data_model: &Value,
    theme: &ResolvedThemeV2,
    state: &mut SurfaceV2RenderState,
    budget: &mut EvalBudget,
    depth: usize,
    out: &mut SurfaceV2RenderOutput,
) {
    if let Some(children) = &node.children {
        for cid in children {
            if let Some(child) = node_map.get(cid.as_str()) {
                render_node_v2(
                    ui,
                    child,
                    node_map,
                    data_model,
                    theme,
                    state,
                    budget,
                    depth + 1,
                    out,
                );
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn render_node_v2(
    ui: &mut egui::Ui,
    node: &UiNodeV2,
    node_map: &HashMap<&str, &UiNodeV2>,
    data_model: &Value,
    theme: &ResolvedThemeV2,
    state: &mut SurfaceV2RenderState,
    budget: &mut EvalBudget,
    depth: usize,
    out: &mut SurfaceV2RenderOutput,
) {
    if depth > MAX_DEPTH {
        return;
    }

    if let Some(when_ast) = &node.when {
        let visible = match eval_expr(when_ast, data_model, budget) {
            Ok(Value::Bool(b)) => b,
            Ok(Value::Null) => false,
            Ok(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
            Ok(Value::String(s)) => !s.is_empty(),
            Ok(_) => true,
            Err(_) => false,
        };
        if !visible {
            return;
        }
    }

    out.rendered_nodes += 1;
    out.rendered_kinds.push(node.kind);

    let props = node.props.as_ref();
    let fg = hex_to_color32(&theme.tokens.foreground);
    let surf = hex_to_color32(&theme.tokens.surface);
    let elev = hex_to_color32(&theme.tokens.surface_elevated);
    let border = hex_to_color32(&theme.tokens.border);
    let accent = hex_to_color32(&theme.tokens.accent);

    match node.kind {
        ComponentKindV2::Text => {
            let text = resolve_text_prop(props, "text", data_model, budget);
            let mut rt = RichText::new(text).color(fg);
            match prop_str(props, "variant") {
                "heading" => rt = rt.strong().size(theme.tokens.font_size_base_px + 4.0),
                "subheading" => rt = rt.strong().size(theme.tokens.font_size_base_px + 2.0),
                "code" => rt = rt.monospace(),
                _ => {}
            }
            ui.label(rt);
        }
        ComponentKindV2::RichText => {
            let md = resolve_text_prop(props, "markdown", data_model, budget);
            ui.label(RichText::new(md).color(fg));
        }
        ComponentKindV2::Column => {
            ui.vertical(|ui| {
                render_children_v2(ui, node, node_map, data_model, theme, state, budget, depth, out);
            });
        }
        ComponentKindV2::Row => {
            ui.horizontal_wrapped(|ui| {
                render_children_v2(ui, node, node_map, data_model, theme, state, budget, depth, out);
            });
        }
        ComponentKindV2::Grid => {
            let cols = props
                .and_then(|p| p.get("columns"))
                .and_then(Value::as_u64)
                .unwrap_or(2)
                .clamp(1, 6) as usize;
            egui::Grid::new(&node.id).num_columns(cols).show(ui, |ui| {
                if let Some(children) = &node.children {
                    for (idx, cid) in children.iter().enumerate() {
                        if let Some(child) = node_map.get(cid.as_str()) {
                            render_node_v2(
                                ui,
                                child,
                                node_map,
                                data_model,
                                theme,
                                state,
                                budget,
                                depth + 1,
                                out,
                            );
                        }
                        if (idx + 1) % cols == 0 {
                            ui.end_row();
                        }
                    }
                }
            });
        }
        ComponentKindV2::Divider => {
            ui.separator();
        }
        ComponentKindV2::Card => {
            let r = theme.tokens.radius_md_px.round().clamp(0.0, 255.0) as u8;
            Frame::new()
                .fill(surf)
                .stroke(Stroke::new(1.0, border))
                .corner_radius(CornerRadius::same(r))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    let title = prop_str(props, "title");
                    if !title.is_empty() {
                        ui.label(RichText::new(title).strong().color(fg));
                    }
                    let subtitle = prop_str(props, "subtitle");
                    if !subtitle.is_empty() {
                        ui.label(RichText::new(subtitle).size(11.5).color(border));
                    }
                    render_children_v2(
                        ui, node, node_map, data_model, theme, state, budget, depth, out,
                    );
                });
        }
        ComponentKindV2::Image => {
            let alt = prop_str(props, "alt");
            let aref = prop_str(props, "artifactRef");
            ui.label(RichText::new(format!("[Image: {alt} ({aref})]")).color(fg));
        }
        ComponentKindV2::Badge => {
            let label = resolve_text_prop(props, "label", data_model, budget);
            let tone = tone_color(prop_str(props, "tone"), theme);
            Frame::new()
                .fill(elev)
                .stroke(Stroke::new(1.0, tone))
                .corner_radius(CornerRadius::same(4))
                .inner_margin(Margin::symmetric(6, 2))
                .show(ui, |ui| {
                    ui.label(RichText::new(label).size(11.5).strong().color(tone));
                });
        }
        ComponentKindV2::Progress => {
            let val = prop_f64(props, "value", 0.0);
            let max = prop_f64(props, "max", 100.0).max(1.0);
            let frac = (val / max).clamp(0.0, 1.0) as f32;
            ui.add(egui::ProgressBar::new(frac).text(prop_str(props, "label")));
        }
        ComponentKindV2::Table => {
            egui::Grid::new(format!("tbl_{}", node.id)).striped(true).show(ui, |ui| {
                if let Some(cols) = props.and_then(|p| p.get("columns")).and_then(Value::as_array) {
                    for col in cols {
                        let lbl = col
                            .get("label")
                            .and_then(Value::as_str)
                            .or_else(|| col.as_str())
                            .unwrap_or("");
                        ui.label(RichText::new(lbl).strong().color(fg));
                    }
                    ui.end_row();
                }
                if let Some(rows) = props.and_then(|p| p.get("rows")).and_then(Value::as_array) {
                    for row in rows {
                        if let Some(arr) = row.as_array() {
                            for cell in arr {
                                ui.label(value_to_display_string(cell));
                            }
                        } else if let Some(obj) = row.as_object() {
                            for v in obj.values() {
                                ui.label(value_to_display_string(v));
                            }
                        }
                        ui.end_row();
                    }
                }
            });
        }
        ComponentKindV2::Chart => {
            let title = prop_str(props, "title");
            let ctype = prop_str(props, "chartType");
            ui.label(RichText::new(format!("[Chart ({ctype}): {title}]")).color(accent));
        }
        ComponentKindV2::Button => {
            let label = prop_str(props, "label");
            let action = prop_str(props, "actionId");
            if ui.button(label).clicked() && !action.is_empty() {
                out.triggered_actions.push(action.to_string());
            }
        }
        ComponentKindV2::Toggle => {
            let label = prop_str(props, "label");
            let entry = state.bool_values.entry(node.id.clone()).or_insert_with(|| {
                props
                    .and_then(|p| p.get("checked"))
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
            });
            if ui.checkbox(entry, label).changed() {
                let action = prop_str(props, "actionId");
                if !action.is_empty() {
                    out.triggered_actions.push(action.to_string());
                }
            }
        }
        ComponentKindV2::Select => {
            let label = prop_str(props, "label");
            let selected = state
                .choice_values
                .entry(node.id.clone())
                .or_insert_with(|| prop_str(props, "value").to_string());
            egui::ComboBox::from_label(label)
                .selected_text(selected.as_str())
                .show_ui(ui, |ui| {
                    if let Some(opts) =
                        props.and_then(|p| p.get("options")).and_then(Value::as_array)
                    {
                        for opt in opts {
                            let v = opt.get("value").and_then(Value::as_str).unwrap_or("");
                            let l = opt.get("label").and_then(Value::as_str).unwrap_or(v);
                            ui.selectable_value(selected, v.to_string(), l);
                        }
                    }
                });
        }
        ComponentKindV2::TextInput => {
            let label = prop_str(props, "label");
            let buf = state
                .text_values
                .entry(node.id.clone())
                .or_insert_with(|| resolve_text_prop(props, "value", data_model, budget));
            ui.horizontal(|ui| {
                ui.label(label);
                ui.text_edit_singleline(buf);
            });
        }
        ComponentKindV2::Form => {
            render_children_v2(ui, node, node_map, data_model, theme, state, budget, depth, out);
            let submit = prop_str(props, "submitLabel");
            let submit_text = if submit.is_empty() { "Submit" } else { submit };
            if ui.button(submit_text).clicked() {
                let action = prop_str(props, "actionId");
                if !action.is_empty() {
                    out.triggered_actions.push(action.to_string());
                }
            }
        }
        ComponentKindV2::Tabs => {
            let active_idx = state.active_tabs.entry(node.id.clone()).or_insert(0);
            ui.horizontal(|ui| {
                if let Some(tabs) = props.and_then(|p| p.get("tabs")).and_then(Value::as_array) {
                    for (i, t) in tabs.iter().enumerate() {
                        let lbl = t.get("label").and_then(Value::as_str).unwrap_or("Tab");
                        if ui.selectable_label(*active_idx == i, lbl).clicked() {
                            *active_idx = i;
                        }
                    }
                }
            });
            let idx = *active_idx;
            if let Some(children) = &node.children
                && let Some(cid) = children.get(idx)
                && let Some(child) = node_map.get(cid.as_str())
            {
                render_node_v2(
                    ui,
                    child,
                    node_map,
                    data_model,
                    theme,
                    state,
                    budget,
                    depth + 1,
                    out,
                );
            }
        }
        ComponentKindV2::Error => {
            let msg = prop_str(props, "message");
            ui.label(RichText::new(msg).strong().color(hex_to_color32(&theme.tokens.danger)));
        }
        // ---------- 10 new v2 components ----------
        ComponentKindV2::Metric => {
            let label = prop_str(props, "label");
            let val = resolve_text_prop(props, "value", data_model, budget);
            let unit = prop_str(props, "unit");
            let delta = prop_str(props, "delta");
            Frame::new()
                .fill(elev)
                .stroke(Stroke::new(1.0, border))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(8, 6))
                .show(ui, |ui| {
                    ui.label(RichText::new(label).size(11.0).color(border));
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(format!("{val}{unit}")).strong().size(18.0).color(fg));
                        if !delta.is_empty() {
                            let c = tone_color(prop_str(props, "deltaTone"), theme);
                            ui.label(RichText::new(delta).size(12.0).color(c));
                        }
                    });
                });
        }
        ComponentKindV2::Callout => {
            let tone = tone_color(prop_str(props, "tone"), theme);
            let title = prop_str(props, "title");
            let msg = resolve_text_prop(props, "message", data_model, budget);
            Frame::new()
                .fill(elev)
                .stroke(Stroke::new(1.5, tone))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    if !title.is_empty() {
                        ui.label(RichText::new(title).strong().color(tone));
                    }
                    if !msg.is_empty() {
                        ui.label(RichText::new(msg).color(fg));
                    }
                    render_children_v2(
                        ui, node, node_map, data_model, theme, state, budget, depth, out,
                    );
                });
        }
        ComponentKindV2::KeyValue => {
            egui::Grid::new(format!("kv_{}", node.id)).num_columns(2).show(ui, |ui| {
                if let Some(items) = props.and_then(|p| p.get("items")).and_then(Value::as_array) {
                    for item in items {
                        let k = item.get("key").and_then(Value::as_str).unwrap_or("");
                        let v = item
                            .get("value")
                            .map(value_to_display_string)
                            .unwrap_or_default();
                        ui.label(RichText::new(k).strong().color(border));
                        ui.label(RichText::new(v).color(fg));
                        ui.end_row();
                    }
                }
            });
        }
        ComponentKindV2::Accordion => {
            if let Some(sections) = props.and_then(|p| p.get("sections")).and_then(Value::as_array)
            {
                for sec in sections {
                    let title = sec.get("title").and_then(Value::as_str).unwrap_or("Section");
                    egui::CollapsingHeader::new(title).show(ui, |ui| {
                        render_children_v2(
                            ui, node, node_map, data_model, theme, state, budget, depth, out,
                        );
                    });
                }
            }
        }
        ComponentKindV2::List => {
            ui.vertical(|ui| {
                if let Some(items) = props.and_then(|p| p.get("items")).and_then(Value::as_array) {
                    for item in items {
                        ui.label(format!("• {}", value_to_display_string(item)));
                    }
                }
                render_children_v2(ui, node, node_map, data_model, theme, state, budget, depth, out);
            });
        }
        ComponentKindV2::Slider => {
            let label = prop_str(props, "label");
            let min = prop_f64(props, "min", 0.0);
            let max = prop_f64(props, "max", 100.0);
            let val = state
                .number_values
                .entry(node.id.clone())
                .or_insert_with(|| prop_f64(props, "value", min));
            ui.add(egui::Slider::new(val, min..=max).text(label));
        }
        ComponentKindV2::NumberInput => {
            let label = prop_str(props, "label");
            let val = state
                .number_values
                .entry(node.id.clone())
                .or_insert_with(|| prop_f64(props, "value", 0.0));
            ui.horizontal(|ui| {
                ui.label(label);
                ui.add(egui::DragValue::new(val));
            });
        }
        ComponentKindV2::DateTimeInput => {
            let label = prop_str(props, "label");
            let buf = state
                .text_values
                .entry(node.id.clone())
                .or_insert_with(|| prop_str(props, "value").to_string());
            ui.horizontal(|ui| {
                ui.label(label);
                ui.text_edit_singleline(buf);
            });
        }
        ComponentKindV2::ChoiceGroup => {
            let label = prop_str(props, "label");
            let selected = state
                .choice_values
                .entry(node.id.clone())
                .or_insert_with(|| prop_str(props, "value").to_string());
            ui.label(RichText::new(label).strong().color(fg));
            ui.horizontal_wrapped(|ui| {
                if let Some(opts) = props.and_then(|p| p.get("options")).and_then(Value::as_array) {
                    for opt in opts {
                        let v = opt.get("value").and_then(Value::as_str).unwrap_or("");
                        let l = opt.get("label").and_then(Value::as_str).unwrap_or(v);
                        ui.radio_value(selected, v.to_string(), l);
                    }
                }
            });
        }
        ComponentKindV2::CodeBlock => {
            let code = resolve_text_prop(props, "code", data_model, budget);
            let title = prop_str(props, "title");
            Frame::new()
                .fill(elev)
                .stroke(Stroke::new(1.0, border))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    if !title.is_empty() {
                        ui.label(RichText::new(title).size(11.0).color(border));
                    }
                    ui.label(RichText::new(code).monospace().color(fg));
                });
        }
    }
}

pub struct SlotStripItem<'a> {
    pub extension_id: &'a str,
    pub display_name: &'a str,
    pub surface: &'a SurfaceV2,
}

#[derive(Debug, Clone, Default)]
pub struct SlotStripRenderOutput {
    pub rendered_extensions: usize,
    pub total_rendered_nodes: usize,
    pub provenance_chrome_rendered: bool,
    pub triggered_actions: Vec<(String, String)>,
}

/// Renders an Extension Host slot strip / panel / home layout in `egui`.
pub fn render_extension_slot_strip(
    ui: &mut egui::Ui,
    slot: SlotId,
    items: &[SlotStripItem<'_>],
    theme: &ResolvedThemeV2,
    state: &mut SurfaceV2RenderState,
) -> SlotStripRenderOutput {
    let mut out = SlotStripRenderOutput::default();
    if items.is_empty() {
        return out;
    }

    let is_horizontal = matches!(
        slot,
        SlotId::ChatHeaderWidgets
            | SlotId::ChatHeaderActions
            | SlotId::ComposerActions
            | SlotId::ComposerShortcuts
    );

    let mut render_one = |ui: &mut egui::Ui, item: &SlotStripItem<'_>| {
        if slot == SlotId::NotificationsItems {
            out.provenance_chrome_rendered = true;
            ui.label(
                RichText::new(format!("[Extension: {}]", item.display_name))
                    .size(11.0)
                    .strong()
                    .color(hex_to_color32(&theme.protected_shell.permission_badge_fg)),
            );
        }
        let res = render_surface_v2(ui, item.surface, theme, state);
        out.rendered_extensions += 1;
        out.total_rendered_nodes += res.rendered_nodes;
        for act in res.triggered_actions {
            out.triggered_actions
                .push((item.extension_id.to_string(), act));
        }
    };

    if is_horizontal {
        ui.horizontal_wrapped(|ui| {
            for item in items {
                render_one(ui, item);
            }
        });
    } else {
        ui.vertical(|ui| {
            for item in items {
                render_one(ui, item);
            }
        });
    }

    out
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ProtectedShellV2Events {
    pub emergency_stop_clicked: bool,
    pub exit_safe_mode_clicked: bool,
    pub run_bisect_clicked: bool,
    pub rollback_lkg_clicked: bool,
}

/// Renders immutable Protected Shell v2 chrome using ONLY `ProtectedShellTokens`
/// (completely immune to active Theme v2 or Extension overrides).
pub fn render_protected_shell_v2_chrome(
    ui: &mut egui::Ui,
    protected: &ProtectedShellTokens,
    safe_mode: bool,
    safe_mode_reason: Option<&str>,
) -> ProtectedShellV2Events {
    let mut events = ProtectedShellV2Events::default();
    let bg = hex_to_color32(&protected.background);
    let border = hex_to_color32(&protected.border);
    let stop_bg = hex_to_color32(&protected.emergency_stop_bg);
    let stop_fg = hex_to_color32(&protected.emergency_stop_fg);
    let rec_bg = hex_to_color32(&protected.recovery_banner_bg);
    let rec_fg = hex_to_color32(&protected.recovery_banner_fg);

    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(protected.min_focus_outline_px.max(2.0), border))
        .corner_radius(CornerRadius::same(6))
        .inner_margin(Margin::symmetric(10, 6))
        .show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                let stop_btn = egui::Button::new(
                    RichText::new("EMERGENCY STOP")
                        .strong()
                        .size(protected.min_button_font_size_px.max(14.0))
                        .color(stop_fg),
                )
                .fill(stop_bg);
                if ui.add(stop_btn).clicked() {
                    events.emergency_stop_clicked = true;
                }

                if safe_mode {
                    Frame::new()
                        .fill(rec_bg)
                        .corner_radius(CornerRadius::same(4))
                        .inner_margin(Margin::symmetric(8, 3))
                        .show(ui, |ui| {
                            let label = match safe_mode_reason {
                                Some(r) => format!("SAFE MODE: {r}"),
                                None => "SAFE MODE ACTIVE".to_string(),
                            };
                            ui.label(RichText::new(label).strong().color(rec_fg));
                        });
                    if ui.button("Exit Safe Mode").clicked() {
                        events.exit_safe_mode_clicked = true;
                    }
                    if ui.button("Run Bisect").clicked() {
                        events.run_bisect_clicked = true;
                    }
                    if ui.button("Rollback LKG").clicked() {
                        events.rollback_lkg_clicked = true;
                    }
                }
            });
        });

    events
}
