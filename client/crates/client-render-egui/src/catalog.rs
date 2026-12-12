use crate::binding::{resolve_binding, value_to_display_string};
use crate::theme_bridge::to_color32;
use client_theme::ThemeSnapshot;
use client_ui_model::{
    ActionIntentV1, ActionKind, CanonicalUiSurfaceV1, ComponentKind, RejectCode, UiActionV1,
    UiNodeV1, ValidationResult,
};
use egui::{
    Align, Color32, CornerRadius, Frame, Layout, Margin, Pos2, Rect, RichText, Sense, Stroke,
    StrokeKind, TextEdit, Vec2,
};
use serde_json::{Map, Value};
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};

#[derive(Debug, Default, Clone)]
pub struct SurfaceRenderState {
    pub toggles: HashMap<String, bool>,
    pub selects: HashMap<String, String>,
    pub text_inputs: HashMap<String, String>,
    pub active_tabs: HashMap<String, String>,
    pub table_pages: HashMap<String, usize>,
    pub action_counter: u64,
}

impl SurfaceRenderState {
    pub fn next_idempotency_key(&mut self, surface_id: &str, action_id: &str) -> String {
        self.action_counter += 1;
        format!("idem:{}:{}:{}", surface_id, action_id, self.action_counter)
    }
}

#[derive(Debug, Default, Clone)]
pub struct RenderOutput {
    pub emitted_intents: Vec<ActionIntentV1>,
    pub rendered_kinds: Vec<ComponentKind>,
    pub rendered_fallback: bool,
}

pub struct SurfaceRenderer;

impl SurfaceRenderer {
    pub fn render_or_fallback(
        ui: &mut egui::Ui,
        validation: &ValidationResult<CanonicalUiSurfaceV1>,
        fallback_text_hint: Option<&str>,
        theme: &ThemeSnapshot,
        state: &mut SurfaceRenderState,
    ) -> RenderOutput {
        if validation.valid
            && let Some(surface) = &validation.value
        {
            return Self::render_surface(ui, surface, theme, state);
        }
        Self::render_fallback(
            ui,
            fallback_text_hint,
            validation.reject_code,
            validation.message.as_deref(),
            theme,
        )
    }

    pub fn render_fallback(
        ui: &mut egui::Ui,
        fallback_text: Option<&str>,
        reject_code: Option<RejectCode>,
        reason: Option<&str>,
        theme: &ThemeSnapshot,
    ) -> RenderOutput {
        let p = &theme.palette;
        let text = fallback_text
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("Surface validation failed; displaying safe fallback text.");

        let frame = Frame::new()
            .fill(to_color32(p.surface))
            .stroke(Stroke::new(1.5, to_color32(p.warning)))
            .corner_radius(CornerRadius::same(theme.radii.card as u8))
            .inner_margin(Margin::same(theme.spacing.md as i8));

        frame.show(ui, |ui| {
            ui.horizontal(|ui| {
                let badge_txt = reject_code
                    .map(|c| format!("SAFE FALLBACK ({})", c.as_str()))
                    .unwrap_or_else(|| "SAFE FALLBACK".to_string());
                ui.label(
                    RichText::new(badge_txt)
                        .strong()
                        .size(12.0)
                        .color(to_color32(p.warning)),
                );
                if let Some(msg) = reason {
                    ui.label(RichText::new(msg).size(11.0).color(to_color32(p.muted)));
                }
            });
            ui.add_space(theme.spacing.xs);
            ui.label(
                RichText::new(text)
                    .size(theme.typography.base_font_size_px as f32)
                    .color(to_color32(p.text)),
            );
        });

        RenderOutput {
            emitted_intents: Vec::new(),
            rendered_kinds: Vec::new(),
            rendered_fallback: true,
        }
    }

    pub fn render_surface(
        ui: &mut egui::Ui,
        surface: &CanonicalUiSurfaceV1,
        theme: &ThemeSnapshot,
        state: &mut SurfaceRenderState,
    ) -> RenderOutput {
        let node_map: HashMap<&str, &UiNodeV1> =
            surface.nodes.iter().map(|n| (n.id.as_str(), n)).collect();
        let action_map: HashMap<&str, &UiActionV1> =
            surface.actions.iter().map(|a| (a.id.as_str(), a)).collect();

        let mut output = RenderOutput {
            emitted_intents: Vec::new(),
            rendered_kinds: Vec::with_capacity(surface.nodes.len()),
            rendered_fallback: false,
        };
        let mut ctx = RenderCtx {
            surface,
            node_map: &node_map,
            action_map: &action_map,
            theme,
            state,
            output: &mut output,
            visited: HashSet::with_capacity(surface.nodes.len()),
        };

        if let Some(title) = &surface.title {
            ui.label(
                RichText::new(title)
                    .size((theme.typography.base_font_size_px as f32) + 2.0)
                    .strong()
                    .color(to_color32(theme.palette.text)),
            );
            ui.add_space(theme.spacing.xs);
        }

        ctx.render_node(&surface.root, ui, 0);
        output
    }
}

struct RenderCtx<'a> {
    surface: &'a CanonicalUiSurfaceV1,
    node_map: &'a HashMap<&'a str, &'a UiNodeV1>,
    action_map: &'a HashMap<&'a str, &'a UiActionV1>,
    theme: &'a ThemeSnapshot,
    state: &'a mut SurfaceRenderState,
    output: &'a mut RenderOutput,
    visited: HashSet<&'a str>,
}

