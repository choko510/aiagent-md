use crate::cli::CliConfig;
use crate::fonts::LoadedFontInfo;
use crate::sample_data::{build_offline_dataset, sample_preview_surface};
use crate::shell::{DesktopShellRenderTelemetry, render_trusted_desktop_shell_bar};
use crate::virtualizer::MessageVirtualizer;
use client_render_egui::{
    AuthStatus, PendingApprovalBanner, RenderOutput, SurfaceRenderState, SurfaceRenderer,
    TrustedShellState, apply_theme_to_egui, to_color32,
};
use client_theme::{
    ProtectedShellInvariants, SafeStartController, SafeStartOutcome, SafeStartSource, ThemeSnapshot,
    builtin_snapshots,
};
use client_transport::{
    ActivityResponseDto, AuthCredentials, ChannelDto, MessageDto, OriginConfig, OverflowPolicy,
    PersonalChatDto, ReadOnlyUiClient, SpaceDto, SseCoalescingQueue, StudioStateDto,
    TransportError,
};
use client_ui_model::{ActionIntentV1, CanonicalUiSurfaceV1, ValidationResult, validate_surface_value};
use egui::{CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke, Vec2};
use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver};
use std::thread;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CenterView {
    Messages,
    SurfacePreview,
}

#[derive(Debug, Clone, Default)]
pub struct FrameTelemetry {
    pub shell: DesktopShellRenderTelemetry,
    pub visible_message_count: usize,
    pub rendered_surface_outputs: Vec<RenderOutput>,
    pub preview_surface_output: Option<RenderOutput>,
    pub scroll_viewport_h: f32,
    pub scroll_content_w: f32,
}

pub struct LiveSyncSnapshot {
    pub auth_label: String,
    pub chats: Vec<PersonalChatDto>,
    pub spaces: Vec<SpaceDto>,
    pub channels: Vec<ChannelDto>,
    pub messages: Vec<MessageDto>,
    pub activity: ActivityResponseDto,
    pub studio: StudioStateDto,
}

pub enum LiveSyncResult {
    Ok(Box<LiveSyncSnapshot>),
    Unauthenticated(String),
    Err(String),
}

pub struct DesktopAppState {
    pub safe_start: SafeStartController,
    pub safe_start_outcome: SafeStartOutcome,
    pub startup_marked: bool,
    pub theme: ThemeSnapshot,
    pub invariants: ProtectedShellInvariants,
    pub shell_state: TrustedShellState,
    pub font_info: LoadedFontInfo,
    pub trusted_web_url: Option<String>,
    pub center_view: CenterView,
    pub show_right_panel: bool,
    pub chats: Vec<PersonalChatDto>,
    pub spaces: Vec<SpaceDto>,
    pub channels: Vec<ChannelDto>,
    pub messages: Vec<MessageDto>,
    pub activity: ActivityResponseDto,
    pub studio: StudioStateDto,
    pub selected_space_id: Option<String>,
    pub selected_channel_id: Option<String>,
    pub preview_surface_validation: ValidationResult<CanonicalUiSurfaceV1>,
    pub surface_state: SurfaceRenderState,
    pub virtualizer: MessageVirtualizer,
    pub sse_queue: SseCoalescingQueue,
    pub program_scroll_y: Option<f32>,
    pub last_viewport_h: f32,
    pub last_content_w: f32,
    pub status_notice: String,
    pub recorded_read_only_intents: Vec<ActionIntentV1>,
    pub is_live_mode: bool,
    sync_rx: Option<Receiver<LiveSyncResult>>,
}

