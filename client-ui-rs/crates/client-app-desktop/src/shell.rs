use crate::cli::{EXPERIMENTAL_BADGE_TEXT, READ_ONLY_APPROVAL_NOTICE};
use client_core::{
    CompatibilityEngine, CompositionContext, CompositionPlan, ExtensionCandidate,
    all_reference_extension_candidates,
};
use client_render_egui::{
    ProtectedShellV2Events, SlotStripItem, SurfaceV2RenderState, TrustedShellChrome,
    TrustedShellEvents, TrustedShellState, apply_theme_v2_to_egui, render_extension_slot_strip,
    render_protected_shell_v2_chrome, to_color32,
};
use client_theme::{
    EffectiveColorScheme, ProtectedShellInvariants, ResolvedThemeV2, SemanticTokensV2,
    ThemeLayerPatchV2, WholeConfigSafeStart, resolve_theme_v2,
};
use client_ui_model::SlotId;
use egui::{CornerRadius, Frame, Margin, Rect, RichText, Stroke};
use std::collections::HashMap;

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

/// Platform 2.0 Desktop Shell state holding Theme v2, Extension Host composition plan,
/// 6 reference extensions (or user-managed candidates), Safe Mode state, and per-surface render state.
#[derive(Debug, Clone)]
pub struct DesktopPlatformV2ShellState {
    pub theme_v2: ResolvedThemeV2,
    pub candidates: Vec<ExtensionCandidate>,
    pub composition_plan: CompositionPlan,
    pub safe_start: WholeConfigSafeStart,
    pub safe_mode_reason: Option<String>,
    pub surface_state: SurfaceV2RenderState,
    pub active_slot_order: Vec<SlotId>,
    pub viewport_width_px: u32,
    pub host_mutations: Vec<DesktopHostMutation>,
}

impl Default for DesktopPlatformV2ShellState {
    fn default() -> Self {
        Self::with_reference_extensions(EffectiveColorScheme::Dark)
    }
}

impl DesktopPlatformV2ShellState {
    /// Initializes the Desktop Platform 2.0 shell with Theme v2 and all 6 reference extensions composed.
    pub fn with_reference_extensions(system_scheme: EffectiveColorScheme) -> Self {
        let prefers_dark = system_scheme == EffectiveColorScheme::Dark;
        let (theme_v2, _) = resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, prefers_dark);
        let candidates = all_reference_extension_candidates();
        let ctx = CompositionContext {
            platform: "desktop".to_string(),
            viewport_width_px: 1280,
            theme_fg_hex: theme_v2.tokens.foreground.clone(),
            theme_bg_hex: theme_v2.tokens.background.clone(),
            ..CompositionContext::default()
        };
        let composition_plan = CompatibilityEngine::compose(&candidates, &ctx);
        Self {
            theme_v2,
            candidates,
            composition_plan,
            safe_start: WholeConfigSafeStart::default(),
            safe_mode_reason: None,
            surface_state: SurfaceV2RenderState::default(),
            active_slot_order: SlotId::ALL.to_vec(),
            viewport_width_px: 1280,
            host_mutations: Vec::new(),
        }
    }

    pub fn apply_theme_patch(
        &mut self,
        active_theme: Option<&ThemeLayerPatchV2>,
        user_override: Option<&ThemeLayerPatchV2>,
        system_scheme: EffectiveColorScheme,
    ) {
        let prefers_dark = system_scheme == EffectiveColorScheme::Dark;
        let (resolved, _) = resolve_theme_v2(&SemanticTokensV2::builtin_dark(), active_theme, user_override, None, prefers_dark);
        self.theme_v2 = resolved;
        self.recompose();
    }

    pub fn set_extension_enabled(&mut self, extension_id: &str, enabled: bool) -> bool {
        let mut found = false;
        for c in &mut self.candidates {
            if c.manifest.extension_id == extension_id {
                c.enabled = enabled;
                found = true;
            }
        }
        if found {
            self.recompose();
        }
        found
    }

    pub fn recompose(&mut self) {
        let ctx = CompositionContext {
            platform: "desktop".to_string(),
            viewport_width_px: self.viewport_width_px,
            theme_fg_hex: self.theme_v2.tokens.foreground.clone(),
            theme_bg_hex: self.theme_v2.tokens.background.clone(),
            ..CompositionContext::default()
        };
        self.composition_plan = CompatibilityEngine::compose(&self.candidates, &ctx);
    }

    pub fn enter_safe_mode(&mut self, reason: impl Into<String>) {
        self.safe_start.in_safe_mode = true;
        self.safe_mode_reason = Some(reason.into());
        let (builtin, _) =
            resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
        self.theme_v2 = builtin;
    }

    pub fn exit_safe_mode(&mut self) {
        self.safe_start.in_safe_mode = false;
        self.safe_mode_reason = None;
    }
}

