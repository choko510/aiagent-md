use crate::ime_clipboard::{
    DesktopImeController, DroppedAttachmentInput, attach_accesskit_label, copy_to_clipboard,
    load_attachment_from_path,
};
use crate::virtualizer::MessageVirtualizer;
use client_core::{Action, AppState, ComposerPlacement, PrimarySection};
use client_render_egui::{RenderOutput, SurfaceRenderState, SurfaceRenderer, to_color32};
use client_theme::ThemeSnapshot;
use client_transport::MessageDto;
use client_ui_model::{
    ActionIntentV1, CanonicalUiSurfaceV1, ValidationResult, validate_surface_value,
};
use egui::{CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke, Vec2};
use serde_json::Value;
use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::path::PathBuf;

const DEFAULT_MODELS: &[&str] = &["gpt-4o", "claude-3-5-sonnet", "gemini-2.5-pro"];
const MAX_SURFACE_VALIDATION_CACHE_ENTRIES: usize = 64;

#[derive(Clone)]
pub enum ChatUiIntent {
    CoreAction(Action),
    SubmitDraft,
    LoadOlderMessages,
    UploadDroppedFiles(Vec<DroppedAttachmentInput>),
    BranchThread {
        channel_id: String,
        root_message_id: String,
        title: String,
    },
    LoginWithServerAndToken {
        server_url: String,
        token: String,
    },
    SurfaceIntentsCaptured(Vec<ActionIntentV1>),
}

impl std::fmt::Debug for ChatUiIntent {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::LoginWithServerAndToken { server_url, .. } => f
                .debug_struct("LoginWithServerAndToken")
                .field("server_url", server_url)
                .field("token", &"[REDACTED]")
                .finish(),
            Self::SubmitDraft => f.write_str("SubmitDraft"),
            Self::LoadOlderMessages => f.write_str("LoadOlderMessages"),
            Self::CoreAction(a) => f.debug_tuple("CoreAction").field(a).finish(),
            Self::UploadDroppedFiles(v) => {
                f.debug_tuple("UploadDroppedFiles").field(&v.len()).finish()
            }
            Self::BranchThread {
                channel_id,
                root_message_id,
                title,
            } => f
                .debug_struct("BranchThread")
                .field("channel_id", channel_id)
                .field("root_message_id", root_message_id)
                .field("title", title)
                .finish(),
            Self::SurfaceIntentsCaptured(v) => {
                f.debug_tuple("SurfaceIntentsCaptured").field(v).finish()
            }
        }
    }
}

#[derive(Clone, Default)]
pub struct ChatViewUiState {
    pub attachment_path_input: String,
    pub login_server_url: String,
    pub login_token: String,
    pub composer_has_focus: bool,
    /// Reusable scratch buffer for the in-chat search input to avoid per-frame clones.
    scratch_search: String,
    /// Reusable scratch buffer for the multiline composer to avoid per-frame clones.
    scratch_draft: String,
    /// Bounded cache of validated UI surfaces keyed by message ID + content fingerprint
    /// so 60fps frames skip redundant JSON schema validation & AST construction.
    surface_validation_cache: HashMap<String, (u64, ValidationResult<CanonicalUiSurfaceV1>)>,
}

impl std::fmt::Debug for ChatViewUiState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ChatViewUiState")
            .field("attachment_path_input", &self.attachment_path_input)
            .field("login_server_url", &self.login_server_url)
            .field(
                "login_token",
                &if self.login_token.is_empty() {
                    ""
                } else {
                    "[REDACTED]"
                },
            )
            .field("composer_has_focus", &self.composer_has_focus)
            .finish()
    }
}

/// Zero-allocation case-insensitive substring match for ASCII queries, falling back
/// to Unicode lowercase comparison only for non-ASCII search terms.
#[inline]
fn contains_case_insensitive(haystack: &str, needle_lower: &str) -> bool {
    if needle_lower.is_empty() {
        return false;
    }
    if needle_lower.is_ascii() {
        let nb = needle_lower.as_bytes();
        let hb = haystack.as_bytes();
        if nb.len() > hb.len() {
            return false;
        }
        return hb.windows(nb.len()).any(|w| w.eq_ignore_ascii_case(nb));
    }
    haystack.to_lowercase().contains(needle_lower)
}