impl DesktopAppState {
    pub fn new(cli: &CliConfig, ctx: &egui::Context, font_info: LoadedFontInfo) -> Self {
        let theme_dir = cli
            .theme_dir
            .clone()
            .unwrap_or_else(default_theme_state_dir);
        let safe_start = SafeStartController::new(theme_dir);

        let requested_theme_raw = cli
            .theme_file
            .as_ref()
            .and_then(|p| std::fs::read_to_string(p).ok());
        let safe_start_outcome = safe_start.begin_startup(requested_theme_raw.as_deref());
        let theme = safe_start_outcome.snapshot.clone();
        apply_theme_to_egui(ctx, &theme);

        let invariants = ProtectedShellInvariants::builtin_default();
        let is_live_mode = cli.server_url.is_some();
        let parsed_origin = cli
            .server_url
            .as_deref()
            .and_then(|u| OriginConfig::parse(u).ok());
        let trusted_web_url = parsed_origin
            .as_ref()
            .map(|origin| format!("{}{}", origin.origin(), origin.full_path("/activity")));

        let mut virtualizer = MessageVirtualizer::new(8.0);
        let (
            auth_status,
            pending_approval,
            chats,
            spaces,
            channels,
            messages,
            activity,
            studio,
            selected_space_id,
            selected_channel_id,
            preview_surface_validation,
        ) = if is_live_mode {
            (
                AuthStatus::NeedsReauth {
                    reason: "Connecting / verifying session...".to_string(),
                },
                None,
                Vec::new(),
                Vec::new(),
                Vec::new(),
                Vec::new(),
                ActivityResponseDto::default(),
                StudioStateDto::default(),
                None,
                None,
                validate_surface_value(&sample_preview_surface()),
            )
        } else {
            let dataset = build_offline_dataset(cli.fixture_count);
            let sel_sp = dataset.spaces.first().map(|s| s.id.clone());
            let sel_ch = dataset.channels.first().map(|c| c.id.clone());
            let prev_val = validate_surface_value(&dataset.preview_surface);
            virtualizer.sync_messages(&dataset.messages, 780.0);
            let pending = derive_pending_approval(&dataset.activity);
            (
                AuthStatus::Authenticated {
                    principal_label: "Offline Sample (Read-Only)".to_string(),
                },
                pending,
                dataset.chats,
                dataset.spaces,
                dataset.channels,
                dataset.messages,
                dataset.activity,
                dataset.studio,
                sel_sp,
                sel_ch,
                prev_val,
            )
        };

        let shell_state = TrustedShellState {
            auth_status,
            pending_approval,
            emergency_stop_active: false,
        };

        let mut app = Self {
            safe_start,
            safe_start_outcome,
            startup_marked: false,
            theme,
            invariants,
            shell_state,
            font_info,
            trusted_web_url,
            center_view: CenterView::Messages,
            show_right_panel: cli.fixture_count.is_none(),
            chats,
            spaces,
            channels,
            messages,
            activity,
            studio,
            selected_space_id,
            selected_channel_id,
            preview_surface_validation,
            surface_state: SurfaceRenderState::default(),
            virtualizer,
            sse_queue: SseCoalescingQueue::new(32, 1, OverflowPolicy::EvictOldest),
            program_scroll_y: None,
            last_viewport_h: 600.0,
            last_content_w: 780.0,
            status_notice: if is_live_mode {
                "Connecting to read-only endpoint...".to_string()
            } else {
                "Offline sample mode active (read-only preview)".to_string()
            },
            recorded_read_only_intents: Vec::new(),
            is_live_mode,
            sync_rx: None,
        };

        if let Some(url) = &cli.server_url {
            app.start_live_sync(
                url.clone(),
                cli.bearer_token.clone(),
                cli.cookie.clone(),
                cli.csrf_token.clone(),
                ctx.clone(),
            );
        }

        app
    }