#[derive(Debug, Clone, Default)]
pub struct DesktopPlatformV2ShellTelemetry {
    pub protected_events: ProtectedShellV2Events,
    pub rendered_slots: Vec<SlotId>,
    pub rendered_extension_ids: Vec<String>,
    pub total_rendered_nodes: usize,
    pub triggered_actions: Vec<(String, String)>,
    pub safe_mode_active: bool,
}

/// Renders the Platform 2.0 Desktop Shell:
/// 1. Applies `ResolvedThemeV2` semantic tokens to `egui::Context`
/// 2. Renders immutable Protected Shell v2 chrome (always visible, immune to extensions)
/// 3. When NOT in Safe Mode, projects and renders all composed extension slots simultaneously.
pub fn render_desktop_platform_v2_shell(
    ctx: &egui::Context,
    ui: &mut egui::Ui,
    state: &mut DesktopPlatformV2ShellState,
) -> DesktopPlatformV2ShellTelemetry {
    apply_theme_v2_to_egui(ctx, &state.theme_v2);

    let mut telemetry = DesktopPlatformV2ShellTelemetry {
        safe_mode_active: state.safe_start.in_safe_mode,
        ..Default::default()
    };

    telemetry.protected_events = render_protected_shell_v2_chrome(
        ui,
        &state.theme_v2.protected_shell,
        state.safe_start.in_safe_mode,
        state.safe_mode_reason.as_deref(),
    );

    if telemetry.protected_events.exit_safe_mode_clicked {
        state.exit_safe_mode();
        telemetry.safe_mode_active = false;
    }

    if state.safe_start.in_safe_mode {
        ui.label(
            RichText::new(
                "Safe Mode: Extensions are suspended. Built-in standard desktop UI remains active.",
            )
            .strong(),
        );
        return telemetry;
    }

    // Build lookup of (extension_id, surface_id) -> &SurfaceV2
    let mut surface_lookup: HashMap<(&str, &str), &client_ui_model::SurfaceV2> = HashMap::new();
    for cand in &state.candidates {
        if !cand.enabled {
            continue;
        }
        for surf in &cand.manifest.surfaces {
            surface_lookup.insert((cand.manifest.extension_id.as_str(), surf.surface_id.as_str()), surf);
        }
    }

    let slot_order = state.active_slot_order.clone();
    for slot in slot_order {
        let Some(plan) = state.composition_plan.slot_plans.get(&slot) else {
            continue;
        };
        if plan.visible.is_empty() {
            continue;
        }
        let mut strip_items: Vec<SlotStripItem<'_>> = Vec::new();
        for contrib in &plan.visible {
            let Some(sid) = contrib.surface_id.as_deref() else {
                continue;
            };
            if let Some(surface) = surface_lookup.get(&(contrib.extension_id.as_str(), sid)) {
                strip_items.push(SlotStripItem {
                    extension_id: contrib.extension_id.as_str(),
                    display_name: contrib.provenance_display_name.as_str(),
                    surface,
                });
            }
        }
        if strip_items.is_empty() {
            continue;
        }

        ui.add_space(4.0);
        let strip_out = render_extension_slot_strip(
            ui,
            slot,
            &strip_items,
            &state.theme_v2,
            &mut state.surface_state,
        );
        telemetry.rendered_slots.push(slot);
        telemetry.total_rendered_nodes += strip_out.total_rendered_nodes;
        telemetry.triggered_actions.extend(strip_out.triggered_actions);
        for item in &strip_items {
            if !telemetry
                .rendered_extension_ids
                .iter()
                .any(|id| id == item.extension_id)
            {
                telemetry
                    .rendered_extension_ids
                    .push(item.extension_id.to_string());
            }
        }
    }

    telemetry
}