/// Computes a fast structural fingerprint for a `serde_json::Value` without allocating.
fn hash_json_value(v: &Value, state: &mut DefaultHasher) {
    std::mem::discriminant(v).hash(state);
    match v {
        Value::Null => {}
        Value::Bool(b) => b.hash(state),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                0u8.hash(state);
                i.hash(state);
            } else if let Some(u) = n.as_u64() {
                1u8.hash(state);
                u.hash(state);
            } else if let Some(f) = n.as_f64() {
                2u8.hash(state);
                f.to_bits().hash(state);
            }
        }
        Value::String(s) => s.hash(state),
        Value::Array(arr) => {
            arr.len().hash(state);
            for item in arr {
                hash_json_value(item, state);
            }
        }
        Value::Object(map) => {
            map.len().hash(state);
            for (k, val) in map {
                k.hash(state);
                hash_json_value(val, state);
            }
        }
    }
}

fn surface_fingerprint(raw_surf: &Value) -> u64 {
    let mut hasher = DefaultHasher::new();
    hash_json_value(raw_surf, &mut hasher);
    hasher.finish()
}

fn get_or_validate_surface<'a>(
    cache: &'a mut HashMap<String, (u64, ValidationResult<CanonicalUiSurfaceV1>)>,
    message_id: &str,
    raw_surf: &Value,
) -> &'a ValidationResult<CanonicalUiSurfaceV1> {
    let fp = surface_fingerprint(raw_surf);
    let cache_hit = cache
        .get(message_id)
        .is_some_and(|(cached_fp, _)| *cached_fp == fp);
    if !cache_hit {
        if cache.len() >= MAX_SURFACE_VALIDATION_CACHE_ENTRIES && !cache.contains_key(message_id) {
            cache.clear();
        }
        let validated = validate_surface_value(raw_surf);
        cache.insert(message_id.to_owned(), (fp, validated));
    }
    &cache.get(message_id).expect("inserted above").1
}

#[derive(Debug, Clone, Default)]
pub struct ChatRenderTelemetry {
    pub visible_message_count: usize,
    pub rendered_surface_outputs: Vec<RenderOutput>,
    pub scroll_viewport_h: f32,
    pub scroll_content_w: f32,
    pub triggered_v2_actions: Vec<crate::shell::DesktopTriggeredSlotAction>,
}