    pub fn safe_start_source_label(&self) -> &'static str {
        match self.safe_start_outcome.source {
            SafeStartSource::Requested => "requested",
            SafeStartSource::LastKnownGood => "lkg",
            SafeStartSource::BuiltinSafeStart => "builtin_safe_start",
        }
    }

    pub fn mark_first_frame_succeeded(&mut self) {
        if !self.startup_marked {
            let _ = self.safe_start.mark_startup_succeeded(&self.theme);
            self.startup_marked = true;
        }
    }

    pub fn switch_builtin_theme(&mut self, ctx: &egui::Context, theme_id: &str) {
        if let Some(snap) = builtin_snapshots().into_iter().find(|s| s.id == theme_id) {
            self.theme = snap;
            apply_theme_to_egui(ctx, &self.theme);
            let _ = self.safe_start.mark_startup_succeeded(&self.theme);
            self.status_notice = format!("Switched theme to {} (Safe-Start LKG updated)", self.theme.id);
        }
    }

    pub fn reload_preview_surface(&mut self) {
        let val = sample_preview_surface();
        self.preview_surface_validation = validate_surface_value(&val);
    }

    fn start_live_sync(
        &mut self,
        url: String,
        bearer: Option<String>,
        cookie: Option<String>,
        csrf: Option<String>,
        ctx: egui::Context,
    ) {
        let (tx, rx) = mpsc::channel();
        self.sync_rx = Some(rx);
        thread::spawn(move || {
            let res = perform_live_sync(&url, bearer, cookie, csrf);
            let _ = tx.send(res);
            ctx.request_repaint();
        });
    }

    pub fn is_live_sync_pending(&self) -> bool {
        self.sync_rx.is_some()
    }

    pub fn poll_live_sync(&mut self) {
        let Some(rx) = &self.sync_rx else {
            return;
        };
        if let Ok(result) = rx.try_recv() {
            match result {
                LiveSyncResult::Ok(snap) => {
                    self.shell_state.auth_status = AuthStatus::Authenticated {
                        principal_label: snap.auth_label,
                    };
                    self.shell_state.pending_approval = derive_pending_approval(&snap.activity);
                    self.chats = snap.chats;
                    self.spaces = snap.spaces;
                    self.channels = snap.channels;
                    self.messages = snap.messages;
                    self.selected_space_id = self.spaces.first().map(|s| s.id.clone());
                    self.selected_channel_id = self.channels.first().map(|c| c.id.clone());
                    self.activity = snap.activity;
                    self.studio = snap.studio;
                    self.sse_queue
                        .set_revocation_epoch(self.studio.revocation_epoch);
                    if self.sse_queue.take_revocation_invalidation() {
                        self.status_notice = format!(
                            "Synced live read-only projection (revocationEpoch={})",
                            self.studio.revocation_epoch
                        );
                    } else {
                        self.status_notice = "Live read-only projection synced".to_string();
                    }
                    self.virtualizer
                        .sync_messages(&self.messages, self.last_content_w);
                }
                LiveSyncResult::Unauthenticated(reason) => {
                    self.clear_live_projection_on_failure();
                    self.shell_state.auth_status = AuthStatus::NeedsReauth {
                        reason: reason.clone(),
                    };
                    self.status_notice = format!("Re-authentication required: {reason}");
                }
                LiveSyncResult::Err(err_msg) => {
                    self.clear_live_projection_on_failure();
                    self.shell_state.auth_status = AuthStatus::NeedsReauth {
                        reason: format!("Live sync error: {err_msg}"),
                    };
                    self.status_notice = format!("Live sync failed: {err_msg}");
                }
            }
            self.sync_rx = None;
        }
    }

    fn clear_live_projection_on_failure(&mut self) {
        self.shell_state.pending_approval = None;
        self.chats.clear();
        self.spaces.clear();
        self.channels.clear();
        self.messages.clear();
        self.selected_space_id = None;
        self.selected_channel_id = None;
        self.activity = ActivityResponseDto::default();
        self.studio = StudioStateDto::default();
        self.virtualizer
            .sync_messages(&self.messages, self.last_content_w);
    }

    pub fn render_ui(&mut self, ui: &mut egui::Ui) -> FrameTelemetry {
        self.poll_live_sync();
        let ctx = ui.ctx().clone();
        let mut telemetry = FrameTelemetry::default();

        // 1. Non-overridable Trusted Shell Bar (Top)
        let mut requested_theme_switch: Option<String> = None;
        egui::Panel::top("trusted_desktop_shell_top")
            .frame(
                Frame::new()
                    .fill(to_color32(self.invariants.palette.shell_bg))
                    .inner_margin(Margin::symmetric(8, 6)),
            )
            .show(ui, |ui| {
                let shell_tel = render_trusted_desktop_shell_bar(
                    ui,
                    &self.shell_state,
                    &self.invariants,
                    self.trusted_web_url.as_deref(),
                );
                if shell_tel.shell_events.stop_clicked {
                    self.shell_state.emergency_stop_active = !self.shell_state.emergency_stop_active;
                    self.status_notice = if self.shell_state.emergency_stop_active {
                        "Local Emergency Stop active — live polling halted (Web approval/stop remains authoritative)"
                            .to_string()
                    } else {
                        "Local Emergency Stop cleared (read-only preview)".to_string()
                    };
                }
                if shell_tel.shell_events.approve_clicked.is_some()
                    || shell_tel.shell_events.reject_clicked.is_some()
                {
                    self.status_notice =
                        "NON-BYPASS: Approval decisions are disabled in native preview. Use Trusted Web Approval."
                            .to_string();
                }
                if shell_tel.shell_events.reauth_clicked {
                    self.status_notice =
                        "Re-authentication must be completed via Trusted Web Session.".to_string();
                }
                telemetry.shell = shell_tel;
            });

        // 2. Left Sidebar: Spaces / Chats / Channels / Theme Safe-Start Controls
        let pal = self.theme.palette.clone();
        egui::Panel::left("desktop_nav_sidebar")
            .default_size(240.0)
            .frame(
                Frame::new()
                    .fill(to_color32(pal.surface))
                    .stroke(Stroke::new(1.0, to_color32(pal.border)))
                    .inner_margin(Margin::same(10)),
            )
            .show(ui, |ui| {
                ui.label(
                    RichText::new("Spaces V8 (Read-Only)")
                        .strong()
                        .size(15.0)
                        .color(to_color32(pal.text)),
                );
                ui.add_space(6.0);

                ui.horizontal(|ui| {
                    if ui
                        .selectable_label(self.center_view == CenterView::Messages, "Messages")
                        .clicked()
                    {
                        self.center_view = CenterView::Messages;
                    }
                    if ui
                        .selectable_label(
                            self.center_view == CenterView::SurfacePreview,
                            "IR Surface",
                        )
                        .clicked()
                    {
                        self.center_view = CenterView::SurfacePreview;
                    }
                });
                ui.checkbox(&mut self.show_right_panel, "Activity & Studio");
                ui.separator();

                ui.label(
                    RichText::new("Personal Chats")
                        .size(12.0)
                        .strong()
                        .color(to_color32(pal.muted)),
                );
                for ch in &self.chats {
                    ui.label(
                        RichText::new(format!("{} {}", ch.icon.as_deref().unwrap_or("💬"), ch.title))
                            .size(12.5)
                            .color(to_color32(pal.text)),
                    );
                }

                ui.add_space(8.0);
                ui.label(
                    RichText::new("Spaces & Channels")
                        .size(12.0)
                        .strong()
                        .color(to_color32(pal.muted)),
                );
                for sp in &self.spaces {
                    let selected = self.selected_space_id.as_deref() == Some(sp.id.as_str());
                    if ui
                        .selectable_label(
                            selected,
                            format!("{} {}", sp.icon.as_deref().unwrap_or("📁"), sp.name),
                        )
                        .clicked()
                    {
                        self.selected_space_id = Some(sp.id.clone());
                    }
                }
                for ch in &self.channels {
                    let selected = self.selected_channel_id.as_deref() == Some(ch.id.as_str());
                    if ui
                        .selectable_label(selected, format!("# {}", ch.name))
                        .clicked()
                    {
                        self.selected_channel_id = Some(ch.id.clone());
                    }
                }

                ui.separator();
                ui.label(
                    RichText::new(format!(
                        "Theme Safe-Start: {} ({})",
                        self.theme.id,
                        self.safe_start_source_label()
                    ))
                    .size(11.5)
                    .color(to_color32(pal.muted)),
                );
                ui.horizontal_wrapped(|ui| {
                    for id in [
                        "builtin.dark",
                        "builtin.light",
                        "builtin.oled",
                        "builtin.high_contrast",
                    ] {
                        let short = id.strip_prefix("builtin.").unwrap_or(id);
                        if ui.small_button(short).clicked() {
                            requested_theme_switch = Some(id.to_string());
                        }
                    }
                });
            });

        // 3. Optional Right Panel: Read-Only Activity & Studio/Safe-Start Inspector
        if self.show_right_panel {
            egui::Panel::right("desktop_activity_panel")
                .default_size(280.0)
                .frame(
                    Frame::new()
                        .fill(to_color32(pal.surface))
                        .stroke(Stroke::new(1.0, to_color32(pal.border)))
                        .inner_margin(Margin::same(10)),
                )
                .show(ui, |ui| {
                    ui.label(
                        RichText::new("Activity Projection (Read-Only)")
                            .strong()
                            .size(14.0)
                            .color(to_color32(pal.text)),
                    );
                    let bc = &self.activity.badge_counts;
                    ui.label(
                        RichText::new(format!(
                            "Approvals: {} | Running: {} | Watches: {}",
                            bc.pending_approvals, bc.running_runs, bc.active_watches
                        ))
                        .size(12.0)
                        .color(to_color32(pal.info)),
                    );
                    ui.add_space(4.0);
                    for item in self.activity.items.iter().take(10) {
                        Frame::new()
                            .fill(to_color32(pal.elevated))
                            .stroke(Stroke::new(1.0, to_color32(pal.border)))
                            .corner_radius(CornerRadius::same(6))
                            .inner_margin(Margin::same(6))
                            .show(ui, |ui| {
                                ui.label(
                                    RichText::new(format!("[{}] {}", item.kind, item.title))
                                        .size(12.0)
                                        .strong()
                                        .color(to_color32(pal.text)),
                                );
                                ui.label(
                                    RichText::new(format!("status: {}", item.status))
                                        .size(11.0)
                                        .color(to_color32(pal.muted)),
                                );
                            });
                        ui.add_space(4.0);
                    }

                    ui.separator();
                    ui.label(
                        RichText::new("Studio & Quarantine")
                            .strong()
                            .size(13.0)
                            .color(to_color32(pal.text)),
                    );
                    ui.label(
                        RichText::new(format!(
                            "revocationEpoch: {} | wasmEnabled: {}",
                            self.studio.revocation_epoch, self.studio.policy.wasm_enabled
                        ))
                        .size(11.5)
                        .color(to_color32(pal.muted)),
                    );
                    ui.label(
                        RichText::new(format!(
                            "Quarantined themes: {}",
                            self.safe_start_outcome.quarantined_themes.len()
                        ))
                        .size(11.5)
                        .color(to_color32(pal.warning)),
                    );
                });
        }

        // 4. Central Panel: Virtualized Message List or Canonical IR v1 Surface Preview
        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(to_color32(pal.background))
                    .inner_margin(Margin::same(12)),
            )
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new(&self.status_notice)
                            .size(12.0)
                            .color(to_color32(pal.muted)),
                    );
                });
                ui.add_space(6.0);

                match self.center_view {
                    CenterView::Messages => {
                        let content_w = ui.available_width().max(240.0);
                        let viewport_h = ui.available_height().max(200.0);
                        self.last_content_w = content_w;
                        self.last_viewport_h = viewport_h;
                        telemetry.scroll_content_w = content_w;
                        telemetry.scroll_viewport_h = viewport_h;

                        self.virtualizer.sync_messages(&self.messages, content_w);
                        let total_h = self.virtualizer.total_height();

                        let mut scroll = ScrollArea::vertical()
                            .id_salt("desktop_msg_scroll")
                            .auto_shrink([false, false]);
                        if let Some(y) = self.program_scroll_y.take() {
                            scroll = scroll.vertical_scroll_offset(y);
                        }

                        let mut rendered_count = 0usize;
                        let mut measured_updates: Vec<(usize, f32)> = Vec::new();

                        scroll.show_viewport(ui, |ui, viewport| {
                            ui.set_min_width(content_w);
                            ui.set_min_height(total_h.max(viewport.height()));

                            let range = self.virtualizer.visible_range(
                                viewport.min.y,
                                viewport.height(),
                                3,
                            );
                            rendered_count = range.len();

                            if range.start < self.messages.len() {
                                let top_pad = self.virtualizer.item_top(range.start);
                                if top_pad > 0.0 {
                                    ui.add_space(top_pad);
                                }

                                for idx in range.clone() {
                                    let msg = &self.messages[idx];
                                    let card_resp = Frame::new()
                                        .fill(to_color32(pal.surface))
                                        .stroke(Stroke::new(1.0, to_color32(pal.border)))
                                        .corner_radius(CornerRadius::same(
                                            self.theme.radii.card as u8,
                                        ))
                                        .inner_margin(Margin::same(10))
                                        .show(ui, |ui| {
                                            ui.label(
                                                RichText::new(format!(
                                                    "{} ({})",
                                                    msg.role, msg.id
                                                ))
                                                .size(11.5)
                                                .strong()
                                                .color(to_color32(pal.accent)),
                                            );
                                            ui.label(
                                                RichText::new(&msg.content)
                                                    .size(
                                                        self.theme.typography.base_font_size_px
                                                            as f32,
                                                    )
                                                    .color(to_color32(pal.text)),
                                            );
                                            if let Some(raw_surf) = &msg.ui_surface {
                                                ui.add_space(6.0);
                                                let val = validate_surface_value(raw_surf);
                                                let out = SurfaceRenderer::render_or_fallback(
                                                    ui,
                                                    &val,
                                                    Some("Surface fallback"),
                                                    &self.theme,
                                                    &mut self.surface_state,
                                                );
                                                if !out.emitted_intents.is_empty() {
                                                    self.recorded_read_only_intents
                                                        .extend(out.emitted_intents.clone());
                                                    self.status_notice =
                                                        "Read-only preview: surface action intent captured locally (no server write)"
                                                            .to_string();
                                                }
                                                telemetry.rendered_surface_outputs.push(out);
                                            }
                                        });
                                    let h = card_resp.response.rect.height();
                                    measured_updates.push((idx, h));
                                    ui.add_space(self.virtualizer.item_spacing);
                                }

                                let last_bottom = if let Some(last_idx) = range.end.checked_sub(1) {
                                    self.virtualizer.item_top(last_idx)
                                        + self.virtualizer.item_height(last_idx)
                                        + self.virtualizer.item_spacing
                                } else {
                                    0.0
                                };
                                let bottom_pad = (total_h - last_bottom).max(0.0);
                                if bottom_pad > 0.0 {
                                    ui.add_space(bottom_pad);
                                }
                            }
                        });

                        for (idx, h) in measured_updates {
                            self.virtualizer.record_measured_height(idx, h, content_w);
                        }
                        telemetry.visible_message_count = rendered_count;
                    }
                    CenterView::SurfacePreview => {
                        ScrollArea::vertical().show(ui, |ui| {
                            let out = SurfaceRenderer::render_or_fallback(
                                ui,
                                &self.preview_surface_validation,
                                Some("Read-only surface preview fallback"),
                                &self.theme,
                                &mut self.surface_state,
                            );
                            if !out.emitted_intents.is_empty() {
                                self.recorded_read_only_intents
                                    .extend(out.emitted_intents.clone());
                                self.status_notice =
                                    "Read-only preview: action intent recorded locally (not dispatched)"
                                        .to_string();
                            }
                            telemetry.preview_surface_output = Some(out);
                        });
                    }
                }

                // Read-only composer posture notice (no write dispatch from experimental desktop)
                ui.add_space(4.0);
                Frame::new()
                    .fill(to_color32(pal.elevated))
                    .stroke(Stroke::new(1.0, to_color32(pal.border)))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(10, 6))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(
                                RichText::new("Read-Only Projection Mode — Message sending & tool approvals are handled in Trusted Web UI.")
                                    .size(11.5)
                                    .color(to_color32(pal.muted)),
                            );
                            if ui.add_enabled(false, egui::Button::new(RichText::new("Send (Web Only)").size(11.5)).min_size(Vec2::new(96.0, 24.0))).clicked() {}
                        });
                    });
            });

        if let Some(id) = requested_theme_switch {
            self.switch_builtin_theme(&ctx, &id);
        }

        telemetry
    }
}

