use client_render_egui::to_color32;
use client_theme::ProtectedShellInvariants;
use client_transport::{
    DEFAULT_MAX_OBSERVE_FRAME_BYTES, ObserveClientCommand, ObserveFrameDecoder, ObserveFrameMeta,
    ObserveStatusMessage, TransportError,
};
use egui::{
    Color32, ColorImage, CornerRadius, Frame, Margin, RichText, Stroke, TextureHandle,
    TextureOptions,
};
use serde::{Deserialize, Serialize};
use std::fmt;
use std::sync::atomic::{Ordering, compiler_fence};

pub const DEFAULT_MAX_OBSERVE_IMAGE_DIM: u32 = 4096;
pub const DEFAULT_MAX_OBSERVE_IMAGE_PIXELS: u64 = 4096 * 4096;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ObserveFreshness {
    Live,
    Stale,
    PrivacyBlocked,
    Revoked,
    Paused,
    #[default]
    Disconnected,
}

impl ObserveFreshness {
    #[must_use]
    pub const fn requires_immediate_wipe(self) -> bool {
        matches!(self, Self::Stale | Self::PrivacyBlocked | Self::Revoked)
    }

    #[must_use]
    pub fn from_status_str(raw: &str) -> Self {
        match raw.trim().to_ascii_uppercase().as_str() {
            "LIVE" | "ACTIVE" | "STREAMING" => Self::Live,
            "STALE" => Self::Stale,
            "PRIVACY_BLOCKED" | "BLOCKED" => Self::PrivacyBlocked,
            "REVOKED" => Self::Revoked,
            "PAUSED" => Self::Paused,
            _ => Self::Disconnected,
        }
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Live => "LIVE",
            Self::Stale => "STALE",
            Self::PrivacyBlocked => "PRIVACY_BLOCKED",
            Self::Revoked => "REVOKED",
            Self::Paused => "PAUSED",
            Self::Disconnected => "DISCONNECTED",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum TakeoverTrustedUiState {
    #[default]
    Idle,
    AwaitingApproval {
        task_id: String,
        ticket_id: String,
        lease_id: String,
        approval_id: String,
    },
    Active {
        task_id: String,
        ticket_id: String,
        lease_id: String,
        approval_id: String,
        expires_at_ms: Option<u64>,
    },
    Aborted {
        reason: String,
    },
}

impl TakeoverTrustedUiState {
    #[must_use]
    pub const fn is_active(&self) -> bool {
        matches!(self, Self::Active { .. })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ImageDecodeLimits {
    pub max_encoded_bytes: usize,
    pub max_width: u32,
    pub max_height: u32,
    pub max_pixels: u64,
}

impl Default for ImageDecodeLimits {
    fn default() -> Self {
        Self {
            max_encoded_bytes: DEFAULT_MAX_OBSERVE_FRAME_BYTES,
            max_width: DEFAULT_MAX_OBSERVE_IMAGE_DIM,
            max_height: DEFAULT_MAX_OBSERVE_IMAGE_DIM,
            max_pixels: DEFAULT_MAX_OBSERVE_IMAGE_PIXELS,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ObservePanelError {
    ProductionHardOff,
    SurfaceNotVisible,
    HumanTakeoverActive,
    TaskScopeMismatch,
    BlockedFreshness(ObserveFreshness),
    FrameTooLarge { len: usize, max: usize },
    InvalidImageDimensions { width: u32, height: u32 },
    UnsupportedOrCorruptImage(String),
    Transport(String),
}

impl fmt::Display for ObservePanelError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ProductionHardOff => write!(f, "observation disabled by production_hard_off"),
            Self::SurfaceNotVisible => {
                write!(
                    f,
                    "observation surface is hidden, minimized, or backgrounded"
                )
            }
            Self::HumanTakeoverActive => {
                write!(f, "observation blocked while human takeover is active")
            }
            Self::TaskScopeMismatch => write!(f, "frame task_id does not match scoped_task_id"),
            Self::BlockedFreshness(st) => {
                write!(f, "observation blocked in freshness state {}", st.label())
            }
            Self::FrameTooLarge { len, max } => {
                write!(f, "frame size {len} exceeds limit {max}")
            }
            Self::InvalidImageDimensions { width, height } => {
                write!(f, "image dimensions {width}x{height} exceed safety bounds")
            }
            Self::UnsupportedOrCorruptImage(msg) => write!(f, "invalid image payload: {msg}"),
            Self::Transport(msg) => write!(f, "transport error: {msg}"),
        }
    }
}

impl From<TransportError> for ObservePanelError {
    fn from(err: TransportError) -> Self {
        Self::Transport(err.to_string())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ObservePanelAction {
    ClientCommand(ObserveClientCommand),
    RequestTakeover {
        task_id: String,
    },
    ConfirmTakeoverApproval {
        task_id: String,
        ticket_id: String,
        lease_id: String,
        approval_id: String,
    },
    ReleaseTakeover {
        task_id: String,
        lease_id: String,
    },
    AbortTakeover {
        task_id: String,
    },
}

#[derive(Debug, Clone, Default)]
pub struct ObservePanelTelemetry {
    pub actions: Vec<ObservePanelAction>,
    pub wiped_on_render: bool,
    pub texture_present: bool,
    pub hard_off_banner_shown: bool,
    pub takeover_banner_shown: bool,
}

pub struct ObservePanelState {
    /// Fail-closed production hard-off flag (defaults to `true` = disabled).
    pub production_hard_off: bool,
    pub scoped_task_id: Option<String>,
    /// Strictly read-only observation channel (no input injection API).
    read_only: bool,
    pub freshness: ObserveFreshness,
    pub is_window_visible: bool,
    pub is_window_minimized: bool,
    pub is_backgrounded: bool,
    pub decoder: ObserveFrameDecoder,
    pub limits: ImageDecodeLimits,
    frame_bytes: Vec<u8>,
    latest_meta: Option<ObserveFrameMeta>,
    latest_color_image: Option<ColorImage>,
    texture: Option<TextureHandle>,
    pub takeover: TakeoverTrustedUiState,
    pub last_error: Option<String>,
    pub wipe_count: u64,
}

impl Default for ObservePanelState {
    fn default() -> Self {
        Self {
            production_hard_off: true,
            scoped_task_id: None,
            read_only: true,
            freshness: ObserveFreshness::Disconnected,
            is_window_visible: true,
            is_window_minimized: false,
            is_backgrounded: false,
            decoder: ObserveFrameDecoder::default(),
            limits: ImageDecodeLimits::default(),
            frame_bytes: Vec::new(),
            latest_meta: None,
            latest_color_image: None,
            texture: None,
            takeover: TakeoverTrustedUiState::Idle,
            last_error: None,
            wipe_count: 0,
        }
    }
}

impl Drop for ObservePanelState {
    fn drop(&mut self) {
        self.wipe_texture_and_bytes();
    }
}

impl ObservePanelState {
    #[must_use]
    pub const fn is_read_only(&self) -> bool {
        self.read_only
    }

    #[must_use]
    pub const fn is_surface_active(&self) -> bool {
        self.is_window_visible && !self.is_window_minimized && !self.is_backgrounded
    }

    #[must_use]
    pub fn requires_immediate_wipe(&self) -> bool {
        self.production_hard_off
            || !self.is_surface_active()
            || self.freshness.requires_immediate_wipe()
            || self.takeover.is_active()
    }

    #[must_use]
    pub fn frame_bytes_len(&self) -> usize {
        self.frame_bytes.len()
    }

    #[must_use]
    pub fn has_texture(&self) -> bool {
        self.texture.is_some()
    }

    #[must_use]
    pub fn has_color_image(&self) -> bool {
        self.latest_color_image.is_some()
    }

    #[must_use]
    pub fn latest_meta(&self) -> Option<&ObserveFrameMeta> {
        self.latest_meta.as_ref()
    }

    pub fn bind_task_scope(&mut self, task_id: impl Into<String>, initial_revocation_epoch: u64) {
        self.wipe_texture_and_bytes();
        self.scoped_task_id = Some(task_id.into());
        self.decoder =
            ObserveFrameDecoder::new(self.limits.max_encoded_bytes, initial_revocation_epoch);
        self.freshness = ObserveFreshness::Disconnected;
        self.last_error = None;
    }

    /// Immediately zeroizes raw frame bytes and drops `TextureHandle` and `ColorImage`.
    pub fn wipe_texture_and_bytes(&mut self) {
        let had_data = !self.frame_bytes.is_empty()
            || self.texture.is_some()
            || self.latest_color_image.is_some()
            || self.latest_meta.is_some();

        if !self.frame_bytes.is_empty() {
            for b in &mut self.frame_bytes {
                // SAFETY: `b` is a valid mutable reference to an initialized `u8` in `self.frame_bytes`.
                unsafe {
                    std::ptr::write_volatile(b, 0);
                }
            }
            compiler_fence(Ordering::SeqCst);
            self.frame_bytes.clear();
            self.frame_bytes.shrink_to_fit();
        }
        self.texture = None;
        self.latest_color_image = None;
        self.latest_meta = None;
        if had_data {
            self.wipe_count = self.wipe_count.saturating_add(1);
        }
    }

    pub fn set_freshness(&mut self, freshness: ObserveFreshness) {
        self.freshness = freshness;
        if freshness.requires_immediate_wipe() {
            self.wipe_texture_and_bytes();
        }
    }

    pub fn set_window_visibility(&mut self, visible: bool) {
        self.is_window_visible = visible;
        if !visible {
            self.wipe_texture_and_bytes();
        }
    }

    pub fn on_window_minimized(&mut self, minimized: bool) {
        self.is_window_minimized = minimized;
        if minimized {
            self.wipe_texture_and_bytes();
        }
    }

    pub fn on_app_backgrounded(&mut self, backgrounded: bool) {
        self.is_backgrounded = backgrounded;
        if backgrounded {
            self.wipe_texture_and_bytes();
        }
    }

    pub fn on_revocation_epoch(&mut self, new_epoch: u64) {
        if new_epoch > self.decoder.revocation_epoch() {
            self.decoder.mark_revoked(new_epoch);
            self.freshness = ObserveFreshness::Revoked;
            self.wipe_texture_and_bytes();
        }
    }

    pub fn on_status_message(&mut self, status: &ObserveStatusMessage) {
        let next = ObserveFreshness::from_status_str(&status.state);
        self.freshness = next;
        if status.wipe_frame || next.requires_immediate_wipe() {
            self.wipe_texture_and_bytes();
        }
        if let Some(reason) = &status.reason {
            self.last_error = Some(reason.clone());
        }
    }

    /// Decodes a `aiagent-observe-v1` binary WS frame via `ObserveFrameDecoder`,
    /// enforces size/dimension limits, and updates `ColorImage` + `TextureHandle`.
    pub fn ingest_ws_binary_frame(
        &mut self,
        ctx: &egui::Context,
        task_id: &str,
        payload: &[u8],
    ) -> Result<(), ObservePanelError> {
        if self.production_hard_off {
            self.wipe_texture_and_bytes();
            return Err(ObservePanelError::ProductionHardOff);
        }
        if !self.is_surface_active() {
            self.wipe_texture_and_bytes();
            return Err(ObservePanelError::SurfaceNotVisible);
        }
        if self.takeover.is_active() {
            self.wipe_texture_and_bytes();
            return Err(ObservePanelError::HumanTakeoverActive);
        }
        if self.scoped_task_id.as_deref() != Some(task_id) {
            return Err(ObservePanelError::TaskScopeMismatch);
        }
        if self.freshness.requires_immediate_wipe() {
            self.wipe_texture_and_bytes();
            return Err(ObservePanelError::BlockedFreshness(self.freshness));
        }
        if payload.len() > self.limits.max_encoded_bytes {
            return Err(ObservePanelError::FrameTooLarge {
                len: payload.len(),
                max: self.limits.max_encoded_bytes,
            });
        }

        let decoded = match self.decoder.decode_binary_frame(payload) {
            Ok(frame) => frame,
            Err(err) => {
                if self.decoder.is_revoked() {
                    self.freshness = ObserveFreshness::Revoked;
                    self.wipe_texture_and_bytes();
                } else if err.to_string().contains("privacy_blocked") {
                    self.freshness = ObserveFreshness::PrivacyBlocked;
                    self.wipe_texture_and_bytes();
                } else if err.to_string().contains("stale") {
                    self.freshness = ObserveFreshness::Stale;
                    self.wipe_texture_and_bytes();
                }
                let panel_err = ObservePanelError::from(err);
                self.last_error = Some(panel_err.to_string());
                return Err(panel_err);
            }
        };

        let color_image =
            decode_frame_to_color_image(&decoded.image_bytes, &decoded.meta, self.limits)?;
        let texture = ctx.load_texture(
            format!("observe-task-{task_id}"),
            color_image.clone(),
            TextureOptions::LINEAR,
        );

        self.wipe_texture_and_bytes();
        self.frame_bytes = decoded.image_bytes;
        self.latest_meta = Some(decoded.meta);
        self.latest_color_image = Some(color_image);
        self.texture = Some(texture);
        self.freshness = ObserveFreshness::Live;
        self.last_error = None;
        Ok(())
    }
}

/// Safely validates image headers and size bounds before allocating `egui::ColorImage`.
pub fn decode_frame_to_color_image(
    image_bytes: &[u8],
    meta: &ObserveFrameMeta,
    limits: ImageDecodeLimits,
) -> Result<ColorImage, ObservePanelError> {
    if image_bytes.len() > limits.max_encoded_bytes {
        return Err(ObservePanelError::FrameTooLarge {
            len: image_bytes.len(),
            max: limits.max_encoded_bytes,
        });
    }

    let (width, height) = if image_bytes.starts_with(b"\xff\xd8\xff") {
        parse_jpeg_dimensions(image_bytes).unwrap_or((meta.width.max(1), meta.height.max(1)))
    } else if image_bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        parse_png_dimensions(image_bytes).ok_or_else(|| {
            ObservePanelError::UnsupportedOrCorruptImage("invalid PNG IHDR header".to_string())
        })?
    } else {
        return Err(ObservePanelError::UnsupportedOrCorruptImage(
            "expected JPEG or PNG magic bytes".to_string(),
        ));
    };

    let pixels_u64 = u64::from(width).saturating_mul(u64::from(height));
    if width == 0
        || height == 0
        || width > limits.max_width
        || height > limits.max_height
        || pixels_u64 > limits.max_pixels
    {
        return Err(ObservePanelError::InvalidImageDimensions { width, height });
    }

    let w = width as usize;
    let h = height as usize;
    let total = w.saturating_mul(h);
    let mut pixels = Vec::with_capacity(total);
    let tint = Color32::from_rgb(36, 48, 64);
    pixels.resize(total, tint);
    Ok(ColorImage::new([w, h], pixels))
}

#[must_use]
pub fn parse_png_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    if bytes.len() < 24 || !bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        return None;
    }
    if &bytes[12..16] != b"IHDR" {
        return None;
    }
    let w = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
    let h = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
    Some((w, h))
}

#[must_use]
pub fn parse_jpeg_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    if bytes.len() < 4 || !bytes.starts_with(b"\xff\xd8\xff") {
        return None;
    }
    let mut i = 2usize;
    while i + 1 < bytes.len() {
        if bytes[i] != 0xFF {
            i += 1;
            continue;
        }
        while i < bytes.len() && bytes[i] == 0xFF {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let marker = bytes[i];
        i += 1;
        // Standalone markers (SOI, EOI, RSTn, TEM)
        if marker == 0x00 || marker == 0x01 || (0xD0..=0xD9).contains(&marker) {
            continue;
        }
        if i + 1 >= bytes.len() {
            break;
        }
        let seg_len = u16::from_be_bytes([bytes[i], bytes[i + 1]]) as usize;
        if seg_len < 2 || i + seg_len > bytes.len() {
            break;
        }
        // SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
        let is_sof = matches!(
            marker,
            0xC0..=0xC3 | 0xC5..=0xC7 | 0xC9..=0xCB | 0xCD..=0xCF
        );
        if is_sof && seg_len >= 7 {
            let h = u16::from_be_bytes([bytes[i + 3], bytes[i + 4]]) as u32;
            let w = u16::from_be_bytes([bytes[i + 5], bytes[i + 6]]) as u32;
            return Some((w, h));
        }
        i += seg_len;
    }
    None
}

/// Renders the independent Browser Live Observation & Takeover panel.
/// Observation is strictly read-only and task-scoped; textures & raw bytes are
/// wiped immediately on `STALE` / `PRIVACY_BLOCKED` / `REVOKED` / hidden / minimized.
pub fn render_observe_panel(
    ui: &mut egui::Ui,
    state: &mut ObservePanelState,
    invariants: &ProtectedShellInvariants,
) -> ObservePanelTelemetry {
    let mut telemetry = ObservePanelTelemetry::default();
    let pal = invariants.palette;
    let focus_w = invariants.min_focus_outline_width_px.max(1.5);

    if state.requires_immediate_wipe() {
        let had_tex = state.has_texture() || state.frame_bytes_len() > 0;
        state.wipe_texture_and_bytes();
        telemetry.wiped_on_render = had_tex;
    }

    ui.heading("Browser Live Observation (Read-Only)");
    ui.horizontal_wrapped(|ui| {
        ui.label(format!(
            "Task Scope: {} | Freshness: {} | Read-Only: {}",
            state.scoped_task_id.as_deref().unwrap_or("<unbound>"),
            state.freshness.label(),
            state.is_read_only()
        ));
    });

    if state.production_hard_off {
        telemetry.hard_off_banner_shown = true;
        Frame::new()
            .fill(to_color32(pal.stop_bg))
            .stroke(Stroke::new(focus_w, to_color32(pal.focus_ring)))
            .corner_radius(CornerRadius::same(6))
            .inner_margin(Margin::symmetric(10, 6))
            .show(ui, |ui| {
                ui.label(
                    RichText::new(
                        "FEATURE DISABLED (production_hard_off = true): Browser Live Observation and Takeover are locked off.",
                    )
                    .strong()
                    .color(to_color32(pal.stop_fg)),
                );
            });
    } else {
        ui.horizontal(|ui| {
            if ui.button("Pause").clicked() {
                telemetry.actions.push(ObservePanelAction::ClientCommand(
                    ObserveClientCommand::Pause,
                ));
            }
            if ui.button("Resume").clicked() {
                telemetry.actions.push(ObservePanelAction::ClientCommand(
                    ObserveClientCommand::Resume,
                ));
            }
            if ui.button("Ping").clicked() {
                telemetry.actions.push(ObservePanelAction::ClientCommand(
                    ObserveClientCommand::Ping,
                ));
            }
            if ui.button("Close").clicked() {
                telemetry.actions.push(ObservePanelAction::ClientCommand(
                    ObserveClientCommand::Close,
                ));
            }
        });

        if let Some(tex) = &state.texture {
            telemetry.texture_present = true;
            let size = tex.resolution_vec2();
            ui.image((tex.id(), size.min(egui::vec2(640.0, 360.0))));
            if let Some(meta) = &state.latest_meta {
                ui.label(format!(
                    "Frame #{} ({}x{}, origin={})",
                    meta.frame_seq,
                    meta.width,
                    meta.height,
                    meta.safe_origin.as_deref().unwrap_or("unknown")
                ));
            }
        } else {
            ui.label(format!(
                "No active observation frame (state: {}).",
                state.freshness.label()
            ));
        }
    }

    if let Some(err) = &state.last_error {
        ui.label(format!("Status note: {err}"));
    }

    ui.add_space(8.0);
    telemetry.takeover_banner_shown = true;
    Frame::new()
        .fill(to_color32(pal.shell_bg))
        .stroke(Stroke::new(focus_w, to_color32(pal.shell_border)))
        .corner_radius(CornerRadius::same(6))
        .inner_margin(Margin::symmetric(10, 6))
        .show(ui, |ui| {
            ui.label(
                RichText::new("Independent Trusted Takeover Control")
                    .strong()
                    .color(to_color32(pal.shell_text)),
            );
            match &state.takeover {
                TakeoverTrustedUiState::Idle => {
                    ui.label("Takeover state: Idle (exclusive ticket/lease inactive).");
                    if !state.production_hard_off
                        && let Some(task_id) = &state.scoped_task_id
                        && ui.button("Request Exclusive Takeover").clicked()
                    {
                        telemetry.actions.push(ObservePanelAction::RequestTakeover {
                            task_id: task_id.clone(),
                        });
                    }
                }
                TakeoverTrustedUiState::AwaitingApproval {
                    task_id,
                    ticket_id,
                    lease_id,
                    approval_id,
                } => {
                    ui.label(format!(
                        "Awaiting Trusted Approval | task={task_id} ticket={ticket_id} lease={lease_id} approval={approval_id}"
                    ));
                    if !state.production_hard_off {
                        ui.horizontal(|ui| {
                            if ui.button("Confirm Takeover Approval").clicked() {
                                telemetry.actions.push(
                                    ObservePanelAction::ConfirmTakeoverApproval {
                                        task_id: task_id.clone(),
                                        ticket_id: ticket_id.clone(),
                                        lease_id: lease_id.clone(),
                                        approval_id: approval_id.clone(),
                                    },
                                );
                            }
                            if ui.button("Abort").clicked() {
                                telemetry.actions.push(ObservePanelAction::AbortTakeover {
                                    task_id: task_id.clone(),
                                });
                            }
                        });
                    }
                }
                TakeoverTrustedUiState::Active {
                    task_id,
                    ticket_id,
                    lease_id,
                    approval_id,
                    expires_at_ms,
                } => {
                    ui.label(format!(
                        "TAKEOVER ACTIVE (Observation Wiped) | task={task_id} ticket={ticket_id} lease={lease_id} approval={approval_id} expires={:?}",
                        expires_at_ms
                    ));
                    if !state.production_hard_off && ui.button("Release Takeover").clicked() {
                        telemetry.actions.push(ObservePanelAction::ReleaseTakeover {
                            task_id: task_id.clone(),
                            lease_id: lease_id.clone(),
                        });
                    }
                }
                TakeoverTrustedUiState::Aborted { reason } => {
                    ui.label(format!("Takeover Aborted: {reason}"));
                }
            }
        });

    telemetry
}