#[allow(clippy::too_many_arguments)]
pub fn render_chat_center_panel(
    ui: &mut egui::Ui,
    core: &mut AppState,
    messages: &[MessageDto],
    virtualizer: &mut MessageVirtualizer,
    surface_state: &mut SurfaceRenderState,
    theme: &ThemeSnapshot,
    ime: &DesktopImeController,
    ui_state: &mut ChatViewUiState,
    program_scroll_y: &mut Option<f32>,
    is_live_mode: bool,
    now_ms: u64,
    status_notice: &mut String,
    platform_v2_shell: &mut crate::shell::DesktopPlatformV2ShellState,
) -> (ChatRenderTelemetry, Vec<ChatUiIntent>) {
    let mut telemetry = ChatRenderTelemetry::default();
    let mut intents = Vec::new();
    let pal = &theme.palette;

    let is_centered_home = is_live_mode
        && core.navigation.section == PrimarySection::Home
        && core.navigation.composer_placement == ComposerPlacement::Centered;

    if is_centered_home {
        // 1-topic-1-chat: Centered Home composer before first send
        let avail_h = ui.available_height();
        ui.add_space((avail_h * 0.22).max(24.0));
        ui.vertical_centered(|ui| {
            ui.label(
                RichText::new("What would you like to work on?")
                    .size(22.0)
                    .strong()
                    .color(to_color32(pal.text)),
            );
            ui.add_space(6.0);
            ui.label(
                RichText::new("Start a new 1-topic-1-chat or drop files below.")
                    .size(13.0)
                    .color(to_color32(pal.muted)),
            );
            ui.add_space(16.0);
            let max_w = ui.available_width().min(720.0);
            ui.allocate_ui(Vec2::new(max_w, 180.0), |ui| {
                render_composer_box(
                    ui,
                    core,
                    theme,
                    ime,
                    ui_state,
                    is_live_mode,
                    now_ms,
                    &mut intents,
                    status_notice,
                );
            });
        });
        return (telemetry, intents);
    }

    // In-chat search bar & channel header
    ui.horizontal(|ui| {
        if ui_state.scratch_search != core.chat.management.search_query {
            ui_state.scratch_search.clear();
            ui_state
                .scratch_search
                .push_str(&core.chat.management.search_query);
        }
        let search_resp = ui.add(
            egui::TextEdit::singleline(&mut ui_state.scratch_search)
                .hint_text("Search messages...")
                .desired_width(200.0),
        );
        attach_accesskit_label(
            &search_resp,
            egui::Role::TextInput,
            true,
            "Search messages in channel",
        );
        if search_resp.changed() {
            intents.push(ChatUiIntent::CoreAction(Action::SetChatSearchQuery {
                query: ui_state.scratch_search.clone(),
            }));
        }
        if !core.chat.management.search_query.trim().is_empty() {
            ui.label(
                RichText::new(format!(
                    "{} matches",
                    core.chat.management.search_matches.len()
                ))
                .size(11.5)
                .color(to_color32(pal.info)),
            );
        }
        if let Some(tid) = &core.chat.thread_id {
            ui.label(
                RichText::new(format!("Thread: {tid}"))
                    .size(11.5)
                    .strong()
                    .color(to_color32(pal.accent)),
            );
        }
    });
    ui.add_space(4.0);

    // Keyset "Load older messages" control when has_more_before is true
    if core.chat.cursor.has_more_before {
        ui.horizontal(|ui| {
            let load_btn = ui.add_enabled(
                !core.chat.cursor.loading_before,
                egui::Button::new("Load older messages"),
            );
            if load_btn.clicked() {
                intents.push(ChatUiIntent::LoadOlderMessages);
            }
        });
        ui.add_space(4.0);
    }

    // Reserve height for bottom composer
    let composer_reserve = if is_live_mode { 132.0 } else { 48.0 };
    let content_w = ui.available_width().max(240.0);
    let viewport_h = (ui.available_height() - composer_reserve).max(160.0);
    telemetry.scroll_content_w = content_w;
    telemetry.scroll_viewport_h = viewport_h;

    virtualizer.sync_messages(messages, content_w);
    let total_h = virtualizer.total_height();

    let mut scroll = ScrollArea::vertical()
        .id_salt("desktop_msg_scroll")
        .max_height(viewport_h)
        .auto_shrink([false, false]);
    if let Some(y) = program_scroll_y.take() {
        scroll = scroll.vertical_scroll_offset(y);
    }

    let mut rendered_count = 0usize;
    let mut measured_updates: Vec<(usize, f32)> = Vec::new();
    let search_q_raw = core.chat.management.search_query.trim();
    let search_q_lower = if search_q_raw.is_empty() {
        String::new()
    } else {
        search_q_raw.to_lowercase()
    };

    let color_surface = to_color32(pal.surface);
    let color_accent = to_color32(pal.accent);
    let color_border = to_color32(pal.border);
    let color_text = to_color32(pal.text);
    let color_elevated = to_color32(pal.elevated);
    let card_radius = CornerRadius::same(theme.radii.card as u8);
    let base_font_size = theme.typography.base_font_size_px as f32;

    scroll.show_viewport(ui, |ui, viewport| {
        ui.set_min_width(content_w);
        ui.set_min_height(total_h.max(viewport.height()));

        let range = virtualizer.visible_range(viewport.min.y, viewport.height(), 3);
        rendered_count = range.len();
        measured_updates.reserve(rendered_count);

        if range.start < messages.len() {
            let top_pad = virtualizer.item_top(range.start);
            if top_pad > 0.0 {
                ui.add_space(top_pad);
            }

            for idx in range.clone() {
                let msg = &messages[idx];
                let is_pinned = core.chat.management.pinned_message_ids.contains(&msg.id);
                let is_match = !search_q_lower.is_empty()
                    && contains_case_insensitive(&msg.content, &search_q_lower);
                let border_color = if is_match { color_accent } else { color_border };

                let card_resp = Frame::new()
                    .fill(color_surface)
                    .stroke(Stroke::new(if is_match { 1.5 } else { 1.0 }, border_color))
                    .corner_radius(card_radius)
                    .inner_margin(Margin::same(10))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            let pin_badge = if is_pinned { "📌 " } else { "" };
                            ui.label(
                                RichText::new(format!("{pin_badge}{} ({})", msg.role, msg.id))
                                    .size(11.5)
                                    .strong()
                                    .color(color_accent),
                            );
                            if ui.small_button("Copy").clicked() {
                                copy_to_clipboard(ui.ctx(), &msg.content);
                                *status_notice = "Copied message to clipboard".to_string();
                            }
                            if is_live_mode {
                                if ui
                                    .small_button(if is_pinned { "Unpin" } else { "Pin" })
                                    .clicked()
                                {
                                    intents.push(ChatUiIntent::CoreAction(
                                        Action::TogglePinMessage {
                                            message_id: msg.id.clone(),
                                        },
                                    ));
                                }
                                if ui.small_button("Thread").clicked() {
                                    intents.push(ChatUiIntent::BranchThread {
                                        channel_id: msg.channel_id.clone(),
                                        root_message_id: msg.id.clone(),
                                        title: msg.content.chars().take(32).collect(),
                                    });
                                }
                                if ui.small_button("Del").clicked() {
                                    intents.push(ChatUiIntent::CoreAction(
                                        Action::DeleteMessage {
                                            message_id: msg.id.clone(),
                                        },
                                    ));
                                }
                            }
                        });

                        ui.add(
                            egui::Label::new(
                                RichText::new(&msg.content)
                                    .size(base_font_size)
                                    .color(color_text),
                            )
                            .selectable(true),
                        );

                        if let Some(raw_surf) = &msg.ui_surface {
                            ui.add_space(6.0);
                            let val = get_or_validate_surface(
                                &mut ui_state.surface_validation_cache,
                                &msg.id,
                                raw_surf,
                            );
                            let out = SurfaceRenderer::render_or_fallback(
                                ui,
                                val,
                                Some("Surface fallback"),
                                theme,
                                surface_state,
                            );
                            if !out.emitted_intents.is_empty() {
                                intents.push(ChatUiIntent::SurfaceIntentsCaptured(
                                    out.emitted_intents.clone(),
                                ));
                                *status_notice =
                                    "Read-only preview: surface action intent captured locally (no server write)"
                                        .to_string();
                            }
                            telemetry.rendered_surface_outputs.push(out);
                        }

                        // R11-03: Per-message contextual slots (`chat.message.actions` & `chat.message.footer`)
                        let active_chat_id = core
                            .chat
                            .channel_id
                            .as_deref()
                            .unwrap_or(msg.channel_id.as_str());
                        let msg_ctx = crate::shell::DesktopMessageSlotContext {
                            session_epoch: core.session.scope.session_epoch,
                            chat_id: active_chat_id,
                            channel_id: msg.channel_id.as_str(),
                            message_id: msg.id.as_str(),
                            message_role: msg.role.as_str(),
                            message_text: msg.content.as_str(),
                        };
                        let msg_v2_actions = crate::shell::render_desktop_message_slots(
                            ui,
                            platform_v2_shell,
                            &msg_ctx,
                            now_ms,
                        );
                        telemetry.triggered_v2_actions.extend(msg_v2_actions);
                    });
                let h = card_resp.response.rect.height();
                measured_updates.push((idx, h));
                ui.add_space(virtualizer.item_spacing);
            }

            let last_bottom = if let Some(last_idx) = range.end.checked_sub(1) {
                virtualizer.item_top(last_idx)
                    + virtualizer.item_height(last_idx)
                    + virtualizer.item_spacing
            } else {
                0.0
            };
            let bottom_pad = (total_h - last_bottom).max(0.0);
            if bottom_pad > 0.0 {
                ui.add_space(bottom_pad);
            }
        }

        // Active streaming delta buffers
        for stream in core.chat.active_streams.values() {
            Frame::new()
                .fill(color_elevated)
                .stroke(Stroke::new(1.0, color_accent))
                .corner_radius(card_radius)
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new(format!("assistant [{}]", stream.state))
                            .size(11.5)
                            .strong()
                            .color(color_accent),
                    );
                    ui.label(
                        RichText::new(&stream.accumulated_text)
                            .size(base_font_size)
                            .color(color_text),
                    );
                });
            ui.add_space(6.0);
        }
    });

    for (idx, h) in measured_updates {
        virtualizer.record_measured_height(idx, h, content_w);
    }
    telemetry.visible_message_count = rendered_count;

    // Bottom composer
    ui.add_space(4.0);
    render_composer_box(
        ui,
        core,
        theme,
        ime,
        ui_state,
        is_live_mode,
        now_ms,
        &mut intents,
        status_notice,
    );

    (telemetry, intents)
}