impl<'a> RenderCtx<'a> {
    fn spacing_px(&self, token: Option<&str>) -> f32 {
        match token {
            Some("none") => 0.0,
            Some("xs") => self.theme.spacing.xs,
            Some("sm") => self.theme.spacing.sm,
            Some("lg") => self.theme.spacing.lg,
            _ => self.theme.spacing.md,
        }
    }

    fn prop_str<'p>(&self, props: Option<&'p Map<String, Value>>, key: &str) -> Option<&'p str> {
        props.and_then(|m| m.get(key)).and_then(Value::as_str)
    }

    fn prop_bool(&self, props: Option<&Map<String, Value>>, key: &str) -> Option<bool> {
        props.and_then(|m| m.get(key)).and_then(Value::as_bool)
    }

    fn resolve_text_or_binding(
        &self,
        props: Option<&'a Map<String, Value>>,
        literal_key: &str,
    ) -> Cow<'a, str> {
        if let Some(binding_path) = self.prop_str(props, "binding")
            && let Some(bound_val) = resolve_binding(self.surface.data_model.as_ref(), binding_path)
        {
            return match bound_val {
                Value::String(s) => Cow::Borrowed(s.as_str()),
                Value::Null => Cow::Borrowed(""),
                Value::Bool(true) => Cow::Borrowed("true"),
                Value::Bool(false) => Cow::Borrowed("false"),
                other => Cow::Owned(value_to_display_string(other)),
            };
        }
        Cow::Borrowed(self.prop_str(props, literal_key).unwrap_or_default())
    }

    fn emit_action(&mut self, action_id: &str, payload: Map<String, Value>) {
        let kind = self
            .action_map
            .get(action_id)
            .map(|a| a.kind)
            .unwrap_or(ActionKind::ReadProjection);
        let idempotency_key = self
            .state
            .next_idempotency_key(&self.surface.surface_id, action_id);
        self.output.emitted_intents.push(ActionIntentV1 {
            surface_id: self.surface.surface_id.clone(),
            revision: self.surface.revision,
            action_id: action_id.to_string(),
            kind,
            idempotency_key,
            payload,
        });
    }

    fn render_node(&mut self, node_id: &'a str, ui: &mut egui::Ui, depth: usize) {
        if depth >= 16 || !self.visited.insert(node_id) {
            return;
        }
        let Some(&node) = self.node_map.get(node_id) else {
            return;
        };
        self.output.rendered_kinds.push(node.kind);

        let props = node.props.as_ref();
        let children = node.children.as_deref().unwrap_or(&[]);

        match node.kind {
            ComponentKind::Text => self.render_text(ui, props),
            ComponentKind::RichText => self.render_rich_text(ui, props),
            ComponentKind::Column => self.render_column(ui, props, children, depth),
            ComponentKind::Row => self.render_row(ui, props, children, depth),
            ComponentKind::Grid => self.render_grid(ui, props, children, depth),
            ComponentKind::Divider => self.render_divider(ui, props),
            ComponentKind::Card => self.render_card(ui, props, children, depth),
            ComponentKind::Image => self.render_image(ui, props),
            ComponentKind::Badge => self.render_badge(ui, props),
            ComponentKind::Progress => self.render_progress(ui, props),
            ComponentKind::Table => self.render_table(ui, node_id, props),
            ComponentKind::Chart => self.render_chart(ui, props),
            ComponentKind::Button => self.render_button(ui, props),
            ComponentKind::Toggle => self.render_toggle(ui, node_id, props),
            ComponentKind::Select => self.render_select(ui, node_id, props),
            ComponentKind::TextInput => self.render_text_input(ui, node_id, props),
            ComponentKind::Form => self.render_form(ui, node_id, props, children, depth),
            ComponentKind::Tabs => self.render_tabs(ui, node_id, props, children, depth),
            ComponentKind::Error => self.render_error(ui, props),
        }
    }

    fn render_text(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let base_sz = self.theme.typography.base_font_size_px as f32;
        let raw_text = self.resolve_text_or_binding(props, "text");
        let variant = self.prop_str(props, "variant").unwrap_or("body");
        let align = self.prop_str(props, "align").unwrap_or("start");
        let truncate = self.prop_bool(props, "truncate").unwrap_or(false);

        let display_text = if truncate && raw_text.chars().count() > 120 {
            let mut s: String = raw_text.chars().take(117).collect();
            s.push_str("...");
            Cow::Owned(s)
        } else {
            raw_text
        };

        let (sz, color, strong, mono) = match variant {
            "heading" => (base_sz + 5.0, to_color32(p.text), true, false),
            "subheading" => (base_sz + 2.0, to_color32(p.text), true, false),
            "caption" => ((base_sz - 2.0).max(11.0), to_color32(p.muted), false, false),
            "code" => (base_sz, to_color32(p.accent), false, true),
            "muted" => (base_sz, to_color32(p.muted), false, false),
            _ => (base_sz, to_color32(p.text), false, false),
        };

        let mut rt = RichText::new(display_text).size(sz).color(color);
        if strong {
            rt = rt.strong();
        }
        if mono {
            rt = rt.monospace();
        }

        let egui_align = match align {
            "center" => Align::Center,
            "end" => Align::Max,
            _ => Align::Min,
        };
        ui.with_layout(Layout::top_down(egui_align), |ui| {
            ui.label(rt);
        });
    }

    fn render_rich_text(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let base_sz = self.theme.typography.base_font_size_px as f32;
        let mut md = self.resolve_text_or_binding(props, "markdown");
        let max_chars = props
            .and_then(|m| m.get("maxPreviewChars"))
            .and_then(Value::as_u64)
            .unwrap_or(50_000) as usize;
        if md.chars().count() > max_chars {
            md = md.chars().take(max_chars).collect();
        }

        let mut in_code = false;
        for line in md.lines() {
            let trimmed = line.trim_start();
            if trimmed.starts_with("```") {
                in_code = !in_code;
                continue;
            }
            if in_code {
                ui.label(
                    RichText::new(line)
                        .monospace()
                        .size(base_sz - 1.0)
                        .color(to_color32(p.accent)),
                );
                continue;
            }
            if let Some(h) = trimmed.strip_prefix("### ") {
                ui.label(
                    RichText::new(h)
                        .size(base_sz + 1.0)
                        .strong()
                        .color(to_color32(p.text)),
                );
            } else if let Some(h) = trimmed.strip_prefix("## ") {
                ui.label(
                    RichText::new(h)
                        .size(base_sz + 3.0)
                        .strong()
                        .color(to_color32(p.text)),
                );
            } else if let Some(h) = trimmed.strip_prefix("# ") {
                ui.label(
                    RichText::new(h)
                        .size(base_sz + 5.0)
                        .strong()
                        .color(to_color32(p.text)),
                );
            } else if let Some(item) = trimmed.strip_prefix("- ") {
                ui.label(
                    RichText::new(format!("• {item}"))
                        .size(base_sz)
                        .color(to_color32(p.text)),
                );
            } else {
                ui.label(RichText::new(line).size(base_sz).color(to_color32(p.text)));
            }
        }
    }

    fn render_column(
        &mut self,
        ui: &mut egui::Ui,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let gap = self.spacing_px(self.prop_str(props, "gap"));
        let pad = self.spacing_px(
            props
                .and_then(|m| m.get("padding"))
                .and_then(Value::as_str)
                .or(Some("none")),
        );
        let align = match self.prop_str(props, "align") {
            Some("center") => Align::Center,
            Some("end") => Align::Max,
            _ => Align::Min,
        };

        Frame::new()
            .inner_margin(Margin::same(pad as i8))
            .show(ui, |ui| {
                ui.with_layout(Layout::top_down(align), |ui| {
                    ui.spacing_mut().item_spacing.y = gap;
                    for cid in children {
                        self.render_node(cid, ui, depth + 1);
                    }
                });
            });
    }

    fn render_row(
        &mut self,
        ui: &mut egui::Ui,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let gap = self.spacing_px(self.prop_str(props, "gap"));
        let pad = self.spacing_px(
            props
                .and_then(|m| m.get("padding"))
                .and_then(Value::as_str)
                .or(Some("none")),
        );
        let wrap = self.prop_bool(props, "wrap").unwrap_or(false);

        Frame::new()
            .inner_margin(Margin::same(pad as i8))
            .show(ui, |ui| {
                ui.spacing_mut().item_spacing.x = gap;
                if wrap {
                    ui.horizontal_wrapped(|ui| {
                        for cid in children {
                            self.render_node(cid, ui, depth + 1);
                        }
                    });
                } else {
                    ui.horizontal(|ui| {
                        for cid in children {
                            self.render_node(cid, ui, depth + 1);
                        }
                    });
                }
            });
    }

    fn render_grid(
        &mut self,
        ui: &mut egui::Ui,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let cols = props
            .and_then(|m| m.get("columns"))
            .and_then(Value::as_u64)
            .unwrap_or(1)
            .clamp(1, 12) as usize;
        let gap = self.spacing_px(self.prop_str(props, "gap"));
        let pad = self.spacing_px(
            props
                .and_then(|m| m.get("padding"))
                .and_then(Value::as_str)
                .or(Some("none")),
        );

        Frame::new()
            .inner_margin(Margin::same(pad as i8))
            .show(ui, |ui| {
                ui.spacing_mut().item_spacing = Vec2::splat(gap);
                for row_chunk in children.chunks(cols) {
                    ui.columns(cols, |cols_ui| {
                        for (idx, cid) in row_chunk.iter().enumerate() {
                            self.render_node(cid, &mut cols_ui[idx], depth + 1);
                        }
                    });
                }
            });
    }

    fn render_divider(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let orient = self.prop_str(props, "orientation").unwrap_or("horizontal");
        let label = self.prop_str(props, "label");

        if orient == "vertical" {
            let (rect, _) = ui.allocate_exact_size(Vec2::new(2.0, 20.0), Sense::hover());
            ui.painter().vline(
                rect.center().x,
                rect.y_range(),
                Stroke::new(1.0, to_color32(p.border)),
            );
            return;
        }

        if let Some(lbl) = label {
            ui.horizontal(|ui| {
                ui.label(RichText::new(lbl).size(12.0).color(to_color32(p.muted)));
                let avail = ui.available_width().max(24.0);
                let (rect, _) = ui.allocate_exact_size(Vec2::new(avail, 8.0), Sense::hover());
                ui.painter().hline(
                    rect.x_range(),
                    rect.center().y,
                    Stroke::new(1.0, to_color32(p.border)),
                );
            });
        } else {
            ui.separator();
        }
    }

    fn render_card(
        &mut self,
        ui: &mut egui::Ui,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let p = &self.theme.palette;
        let variant = self.prop_str(props, "variant").unwrap_or("default");
        let pad = self.spacing_px(
            props
                .and_then(|m| m.get("padding"))
                .and_then(Value::as_str)
                .or(Some("md")),
        );
        let fill = match variant {
            "elevated" => to_color32(p.elevated),
            _ => to_color32(p.surface),
        };
        let stroke = match variant {
            "outlined" => Stroke::new(1.5, to_color32(p.accent)),
            _ => Stroke::new(1.0, to_color32(p.border)),
        };

        let frame = Frame::new()
            .fill(fill)
            .stroke(stroke)
            .corner_radius(CornerRadius::same(self.theme.radii.card as u8))
            .inner_margin(Margin::same(pad as i8));

        frame.show(ui, |ui| {
            if let Some(title) = self.prop_str(props, "title") {
                ui.label(
                    RichText::new(title)
                        .size((self.theme.typography.base_font_size_px as f32) + 1.0)
                        .strong()
                        .color(to_color32(p.text)),
                );
            }
            if let Some(sub) = self.prop_str(props, "subtitle") {
                ui.label(RichText::new(sub).size(12.0).color(to_color32(p.muted)));
            }
            if self.prop_str(props, "title").is_some() || self.prop_str(props, "subtitle").is_some()
            {
                ui.add_space(self.theme.spacing.xs);
            }
            for cid in children {
                self.render_node(cid, ui, depth + 1);
            }
        });
    }

    /// Renders an opaque `artifact:` placeholder box — never fetches external URLs.
    fn render_image(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let artifact_ref = self
            .prop_str(props, "artifactRef")
            .unwrap_or("artifact:unknown");
        let alt = self.prop_str(props, "alt").unwrap_or("artifact image");
        let w = props
            .and_then(|m| m.get("widthPx"))
            .and_then(Value::as_f64)
            .unwrap_or(240.0)
            .min(ui.available_width().max(120.0) as f64) as f32;
        let h = props
            .and_then(|m| m.get("heightPx"))
            .and_then(Value::as_f64)
            .unwrap_or(120.0)
            .min(320.0) as f32;

        let (rect, _) = ui.allocate_exact_size(Vec2::new(w, h), Sense::hover());
        let painter = ui.painter();
        let bg = to_color32(p.elevated);
        let border = to_color32(p.border);
        let muted = to_color32(p.muted);

        painter.rect_filled(rect, CornerRadius::same(self.theme.radii.card as u8), bg);
        painter.rect_stroke(
            rect,
            CornerRadius::same(self.theme.radii.card as u8),
            Stroke::new(1.0, border),
            StrokeKind::Inside,
        );
        // Subtle crossed diagonal lines indicating opaque local artifact placeholder
        painter.line_segment(
            [rect.left_top(), rect.right_bottom()],
            Stroke::new(1.0, border),
        );
        painter.line_segment(
            [rect.right_top(), rect.left_bottom()],
            Stroke::new(1.0, border),
        );

        let label_pos = Pos2::new(rect.left() + 8.0, rect.center().y - 12.0);
        painter.text(
            label_pos,
            egui::Align2::LEFT_TOP,
            format!("[Artifact Placeholder] {alt}\n({artifact_ref})"),
            egui::FontId::proportional(12.0),
            muted,
        );
    }

    fn render_badge(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let label = self.resolve_text_or_binding(props, "label");
        let tone = self.prop_str(props, "tone").unwrap_or("neutral");
        let tone_color = match tone {
            "info" => to_color32(p.info),
            "success" => to_color32(p.success),
            "warning" => to_color32(p.warning),
            "danger" => to_color32(p.danger),
            _ => to_color32(p.muted),
        };

        Frame::new()
            .fill(to_color32(p.elevated))
            .stroke(Stroke::new(1.0, tone_color))
            .corner_radius(CornerRadius::same(self.theme.radii.badge as u8))
            .inner_margin(Margin::symmetric(8, 3))
            .show(ui, |ui| {
                ui.label(RichText::new(label).size(12.0).strong().color(tone_color));
            });
    }

    fn render_progress(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let indeterminate = self.prop_bool(props, "indeterminate").unwrap_or(false);
        let max = props
            .and_then(|m| m.get("max"))
            .and_then(Value::as_f64)
            .filter(|&v| v > 0.0)
            .unwrap_or(100.0);

        let val = if let Some(b) = self.prop_str(props, "binding") {
            resolve_binding(self.surface.data_model.as_ref(), b)
                .and_then(Value::as_f64)
                .unwrap_or(0.0)
        } else {
            props
                .and_then(|m| m.get("value"))
                .and_then(Value::as_f64)
                .unwrap_or(0.0)
        };

        if let Some(lbl) = self.prop_str(props, "label") {
            ui.label(RichText::new(lbl).size(12.0).color(to_color32(p.muted)));
        }
        let frac = if indeterminate {
            0.35
        } else {
            (val / max).clamp(0.0, 1.0) as f32
        };
        let bar = egui::ProgressBar::new(frac)
            .show_percentage()
            .fill(to_color32(p.accent_solid));
        ui.add(bar);
    }

    fn render_table(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
    ) {
        let p = &self.theme.palette;
        if let Some(cap) = self.prop_str(props, "caption") {
            ui.label(
                RichText::new(cap)
                    .size(12.0)
                    .strong()
                    .color(to_color32(p.muted)),
            );
        }

        let cols = props
            .and_then(|m| m.get("columns"))
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or(&[]);

        let bound_rows: Option<&Vec<Value>> = self
            .prop_str(props, "binding")
            .and_then(|b| resolve_binding(self.surface.data_model.as_ref(), b))
            .and_then(Value::as_array);
        let rows: &[Value] = bound_rows
            .map(Vec::as_slice)
            .or_else(|| {
                props
                    .and_then(|m| m.get("rows"))
                    .and_then(Value::as_array)
                    .map(Vec::as_slice)
            })
            .unwrap_or(&[]);

        let page_size = props
            .and_then(|m| m.get("pageSize"))
            .and_then(Value::as_u64)
            .unwrap_or(10)
            .max(1) as usize;

        let total_pages = rows.len().div_ceil(page_size).max(1);
        let page = self
            .state
            .table_pages
            .entry(node_id.to_string())
            .or_insert(0);
        if *page >= total_pages {
            *page = total_pages - 1;
        }
        let cur_page = *page;
        let start = cur_page * page_size;
        let end = (start + page_size).min(rows.len());

        egui::Grid::new(("ir_table", &self.surface.surface_id, node_id))
            .striped(true)
            .show(ui, |ui| {
                for col in cols {
                    let lbl = col.get("label").and_then(Value::as_str).unwrap_or("");
                    ui.label(RichText::new(lbl).strong().color(to_color32(p.text)));
                }
                ui.end_row();

                for row in &rows[start..end] {
                    for col in cols {
                        let key = col.get("key").and_then(Value::as_str).unwrap_or("");
                        let cell_txt = row
                            .get(key)
                            .map(value_to_display_string)
                            .unwrap_or_default();
                        ui.label(RichText::new(cell_txt).color(to_color32(p.text)));
                    }
                    ui.end_row();
                }
            });

        if total_pages > 1 {
            ui.horizontal(|ui| {
                if ui.button("Prev").clicked() && cur_page > 0 {
                    self.state
                        .table_pages
                        .insert(node_id.to_string(), cur_page - 1);
                }
                ui.label(
                    RichText::new(format!("Page {} / {}", cur_page + 1, total_pages))
                        .size(12.0)
                        .color(to_color32(p.muted)),
                );
                if ui.button("Next").clicked() && cur_page + 1 < total_pages {
                    self.state
                        .table_pages
                        .insert(node_id.to_string(), cur_page + 1);
                }
            });
        }
    }

    fn render_chart(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        if let Some(title) = self.prop_str(props, "title") {
            ui.label(RichText::new(title).strong().color(to_color32(p.text)));
        }

        let chart_type = self.prop_str(props, "chartType").unwrap_or("bar");
        let bound_series = self
            .prop_str(props, "binding")
            .and_then(|b| resolve_binding(self.surface.data_model.as_ref(), b))
            .and_then(Value::as_array);
        let series = bound_series
            .map(Vec::as_slice)
            .or_else(|| {
                props
                    .and_then(|m| m.get("series"))
                    .and_then(Value::as_array)
                    .map(Vec::as_slice)
            })
            .unwrap_or(&[]);

        let chart_w = ui.available_width().clamp(180.0, 520.0);
        let chart_h = 140.0;
        let (rect, _) = ui.allocate_exact_size(Vec2::new(chart_w, chart_h), Sense::hover());
        let painter = ui.painter();

        painter.rect_filled(
            rect,
            CornerRadius::same(self.theme.radii.card as u8),
            to_color32(p.elevated),
        );
        painter.rect_stroke(
            rect,
            CornerRadius::same(self.theme.radii.card as u8),
            Stroke::new(1.0, to_color32(p.border)),
            StrokeKind::Inside,
        );

        let plot = rect.shrink2(Vec2::new(18.0, 16.0));
        // Axes
        painter.line_segment(
            [plot.left_top(), plot.left_bottom()],
            Stroke::new(1.0, to_color32(p.muted)),
        );
        painter.line_segment(
            [plot.left_bottom(), plot.right_bottom()],
            Stroke::new(1.0, to_color32(p.muted)),
        );

        let mut max_y = 1.0_f64;
        for s in series {
            if let Some(pts) = s.get("points").and_then(Value::as_array) {
                for pt in pts {
                    if let Some(y) = pt.get("y").and_then(Value::as_f64) {
                        max_y = max_y.max(y);
                    }
                }
            }
        }

        let palette_colors = [
            to_color32(p.accent),
            to_color32(p.success),
            to_color32(p.info),
            to_color32(p.warning),
        ];

        for (s_idx, s) in series.iter().enumerate() {
            let color = palette_colors[s_idx % palette_colors.len()];
            let Some(pts) = s.get("points").and_then(Value::as_array) else {
                continue;
            };
            if pts.is_empty() {
                continue;
            }
            let n = pts.len();
            if chart_type == "bar" {
                let slot_w = plot.width() / (n as f32).max(1.0);
                let bar_w = (slot_w * 0.6).max(3.0);
                for (i, pt) in pts.iter().enumerate() {
                    let y_val = pt.get("y").and_then(Value::as_f64).unwrap_or(0.0);
                    let norm = (y_val / max_y).clamp(0.0, 1.0) as f32;
                    let x_left = plot.left() + i as f32 * slot_w + (slot_w - bar_w) * 0.5;
                    let bar_h = plot.height() * norm;
                    let bar_rect = Rect::from_min_max(
                        Pos2::new(x_left, plot.bottom() - bar_h),
                        Pos2::new(x_left + bar_w, plot.bottom()),
                    );
                    painter.rect_filled(bar_rect, CornerRadius::same(2), color);
                }
            } else {
                let mut prev: Option<Pos2> = None;
                for (i, pt) in pts.iter().enumerate() {
                    let y_val = pt.get("y").and_then(Value::as_f64).unwrap_or(0.0);
                    let norm_x = if n <= 1 {
                        0.5
                    } else {
                        i as f32 / (n - 1) as f32
                    };
                    let norm_y = (y_val / max_y).clamp(0.0, 1.0) as f32;
                    let pos = Pos2::new(
                        plot.left() + plot.width() * norm_x,
                        plot.bottom() - plot.height() * norm_y,
                    );
                    if let Some(p_prev) = prev {
                        painter.line_segment([p_prev, pos], Stroke::new(2.0, color));
                    }
                    painter.circle_filled(pos, 3.0, color);
                    prev = Some(pos);
                }
            }
        }

        if let Some(xl) = self.prop_str(props, "xLabel") {
            ui.label(
                RichText::new(format!("X: {xl}"))
                    .size(11.0)
                    .color(to_color32(p.muted)),
            );
        }
    }

    fn render_button(&mut self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let label = self.prop_str(props, "label").unwrap_or("Action");
        let action_id = self.prop_str(props, "actionId").unwrap_or("");
        let variant = self.prop_str(props, "variant").unwrap_or("secondary");
        let disabled = self.prop_bool(props, "disabled").unwrap_or(false);

        let (fill, fg) = match variant {
            "primary" => (to_color32(p.accent_solid), to_color32(p.on_accent)),
            "ghost" => (Color32::TRANSPARENT, to_color32(p.text)),
            _ => (to_color32(p.elevated), to_color32(p.text)),
        };

        let btn = egui::Button::new(RichText::new(label).color(fg)).fill(fill);
        if ui.add_enabled(!disabled, btn).clicked() && !action_id.is_empty() {
            self.emit_action(action_id, Map::new());
        }
    }

    fn render_toggle(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
    ) {
        let label = self.prop_str(props, "label").unwrap_or("");
        let disabled = self.prop_bool(props, "disabled").unwrap_or(false);
        let action_id = self.prop_str(props, "actionId").map(ToString::to_string);

        let initial = self
            .prop_str(props, "binding")
            .and_then(|b| resolve_binding(self.surface.data_model.as_ref(), b))
            .and_then(Value::as_bool)
            .or_else(|| self.prop_bool(props, "checked"))
            .unwrap_or(false);

        let checked = self
            .state
            .toggles
            .entry(node_id.to_string())
            .or_insert(initial);
        let mut cur = *checked;
        let resp = ui.add_enabled(!disabled, egui::Checkbox::new(&mut cur, label));
        if resp.changed() {
            *checked = cur;
            if let Some(aid) = action_id {
                let mut payload = Map::new();
                payload.insert("checked".to_string(), Value::Bool(cur));
                self.emit_action(&aid, payload);
            }
        }
    }

    fn render_select(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
    ) {
        let label = self.prop_str(props, "label").unwrap_or("");
        let disabled = self.prop_bool(props, "disabled").unwrap_or(false);
        let action_id = self.prop_str(props, "actionId").map(ToString::to_string);
        let opts = props
            .and_then(|m| m.get("options"))
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or(&[]);

        let initial = self
            .prop_str(props, "binding")
            .and_then(|b| resolve_binding(self.surface.data_model.as_ref(), b))
            .and_then(Value::as_str)
            .or_else(|| self.prop_str(props, "value"))
            .or_else(|| {
                opts.first()
                    .and_then(|o| o.get("value"))
                    .and_then(Value::as_str)
            })
            .unwrap_or("")
            .to_string();

        let selected = self
            .state
            .selects
            .entry(node_id.to_string())
            .or_insert(initial)
            .clone();

        let selected_label = opts
            .iter()
            .find(|o| o.get("value").and_then(Value::as_str) == Some(selected.as_str()))
            .and_then(|o| o.get("label").and_then(Value::as_str))
            .unwrap_or(selected.as_str())
            .to_string();

        let mut next_val: Option<String> = None;
        ui.add_enabled_ui(!disabled, |ui| {
            egui::ComboBox::from_id_salt(("ir_select", &self.surface.surface_id, node_id))
                .selected_text(format!("{label}: {selected_label}"))
                .show_ui(ui, |ui| {
                    for opt in opts {
                        let ov = opt.get("value").and_then(Value::as_str).unwrap_or("");
                        let ol = opt.get("label").and_then(Value::as_str).unwrap_or(ov);
                        if ui.selectable_label(selected == ov, ol).clicked() {
                            next_val = Some(ov.to_string());
                        }
                    }
                });
        });

        if let Some(nv) = next_val {
            self.state.selects.insert(node_id.to_string(), nv.clone());
            if let Some(aid) = action_id {
                let mut payload = Map::new();
                payload.insert("value".to_string(), Value::String(nv));
                self.emit_action(&aid, payload);
            }
        }
    }

    fn render_text_input(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
    ) {
        let label = self.prop_str(props, "label").unwrap_or("");
        let placeholder = self.prop_str(props, "placeholder").unwrap_or("");
        let multiline = self.prop_bool(props, "multiline").unwrap_or(false);
        let disabled = self.prop_bool(props, "disabled").unwrap_or(false);
        let max_len = props
            .and_then(|m| m.get("maxLength"))
            .and_then(Value::as_u64)
            .unwrap_or(4096) as usize;
        let action_id = self.prop_str(props, "actionId").map(ToString::to_string);

        let initial = self
            .prop_str(props, "binding")
            .and_then(|b| resolve_binding(self.surface.data_model.as_ref(), b))
            .and_then(Value::as_str)
            .or_else(|| self.prop_str(props, "value"))
            .unwrap_or("")
            .to_string();

        let buf = self
            .state
            .text_inputs
            .entry(node_id.to_string())
            .or_insert(initial);
        let mut edit_buf = buf.clone();

        ui.label(label);
        let resp = ui.add_enabled_ui(!disabled, |ui| {
            let te = if multiline {
                TextEdit::multiline(&mut edit_buf).hint_text(placeholder)
            } else {
                TextEdit::singleline(&mut edit_buf).hint_text(placeholder)
            };
            ui.add(te)
        });

        if resp.inner.changed() {
            if edit_buf.chars().count() > max_len {
                edit_buf = edit_buf.chars().take(max_len).collect();
            }
            self.state
                .text_inputs
                .insert(node_id.to_string(), edit_buf.clone());
            if let Some(aid) = action_id {
                let mut payload = Map::new();
                payload.insert("value".to_string(), Value::String(edit_buf));
                self.emit_action(&aid, payload);
            }
        }
    }

    fn render_form(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let p = &self.theme.palette;
        let gap = self.spacing_px(self.prop_str(props, "gap"));
        let submit_label = self
            .prop_str(props, "submitLabel")
            .unwrap_or("Submit")
            .to_string();
        let action_id = self.prop_str(props, "actionId").unwrap_or("").to_string();

        Frame::new()
            .fill(to_color32(p.surface))
            .stroke(Stroke::new(1.0, to_color32(p.border)))
            .corner_radius(CornerRadius::same(self.theme.radii.card as u8))
            .inner_margin(Margin::same(self.theme.spacing.md as i8))
            .show(ui, |ui| {
                ui.spacing_mut().item_spacing.y = gap;
                if let Some(title) = self.prop_str(props, "title") {
                    ui.label(RichText::new(title).strong().color(to_color32(p.text)));
                }
                for cid in children {
                    self.render_node(cid, ui, depth + 1);
                }
                if ui.button(&submit_label).clicked() && !action_id.is_empty() {
                    let mut payload = Map::new();
                    payload.insert("formId".to_string(), Value::String(node_id.to_string()));
                    self.emit_action(&action_id, payload);
                }
            });
    }

    fn render_tabs(
        &mut self,
        ui: &mut egui::Ui,
        node_id: &str,
        props: Option<&Map<String, Value>>,
        children: &'a [String],
        depth: usize,
    ) {
        let tabs = props
            .and_then(|m| m.get("tabs"))
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        let action_id = self.prop_str(props, "actionId").map(ToString::to_string);

        let default_tab = self
            .prop_str(props, "activeTabId")
            .or_else(|| {
                tabs.first()
                    .and_then(|t| t.get("id"))
                    .and_then(Value::as_str)
            })
            .unwrap_or("")
            .to_string();

        let active_id = self
            .state
            .active_tabs
            .entry(node_id.to_string())
            .or_insert(default_tab)
            .clone();

        let mut switched_to: Option<String> = None;
        ui.horizontal(|ui| {
            for tab in tabs {
                let tid = tab.get("id").and_then(Value::as_str).unwrap_or("");
                let tlbl = tab.get("label").and_then(Value::as_str).unwrap_or(tid);
                if ui.selectable_label(active_id == tid, tlbl).clicked() && active_id != tid {
                    switched_to = Some(tid.to_string());
                }
            }
        });

        let effective_id = if let Some(new_tid) = switched_to {
            self.state
                .active_tabs
                .insert(node_id.to_string(), new_tid.clone());
            if let Some(aid) = action_id {
                let mut payload = Map::new();
                payload.insert("activeTabId".to_string(), Value::String(new_tid.clone()));
                self.emit_action(&aid, payload);
            }
            new_tid
        } else {
            active_id
        };

        let active_idx = tabs
            .iter()
            .position(|t| t.get("id").and_then(Value::as_str) == Some(effective_id.as_str()))
            .unwrap_or(0);
        if let Some(child_id) = children.get(active_idx) {
            self.render_node(child_id, ui, depth + 1);
        }
    }

    fn render_error(&self, ui: &mut egui::Ui, props: Option<&Map<String, Value>>) {
        let p = &self.theme.palette;
        let msg = self.prop_str(props, "message").unwrap_or("Unknown error");
        let title = self.prop_str(props, "title");
        let code = self.prop_str(props, "code");
        let recoverable = self.prop_bool(props, "recoverable").unwrap_or(false);

        Frame::new()
            .fill(to_color32(p.surface))
            .stroke(Stroke::new(1.5, to_color32(p.danger)))
            .corner_radius(CornerRadius::same(self.theme.radii.card as u8))
            .inner_margin(Margin::same(self.theme.spacing.md as i8))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    if let Some(t) = title {
                        ui.label(RichText::new(t).strong().color(to_color32(p.danger)));
                    }
                    if let Some(c) = code {
                        ui.label(
                            RichText::new(format!("[{c}]"))
                                .monospace()
                                .color(to_color32(p.muted)),
                        );
                    }
                    if recoverable {
                        ui.label(
                            RichText::new("(Recoverable)")
                                .size(11.0)
                                .color(to_color32(p.warning)),
                        );
                    }
                });
                ui.label(RichText::new(msg).color(to_color32(p.text)));
            });
    }
}