fn default_theme_state_dir() -> PathBuf {
    if let Ok(local) = std::env::var("LOCALAPPDATA")
        && !local.trim().is_empty()
    {
        return PathBuf::from(local)
            .join("aiagent-spaces-v8-desktop")
            .join("theme-state");
    }
    std::env::temp_dir()
        .join("aiagent-spaces-v8-desktop")
        .join("theme-state")
}

fn derive_pending_approval(activity: &ActivityResponseDto) -> Option<PendingApprovalBanner> {
    activity
        .items
        .iter()
        .find(|it| it.kind == "approval" && it.status == "PENDING")
        .map(|it| PendingApprovalBanner {
            approval_id: it.id.clone(),
            tool_key: it
                .tool_key
                .clone()
                .unwrap_or_else(|| "approval".to_string()),
            summary: format!("{} [Open Trusted Web UI to decide]", it.title),
        })
}

enum LiveSyncFailure {
    Unauthenticated(String),
    Transport(TransportError),
}

impl From<TransportError> for LiveSyncFailure {
    fn from(value: TransportError) -> Self {
        Self::Transport(value)
    }
}

fn try_live_sync(
    url: &str,
    bearer: Option<String>,
    cookie: Option<String>,
    csrf: Option<String>,
) -> Result<LiveSyncSnapshot, LiveSyncFailure> {
    let creds = if let Some(tok) = bearer {
        AuthCredentials::bearer(tok)?
    } else if let Some(ck) = cookie {
        AuthCredentials::session_cookie(ck, csrf)?
    } else {
        AuthCredentials::None
    };

    let client = ReadOnlyUiClient::from_origin(url, creds)?;
    let sess = client.get_auth_session()?;
    if !sess.authenticated {
        return Err(LiveSyncFailure::Unauthenticated(
            "Session is not authenticated (authenticated=false)".to_string(),
        ));
    }
    let auth_label = format!(
        "{} ({})",
        sess.user_id.unwrap_or_else(|| "user".into()),
        sess.auth_mode.unwrap_or_else(|| "session".into())
    );

    let chats = client.list_chats()?;
    let spaces = client.list_spaces()?;
    let channels = if let Some(sp) = spaces.first() {
        client.list_space_channels(&sp.id)?
    } else {
        Vec::new()
    };
    let messages = if let Some(ch) = channels.first() {
        client.list_channel_messages(&ch.id, Some(100))?
    } else {
        Vec::new()
    };
    let activity = client.get_activity(Some("all"), Some(50))?;
    let studio = client.get_studio_state()?;

    Ok(LiveSyncSnapshot {
        auth_label,
        chats,
        spaces,
        channels,
        messages,
        activity,
        studio,
    })
}

fn perform_live_sync(
    url: &str,
    bearer: Option<String>,
    cookie: Option<String>,
    csrf: Option<String>,
) -> LiveSyncResult {
    match try_live_sync(url, bearer, cookie, csrf) {
        Ok(snap) => LiveSyncResult::Ok(Box::new(snap)),
        Err(LiveSyncFailure::Unauthenticated(reason)) => LiveSyncResult::Unauthenticated(reason),
        Err(LiveSyncFailure::Transport(e)) => LiveSyncResult::Err(e.to_string()),
    }
}