#[allow(clippy::too_many_arguments)]
fn render_composer_box(
    ui: &mut egui::Ui,
    core: &mut AppState,
    theme: &ThemeSnapshot,
    ime: &DesktopImeController,
    ui_state: &mut ChatViewUiState,
    is_live_mode: bool,
    now_ms: u64,
    intents: &mut Vec<ChatUiIntent>,
    status_notice: &mut String,
) {
    let pal = &theme.palette;

    if !is_live_mode {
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
                    if ui
                        .add_enabled(
                            false,
                            egui::Button::new(RichText::new("Send (Web Only)").size(11.5))
                                .min_size(Vec2::new(96.0, 24.0)),
                        )
                        .clicked()
                    {}
                });
            });
        return;
    }

    Frame::new()
        .fill(to_color32(pal.elevated))
        .stroke(Stroke::new(1.0, to_color32(pal.border)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(8))
        .show(ui, |ui| {
            if !core.session.is_authenticated() {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("Sign in:")
                            .strong()
                            .size(12.0)
                            .color(to_color32(pal.text)),
                    );
                    ui.add(
                        egui::TextEdit::singleline(&mut ui_state.login_server_url)
                            .hint_text("http://127.0.0.1:8080")
                            .desired_width(190.0),
                    );
                    ui.add(
                        egui::TextEdit::singleline(&mut ui_state.login_token)
                            .password(true)
                            .hint_text("Bearer / Login token")
                            .desired_width(180.0),
                    );
                    if ui.button("Login").clicked()
                        && !ui_state.login_server_url.trim().is_empty()
                        && !ui_state.login_token.trim().is_empty()
                    {
                        intents.push(ChatUiIntent::LoginWithServerAndToken {
                            server_url: ui_state.login_server_url.trim().to_string(),
                            token: ui_state.login_token.trim().to_string(),
                        });
                    }
                });
                ui.add_space(4.0);
            }

            // Attachment chips
            if !core.chat.attachments.is_empty() {
                ui.horizontal_wrapped(|ui| {
                    let mut remove_id = None;
                    for att in &core.chat.attachments {
                        ui.label(
                            RichText::new(format!("📎 {} ({:?})", att.file_name, att.status))
                                .size(11.5)
                                .color(to_color32(pal.info)),
                        );
                        if ui.small_button("×").clicked() {
                            remove_id = Some(att.local_id.clone());
                        }
                    }
                    if let Some(id) = remove_id {
                        intents.push(ChatUiIntent::CoreAction(Action::RemoveAttachmentDraft {
                            local_id: id,
                        }));
                    }
                });
            }

            // Model selector + Attachment path picker
            ui.horizontal(|ui| {
                let selected_label = core
                    .chat
                    .selected_model
                    .as_deref()
                    .unwrap_or("default-model");
                egui::ComboBox::from_id_salt("desktop_model_selector")
                    .selected_text(selected_label)
                    .show_ui(ui, |ui| {
                        if core.chat.available_models.is_empty() {
                            for &m in DEFAULT_MODELS {
                                let is_sel = core.chat.selected_model.as_deref() == Some(m);
                                if ui.selectable_label(is_sel, m).clicked() {
                                    intents.push(ChatUiIntent::CoreAction(Action::SelectModel {
                                        model: m.to_owned(),
                                    }));
                                }
                            }
                        } else {
                            for m in &core.chat.available_models {
                                let is_sel =
                                    core.chat.selected_model.as_deref() == Some(m.as_str());
                                if ui.selectable_label(is_sel, m).clicked() {
                                    intents.push(ChatUiIntent::CoreAction(Action::SelectModel {
                                        model: m.clone(),
                                    }));
                                }
                            }
                        }
                    });

                ui.add(
                    egui::TextEdit::singleline(&mut ui_state.attachment_path_input)
                        .hint_text("Attach file path (or drop file)...")
                        .desired_width(210.0),
                );
                let attach_btn = ui.small_button("Attach");
                attach_accesskit_label(&attach_btn, egui::Role::Button, true, "Attach file");
                if attach_btn.clicked() && !ui_state.attachment_path_input.trim().is_empty() {
                    let path = PathBuf::from(ui_state.attachment_path_input.trim());
                    match load_attachment_from_path(&path) {
                        Ok(loaded) => {
                            intents.push(ChatUiIntent::UploadDroppedFiles(vec![loaded]));
                            ui_state.attachment_path_input.clear();
                        }
                        Err(err) => {
                            *status_notice = err;
                        }
                    }
                }

                if !ime.active_preedit.is_empty() {
                    ui.label(
                        RichText::new(format!("IME: {}", ime.active_preedit))
                            .size(11.0)
                            .color(to_color32(pal.warning)),
                    );
                }
            });

            ui.add_space(4.0);
            // Multiline IME-safe composer
            ui.horizontal(|ui| {
                if ui_state.scratch_draft != core.chat.draft_text {
                    ui_state.scratch_draft.clear();
                    ui_state.scratch_draft.push_str(&core.chat.draft_text);
                }
                let edit = egui::TextEdit::multiline(&mut ui_state.scratch_draft)
                    .hint_text("Message AI (Enter to send, Shift+Enter for newline)...")
                    .desired_rows(2)
                    .desired_width((ui.available_width() - 96.0).max(160.0));
                let edit_resp = ui.add(edit);
                ui_state.composer_has_focus = edit_resp.has_focus();
                attach_accesskit_label(&edit_resp, egui::Role::TextInput, true, "Message Composer");
                if edit_resp.changed() {
                    intents.push(ChatUiIntent::CoreAction(Action::UpdateDraft {
                        text: ui_state.scratch_draft.clone(),
                    }));
                }

                let enter_pressed =
                    edit_resp.has_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
                let modifiers = ui.input(|i| i.modifiers);
                if ime.should_submit_on_enter(enter_pressed, &modifiers, now_ms)
                    && core.chat.can_submit_draft(now_ms)
                {
                    intents.push(ChatUiIntent::SubmitDraft);
                }

                let can_send = core.session.is_authenticated()
                    && (!core.chat.draft_text.trim().is_empty()
                        || !core.chat.attachments.is_empty());
                let send_btn = ui.add_enabled(
                    can_send,
                    egui::Button::new("Send").min_size(Vec2::new(76.0, 36.0)),
                );
                attach_accesskit_label(&send_btn, egui::Role::Button, can_send, "Send Message");
                if send_btn.clicked() {
                    intents.push(ChatUiIntent::SubmitDraft);
                }
            });
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn case_insensitive_match_handles_ascii_and_unicode() {
        assert!(contains_case_insensitive("Hello World", "world"));
        assert!(contains_case_insensitive("Rust/WASM Client", "wasm"));
        assert!(!contains_case_insensitive("short", "longer_needle"));
        assert!(!contains_case_insensitive("anything", ""));
        assert!(contains_case_insensitive("日本語テスト ABC", "テスト abc"));
    }

    #[test]
    fn surface_validation_cache_hits_and_invalidates_on_change() {
        let mut cache = HashMap::new();
        let surf_a = serde_json::json!({"invalid": 1});
        let surf_b = serde_json::json!({"invalid": 2});

        let r1 = get_or_validate_surface(&mut cache, "msg-1", &surf_a).valid;
        assert_eq!(cache.len(), 1);
        let fp1 = cache["msg-1"].0;

        let r2 = get_or_validate_surface(&mut cache, "msg-1", &surf_a).valid;
        assert_eq!(r1, r2);
        assert_eq!(cache["msg-1"].0, fp1);

        let _ = get_or_validate_surface(&mut cache, "msg-1", &surf_b);
        assert_ne!(cache["msg-1"].0, fp1);
    }
}