#[cfg(test)]
mod r2_catalog_tests {
    use super::*;
    use client_theme::builtin_dark;
    use client_ui_model::validate_surface_value;
    use serde_json::json;
    use std::hint::black_box;
    use std::time::Instant;

    fn sample_surface_v1(node_count: usize) -> CanonicalUiSurfaceV1 {
        let mut children = Vec::with_capacity(node_count.saturating_sub(1));
        let mut nodes = Vec::with_capacity(node_count);
        for i in 1..node_count {
            let id = format!("n{i}");
            children.push(Value::String(id.clone()));
            nodes.push(json!({
                "id": id,
                "kind": if i % 4 == 0 { "Badge" } else { "Text" },
                "props": if i % 4 == 0 {
                    json!({ "label": format!("Tag {i}"), "tone": "info" })
                } else {
                    json!({ "text": format!("Row {i}: 日本語テキスト rendering") })
                }
            }));
        }
        nodes.insert(
            0,
            json!({
                "id": "root",
                "kind": "Column",
                "props": { "gap": "sm" },
                "children": children
            }),
        );
        let val = json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "surf_egui_bench",
            "revision": 1,
            "root": "root",
            "nodes": nodes,
            "actions": [],
            "fallbackText": "fallback"
        });
        validate_surface_value(&val)
            .value
            .expect("valid sample v1 surface")
    }

    #[test]
    fn catalog_resolve_text_or_binding_cow_parity() {
        let mut surface = sample_surface_v1(2);
        let mut data = Map::new();
        data.insert("str_key".into(), json!("hello"));
        data.insert("num_key".into(), json!(42));
        data.insert("bool_key".into(), json!(true));
        data.insert("null_key".into(), Value::Null);
        surface.data_model = Some(data);

        let theme = builtin_dark();
        let node_map: HashMap<&str, &UiNodeV1> =
            surface.nodes.iter().map(|n| (n.id.as_str(), n)).collect();
        let action_map: HashMap<&str, &UiActionV1> = HashMap::new();
        let mut state = SurfaceRenderState::default();
        let mut output = RenderOutput::default();
        let ctx = RenderCtx {
            surface: &surface,
            node_map: &node_map,
            action_map: &action_map,
            theme: &theme,
            state: &mut state,
            output: &mut output,
            visited: HashSet::new(),
        };

        let p_lit = json!({ "text": "literal" });
        assert_eq!(
            ctx.resolve_text_or_binding(p_lit.as_object(), "text"),
            "literal"
        );
        let p_str = json!({ "text": "fallback", "binding": "str_key" });
        assert_eq!(
            ctx.resolve_text_or_binding(p_str.as_object(), "text"),
            "hello"
        );
        let p_num = json!({ "binding": "num_key" });
        assert_eq!(ctx.resolve_text_or_binding(p_num.as_object(), "text"), "42");
        let p_bool = json!({ "binding": "bool_key" });
        assert_eq!(
            ctx.resolve_text_or_binding(p_bool.as_object(), "text"),
            "true"
        );
        let p_null = json!({ "binding": "null_key" });
        assert_eq!(ctx.resolve_text_or_binding(p_null.as_object(), "text"), "");
        let p_miss = json!({ "text": "fb", "binding": "missing" });
        assert_eq!(
            ctx.resolve_text_or_binding(p_miss.as_object(), "text"),
            "fb"
        );
    }

    #[test]
    #[ignore = "Release micro-benchmark for egui v1 surface catalog rendering; run with: cargo test -p client-render-egui --release bench_egui_catalog_surface_render -- --ignored --nocapture"]
    fn bench_egui_catalog_surface_render() {
        let surface = sample_surface_v1(40);
        let theme = builtin_dark();
        let ctx = egui::Context::default();
        let mut state = SurfaceRenderState::default();
        let iters = 300usize;

        for _ in 0..20 {
            let _ = ctx.run_ui(egui::RawInput::default(), |ui| {
                black_box(SurfaceRenderer::render_surface(
                    ui, &surface, &theme, &mut state,
                ));
            });
        }

        let mut times = Vec::with_capacity(iters);
        for _ in 0..iters {
            let t0 = Instant::now();
            let _ = ctx.run_ui(egui::RawInput::default(), |ui| {
                black_box(SurfaceRenderer::render_surface(
                    ui, &surface, &theme, &mut state,
                ));
            });
            times.push(t0.elapsed().as_nanos() as u64);
        }
        times.sort_unstable();
        println!(
            "egui_catalog_render_40nodes: iters={iters} P50={:.2}us P95={:.2}us P99={:.2}us",
            times[iters / 2] as f64 / 1000.0,
            times[(iters * 95) / 100] as f64 / 1000.0,
            times[(iters * 99) / 100] as f64 / 1000.0
        );
    }
}
