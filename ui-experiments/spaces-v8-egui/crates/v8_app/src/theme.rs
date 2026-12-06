use eframe::egui::{self, Color32, CornerRadius, Stroke, Visuals};
use v8_core::tokens::{DARK_TOKENS, LIGHT_TOKENS, Rgba, ThemeTokens};

pub fn to_c32(c: Rgba) -> Color32 {
    Color32::from_rgba_unmultiplied(c.r, c.g, c.b, c.a)
}

pub fn tokens_for(light: bool) -> ThemeTokens {
    if light {
        LIGHT_TOKENS
    } else {
        DARK_TOKENS
    }
}

pub fn apply_v8_visuals(ctx: &egui::Context, light: bool) {
    let t = tokens_for(light);
    let mut visuals = if light {
        Visuals::light()
    } else {
        Visuals::dark()
    };

    visuals.panel_fill = to_c32(t.bg);
    visuals.window_fill = to_c32(t.side);
    visuals.extreme_bg_color = to_c32(t.raised);
    visuals.faint_bg_color = to_c32(t.hover);
    visuals.selection.bg_fill = to_c32(t.solid);
    visuals.selection.stroke = Stroke::new(1.0, Color32::WHITE);

    visuals.widgets.noninteractive.bg_fill = to_c32(t.side);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0, to_c32(t.fg));
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0, to_c32(t.line));
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(6);

    visuals.widgets.inactive.bg_fill = to_c32(t.raised);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0, to_c32(t.fg));
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0, to_c32(t.line));
    visuals.widgets.inactive.corner_radius = CornerRadius::same(6);

    visuals.widgets.hovered.bg_fill = to_c32(t.selected);
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0, to_c32(t.fg));
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0, to_c32(t.accent));
    visuals.widgets.hovered.corner_radius = CornerRadius::same(6);

    visuals.widgets.active.bg_fill = to_c32(t.solid);
    visuals.widgets.active.fg_stroke = Stroke::new(1.0, Color32::WHITE);
    visuals.widgets.active.corner_radius = CornerRadius::same(6);

    visuals.window_corner_radius = CornerRadius::same(12);
    visuals.window_stroke = Stroke::new(1.0, to_c32(t.line));

    ctx.set_visuals(visuals);
}
