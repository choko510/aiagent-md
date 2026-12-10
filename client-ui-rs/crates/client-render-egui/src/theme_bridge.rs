use client_theme::{RgbaColor, ThemeBase, ThemeSnapshot};
use egui::{Color32, CornerRadius, Stroke, Visuals};

pub fn to_color32(c: RgbaColor) -> Color32 {
    Color32::from_rgba_unmultiplied(c.r, c.g, c.b, c.a)
}

pub fn apply_theme_to_egui(ctx: &egui::Context, theme: &ThemeSnapshot) {
    let p = &theme.palette;
    let mut visuals = match theme.base {
        ThemeBase::Light => Visuals::light(),
        ThemeBase::Dark | ThemeBase::Oled | ThemeBase::HighContrast => Visuals::dark(),
    };

    visuals.panel_fill = to_color32(p.background);
    visuals.window_fill = to_color32(p.surface);
    visuals.extreme_bg_color = to_color32(p.elevated);
    visuals.faint_bg_color = to_color32(p.hover);
    visuals.selection.bg_fill = to_color32(p.accent_solid);
    visuals.selection.stroke = Stroke::new(
        theme.protected_shell.min_focus_outline_width_px.max(1.0),
        to_color32(p.on_accent),
    );

    let ctrl_r = (theme.radii.control.round().clamp(0.0, 255.0)) as u8;
    let dlg_r = (theme.radii.dialog.round().clamp(0.0, 255.0)) as u8;

    visuals.widgets.noninteractive.bg_fill = to_color32(p.surface);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0, to_color32(p.text));
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0, to_color32(p.border));
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(ctrl_r);

    visuals.widgets.inactive.bg_fill = to_color32(p.elevated);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0, to_color32(p.text));
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0, to_color32(p.border));
    visuals.widgets.inactive.corner_radius = CornerRadius::same(ctrl_r);

    visuals.widgets.hovered.bg_fill = to_color32(p.selected);
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0, to_color32(p.text));
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.5, to_color32(p.accent));
    visuals.widgets.hovered.corner_radius = CornerRadius::same(ctrl_r);

    visuals.widgets.active.bg_fill = to_color32(p.accent_solid);
    visuals.widgets.active.fg_stroke = Stroke::new(1.0, to_color32(p.on_accent));
    visuals.widgets.active.corner_radius = CornerRadius::same(ctrl_r);

    visuals.window_corner_radius = CornerRadius::same(dlg_r);
    visuals.window_stroke = Stroke::new(1.0, to_color32(p.border));

    let egui_theme = match theme.base {
        ThemeBase::Light => egui::Theme::Light,
        ThemeBase::Dark | ThemeBase::Oled | ThemeBase::HighContrast => egui::Theme::Dark,
    };
    ctx.set_theme(egui_theme);
    ctx.set_visuals_of(egui_theme, visuals);
    ctx.style_mut_of(egui_theme, |style| {
        style.spacing.item_spacing = egui::vec2(theme.spacing.sm, theme.spacing.sm);
    });
}