/// Non-protected host UI mutation operation (`append`, `insert`, `move`, `hide`, `replace`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DesktopHostMutationOp {
    Append,
    Insert,
    Move,
    Hide,
    Replace,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DesktopHostMutation {
    pub extension_id: String,
    pub target_anchor: String,
    pub op: DesktopHostMutationOp,
    pub label: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct DesktopSlotRenderResult {
    pub slot: Option<SlotId>,
    pub rendered_nodes: usize,
    pub rendered_extension_ids: Vec<String>,
    pub triggered_actions: Vec<(String, String)>,
}

impl DesktopPlatformV2ShellState {
    /// Synchronizes this shell view from the single authoritative `DesktopStudioV2Controller`
    /// so Extension Host slots and Studio 2.0 never drift out of sync.
    pub fn sync_from_controller(&mut self, ctrl: &crate::studio_panel::DesktopStudioV2Controller) {
        self.theme_v2 = ctrl.theme_v2.clone();
        self.candidates = ctrl.candidates.clone();
        self.composition_plan = ctrl.composition_plan.clone();
        self.safe_start = ctrl.safe_start.clone();
        self.safe_mode_reason = ctrl.safe_mode_reason.clone();
    }

    /// Updates viewport width for responsive narrow/wide adaptation (`< 768px` enables narrow mode).
    pub fn set_viewport_width_px(&mut self, width_px: u32) {
        if self.viewport_width_px != width_px {
            self.viewport_width_px = width_px;
            self.recompose();
        }
    }

    #[must_use]
    pub const fn is_narrow_viewport(&self) -> bool {
        self.viewport_width_px < 768
    }

    /// Applies a non-protected host UI mutation (`append`, `insert`, `move`, `hide`, `replace`).
    /// Strictly rejects any mutation targeting `protected.*` or `trusted_shell.*`.
    pub fn apply_host_mutation(&mut self, mutation: DesktopHostMutation) -> Result<(), String> {
        let lower = mutation.target_anchor.to_ascii_lowercase();
        if lower.starts_with("protected.")
            || lower.starts_with("trusted_shell.")
            || lower.contains("approval")
            || lower.contains("emergency")
        {
            return Err(format!(
                "protected_host_mutation_rejected: target '{}' is immutable",
                mutation.target_anchor
            ));
        }
        self.host_mutations.push(mutation);
        Ok(())
    }

    /// Restores all non-protected host mutations back to standard desktop UI.
    pub fn restore_standard_host_mutations(&mut self) {
        self.host_mutations.clear();
    }

    #[must_use]
    pub fn is_anchor_hidden(&self, anchor: &str) -> bool {
        self.host_mutations
            .iter()
            .rev()
            .find(|m| m.target_anchor == anchor)
            .is_some_and(|m| m.op == DesktopHostMutationOp::Hide)
    }
}

fn is_protected_desktop_anchor(anchor: &str) -> bool {
    let lower = anchor.to_ascii_lowercase();
    lower.starts_with("protected.")
        || lower.starts_with("trusted_shell.")
        || lower.contains("approval")
        || lower.contains("emergency")
}

/// Renders a single Platform 2.0 `SlotId` directly inside its real product UI anchor.
/// Applies non-protected `host_mutations` (`append`, `insert`, `move`, `hide`, `replace`)
/// while keeping protected chrome immutable. Returns empty telemetry when Safe Mode is active
/// or the anchor is hidden.
pub fn render_desktop_slot(
    ui: &mut egui::Ui,
    state: &mut DesktopPlatformV2ShellState,
    slot: SlotId,
) -> DesktopSlotRenderResult {
    if state.safe_start.in_safe_mode {
        return DesktopSlotRenderResult::default();
    }
    let anchor = slot.as_str();
    if is_protected_desktop_anchor(anchor) || state.is_anchor_hidden(anchor) {
        return DesktopSlotRenderResult::default();
    }

    let slot_mutations: Vec<DesktopHostMutation> = state
        .host_mutations
        .iter()
        .filter(|m| {
            !is_protected_desktop_anchor(&m.target_anchor)
                && (m.target_anchor == anchor
                    || m.target_anchor.starts_with(&format!("{anchor}.")))
        })
        .cloned()
        .collect();

    if let Some(last_mut) = slot_mutations.last() {
        if last_mut.op == DesktopHostMutationOp::Hide {
            return DesktopSlotRenderResult::default();
        }
        if last_mut.op == DesktopHostMutationOp::Replace {
            let label = last_mut
                .label
                .as_deref()
                .unwrap_or("Replaced slot content");
            ui.group(|ui| {
                ui.label(
                    RichText::new(format!("[Extension: {}] {label}", last_mut.extension_id))
                        .small(),
                );
            });
            return DesktopSlotRenderResult {
                slot: Some(slot),
                rendered_nodes: 1,
                rendered_extension_ids: vec![last_mut.extension_id.clone()],
                triggered_actions: Vec::new(),
            };
        }
    }

    let mut result = DesktopSlotRenderResult {
        slot: Some(slot),
        ..Default::default()
    };

    // Apply `Insert` host mutations before composed slot items
    for m in &slot_mutations {
        if m.op == DesktopHostMutationOp::Insert {
            let label = m.label.as_deref().unwrap_or(&m.target_anchor);
            ui.label(RichText::new(format!("[Extension: {}] {label}", m.extension_id)).small());
            result.rendered_nodes += 1;
            if !result
                .rendered_extension_ids
                .iter()
                .any(|id| id == &m.extension_id)
            {
                result.rendered_extension_ids.push(m.extension_id.clone());
            }
        }
    }

    if let Some(plan) = state.composition_plan.slot_plans.get(&slot).cloned()
        && !plan.visible.is_empty()
    {
        let mut surface_lookup: HashMap<(&str, &str), &client_ui_model::SurfaceV2> = HashMap::new();
        for cand in &state.candidates {
            if !cand.enabled {
                continue;
            }
            for surf in &cand.manifest.surfaces {
                surface_lookup.insert(
                    (cand.manifest.extension_id.as_str(), surf.surface_id.as_str()),
                    surf,
                );
            }
        }

        let mut strip_items: Vec<SlotStripItem<'_>> = Vec::new();
        for contrib in &plan.visible {
            let Some(sid) = contrib.surface_id.as_deref() else {
                continue;
            };
            if let Some(surface) = surface_lookup.get(&(contrib.extension_id.as_str(), sid)) {
                strip_items.push(SlotStripItem {
                    extension_id: contrib.extension_id.as_str(),
                    display_name: contrib.provenance_display_name.as_str(),
                    surface,
                });
            }
        }

        // Apply `Move` mutations by moving the target extension's contribution to the front
        for m in &slot_mutations {
            if m.op == DesktopHostMutationOp::Move
                && let Some(pos) = strip_items
                    .iter()
                    .position(|item| item.extension_id == m.extension_id)
            {
                let moved = strip_items.remove(pos);
                strip_items.insert(0, moved);
            }
        }

        if !strip_items.is_empty() {
            let strip_out = render_extension_slot_strip(
                ui,
                slot,
                &strip_items,
                &state.theme_v2,
                &mut state.surface_state,
            );
            result.rendered_nodes += strip_out.total_rendered_nodes;
            result.triggered_actions.extend(strip_out.triggered_actions);
            for item in &strip_items {
                if !result
                    .rendered_extension_ids
                    .iter()
                    .any(|id| id == item.extension_id)
                {
                    result
                        .rendered_extension_ids
                        .push(item.extension_id.to_string());
                }
            }
        }
    }

    // Apply `Append` host mutations after composed slot items
    for m in &slot_mutations {
        if m.op == DesktopHostMutationOp::Append {
            let label = m.label.as_deref().unwrap_or(&m.target_anchor);
            ui.label(RichText::new(format!("[Extension: {}] {label}", m.extension_id)).small());
            result.rendered_nodes += 1;
            if !result
                .rendered_extension_ids
                .iter()
                .any(|id| id == &m.extension_id)
            {
                result.rendered_extension_ids.push(m.extension_id.clone());
            }
        }
    }

    if result.rendered_nodes == 0 && result.rendered_extension_ids.is_empty() {
        return DesktopSlotRenderResult::default();
    }
    result
}
