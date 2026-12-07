use crate::cli::{EXPERIMENTAL_BADGE_TEXT, READ_ONLY_APPROVAL_NOTICE};
use client_render_egui::{
    TrustedShellChrome, TrustedShellEvents, TrustedShellState, to_color32,
};
use client_theme::ProtectedShellInvariants;
use egui::{CornerRadius, Frame, Margin, Rect, RichText, Stroke};

#[derive(Debug, Clone, Default)]
pub struct DesktopShellRenderTelemetry {
    pub shell_events: TrustedShellEvents,
    pub experimental_badge_rect: Option<Rect>,
    pub read_only_notice_rect: Option<Rect>,
    pub trusted_web_link_clicked: bool,
}

/// Renders the non-overridable Trusted Shell Bar at the top of the window using
/// `ProtectedShellInvariants` & `ProtectedPalette::BUILTIN` exclusively.
/// Includes the mandatory `EXPERIMENTAL (Windows Native Preview)` badge,
/// Trusted Auth / Approval / Emergency Stop controls, and a read-only notice/link
/// pointing to Trusted Web Approval (never bypassing approvals locally).
pub fn render_trusted_desktop_shell_bar(
    ui: &mut egui::Ui,
    shell_state: &TrustedShellState,
    invariants: &ProtectedShellInvariants,
    trusted_web_approval_url: Option<&str>,
) -> DesktopShellRenderTelemetry {
    let mut telemetry = DesktopShellRenderTelemetry::default();
    let pal = invariants.palette;
    let badge_font_sz = invariants.min_protected_button_font_size_px.max(12.0);
    let border_w = invariants.min_focus_outline_width_px.max(1.5);

    let bar_frame = Frame::new()
        .fill(to_color32(pal.shell_bg))
        .stroke(Stroke::new(border_w, to_color32(pal.shell_border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::symmetric(10, 6));

    bar_frame.show(ui, |ui| {
        ui.horizontal_wrapped(|ui| {
            // Mandatory non-hideable EXPERIMENTAL badge using protected high-contrast colors
            let badge_frame = Frame::new()
                .fill(to_color32(pal.stop_bg))
                .stroke(Stroke::new(border_w, to_color32(pal.focus_ring)))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(10, 4));
            let badge_resp = badge_frame.show(ui, |ui| {
                ui.label(
                    RichText::new(EXPERIMENTAL_BADGE_TEXT)
                        .size(badge_font_sz)
                        .strong()
                        .color(to_color32(pal.stop_fg)),
                );
            });
            telemetry.experimental_badge_rect = Some(badge_resp.response.rect);

            ui.add_space(6.0);

            // Read-only / non-bypass notice + optional link to Trusted Web Approval
            let notice_frame = Frame::new()
                .fill(to_color32(pal.auth_bg))
                .stroke(Stroke::new(1.0, to_color32(pal.shell_border)))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(8, 4));
            let notice_resp = notice_frame.show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new(READ_ONLY_APPROVAL_NOTICE)
                            .size(11.5)
                            .color(to_color32(pal.auth_fg)),
                    );
                    if let Some(url) = trusted_web_approval_url
                        && ui
                            .hyperlink_to(
                                RichText::new("Open Trusted Web Approval ↗")
                                    .size(11.5)
                                    .strong()
                                    .color(to_color32(pal.focus_ring)),
                                url,
                            )
                            .clicked()
                    {
                        telemetry.trusted_web_link_clicked = true;
                    }
                });
            });
            telemetry.read_only_notice_rect = Some(notice_resp.response.rect);
        });

        ui.add_space(6.0);
        telemetry.shell_events = TrustedShellChrome::render(ui, shell_state, invariants);
    });

    telemetry
}
