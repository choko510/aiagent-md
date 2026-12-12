use crate::ime_clipboard::attach_accesskit_label;
use client_core::{Action, AppState, PrimarySection, RightPanel};
use client_render_egui::to_color32;
use client_theme::ThemeSnapshot;
use client_transport::{ActivityResponseDto, StudioStateDto};
use egui::{CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke};
use std::fmt::Write as _;

#[derive(Debug, Clone)]
pub enum NavUiIntent {
    CoreAction(Action),
    SwitchCenterToMessages,
    SwitchCenterToDevice,
    SwitchCenterToSurfacePreview,
    ToggleRightPanelVisibility(bool),
    RequestThemeSwitch(String),
    CreateSpace {
        name: String,
    },
    CreateChannel {
        space_id: String,
        name: String,
    },
    UpdateChat {
        chat_id: String,
        title: Option<String>,
        pinned: Option<bool>,
        archived: Option<bool>,
    },
    DeleteChat {
        chat_id: String,
    },
    UpdateSpace {
        space_id: String,
        name: Option<String>,
        pinned: Option<bool>,
        archived: Option<bool>,
    },
    DeleteSpace {
        space_id: String,
    },
    UpdateChannel {
        space_id: String,
        channel_id: String,
        pinned: Option<bool>,
        archived: Option<bool>,
    },
    DeleteChannel {
        space_id: String,
        channel_id: String,
    },
    LoadThreads {
        channel_id: String,
    },
    CreateThread {
        channel_id: String,
        title: String,
        root_message_id: Option<String>,
    },
    SelectThread {
        thread_id: Option<String>,
    },
    LoadNotes {
        scope_kind: String,
        scope_id: String,
    },
    CreateNote {
        scope_kind: String,
        scope_id: String,
        title: String,
        body: String,
    },
}

#[derive(Debug, Clone, Default)]
pub struct NavigationUiDrafts {
    pub new_space_name: String,
    pub new_channel_name: String,
    pub new_thread_title: String,
    pub new_note_title: String,
    pub new_note_body: String,
    pub rename_chat_id: Option<String>,
    pub rename_chat_draft: String,
    pub show_archived: bool,
}

#[allow(clippy::too_many_arguments)]
pub fn render_left_navigation_sidebar(
    ui: &mut egui::Ui,
    core: &mut AppState,
    theme: &ThemeSnapshot,
    safe_start_label: &str,
    is_surface_preview: bool,
    show_right_panel: &mut bool,
    drafts: &mut NavigationUiDrafts,
    now_ms: u64,
    is_live_mode: bool,
) -> Vec<NavUiIntent> {
    let mut intents = Vec::new();
    let pal = &theme.palette;

    ui.label(
        RichText::new(if is_live_mode {
            "Spaces V8"
        } else {
            "Spaces V8 (Read-Only)"
        })
        .strong()
        .size(15.0)
        .color(to_color32(pal.text)),
    );
    ui.add_space(6.0);

    // Home (1-topic-1-chat) & History 200ms Hover Trigger
    ui.horizontal(|ui| {
        let home_selected = core.navigation.section == PrimarySection::Home && !is_surface_preview;
        let home_btn = ui.selectable_label(home_selected, "🏠 Home");
        attach_accesskit_label(&home_btn, egui::Role::Button, true, "Home New Chat");
        if home_btn.clicked() {
            intents.push(NavUiIntent::SwitchCenterToMessages);
            intents.push(NavUiIntent::CoreAction(Action::OpenHome));
        }

        let hist_btn = ui.selectable_label(core.navigation.history_overlay.is_open, "🕘 History");
        attach_accesskit_label(
            &hist_btn,
            egui::Role::Button,
            true,
            "Toggle Chat History Overlay",
        );
        if hist_btn.hovered() {
            if core.navigation.history_overlay.hover_started_ms.is_none()
                && !core.navigation.history_overlay.is_open
            {
                intents.push(NavUiIntent::CoreAction(Action::HistoryHoverStart {
                    now_ms,
                }));
            } else {
                intents.push(NavUiIntent::CoreAction(Action::HistoryHoverTick { now_ms }));
            }
            if !core.navigation.history_overlay.is_open {
                let remaining_ms =
                    core.navigation
                        .history_overlay
                        .hover_started_ms
                        .map_or(50, |started| {
                            200u64
                                .saturating_sub(now_ms.saturating_sub(started))
                                .max(16)
                        });
                ui.ctx()
                    .request_repaint_after(std::time::Duration::from_millis(remaining_ms));
            }
        } else if core.navigation.history_overlay.hover_started_ms.is_some() {
            intents.push(NavUiIntent::CoreAction(Action::HistoryHoverCancel));
        }
        if hist_btn.clicked() {
            intents.push(NavUiIntent::CoreAction(Action::HistoryTapToggle));
        }
    });

    ui.horizontal(|ui| {
        let msg_btn = ui.selectable_label(!is_surface_preview, "Messages");
        if msg_btn.clicked() {
            intents.push(NavUiIntent::SwitchCenterToMessages);
        }
        let dev_btn = ui.selectable_label(false, "💻 Device");
        attach_accesskit_label(&dev_btn, egui::Role::Button, true, "Open Device Panel");
        if dev_btn.clicked() {
            intents.push(NavUiIntent::SwitchCenterToDevice);
        }
        let ir_btn = ui.selectable_label(is_surface_preview, "IR Surface");
        if ir_btn.clicked() {
            intents.push(NavUiIntent::SwitchCenterToSurfacePreview);
        }
    });
    if ui.checkbox(show_right_panel, "Activity & Studio").changed() {
        intents.push(NavUiIntent::ToggleRightPanelVisibility(*show_right_panel));
    }
    ui.separator();

    ScrollArea::vertical()
        .id_salt("nav_sidebar_scroll")
        .max_height(ui.available_height() - 95.0)
        .show(ui, |ui| {
            // Single reusable scratch buffer for sidebar row labels & AccessKit names.
            let mut label_buf = String::with_capacity(64);

            ui.label(
                RichText::new("Personal Chats")
                    .size(12.0)
                    .strong()
                    .color(to_color32(pal.muted)),
            );
            for chat in &core.navigation.personal_chats {
                if chat.archived && !drafts.show_archived {
                    continue;
                }
                let selected = matches!(
                    &core.navigation.section,
                    PrimarySection::PersonalChat { chat_id, .. } if chat_id == &chat.chat_id
                );
                label_buf.clear();
                label_buf.push_str(if chat.pinned { "📌 " } else { "💬 " });
                label_buf.push_str(&chat.title);
                let resp = ui.selectable_label(selected, label_buf.as_str());
                label_buf.clear();
                label_buf.push_str("Chat ");
                label_buf.push_str(&chat.title);
                attach_accesskit_label(&resp, egui::Role::ListItem, true, &label_buf);
                if resp.clicked() {
                    intents.push(NavUiIntent::SwitchCenterToMessages);
                    intents.push(NavUiIntent::CoreAction(Action::SelectPersonalChat {
                        chat_id: chat.chat_id.clone(),
                        channel_id: chat.channel_id.clone(),
                    }));
                }
            }

            ui.add_space(8.0);
            ui.label(
                RichText::new("Spaces & Channels")
                    .size(12.0)
                    .strong()
                    .color(to_color32(pal.muted)),
            );
            for sp in &core.navigation.spaces {
                if sp.archived && !drafts.show_archived {
                    continue;
                }
                let selected = matches!(
                    &core.navigation.section,
                    PrimarySection::Space { space_id, .. } if space_id == &sp.space_id
                );
                label_buf.clear();
                label_buf.push_str(if sp.pinned { "📌 " } else { "📁 " });
                label_buf.push_str(&sp.name);
                let resp = ui.selectable_label(selected, label_buf.as_str());
                label_buf.clear();
                label_buf.push_str("Space ");
                label_buf.push_str(&sp.name);
                attach_accesskit_label(&resp, egui::Role::ListItem, true, &label_buf);
                if resp.clicked() {
                    intents.push(NavUiIntent::SwitchCenterToMessages);
                    intents.push(NavUiIntent::CoreAction(Action::SelectSpace {
                        space_id: sp.space_id.clone(),
                    }));
                }
            }

            if is_live_mode {
                ui.horizontal(|ui| {
                    ui.add(
                        egui::TextEdit::singleline(&mut drafts.new_space_name)
                            .hint_text("New space...")
                            .desired_width(135.0),
                    );
                    if ui.small_button("+ Space").clicked()
                        && !drafts.new_space_name.trim().is_empty()
                    {
                        intents.push(NavUiIntent::CreateSpace {
                            name: drafts.new_space_name.trim().to_string(),
                        });
                        drafts.new_space_name.clear();
                    }
                });
            }

            // Discord-style channel list for the active space
            let active_space_id: Option<&str> = match &core.navigation.section {
                PrimarySection::Space { space_id, .. } => Some(space_id.as_str()),
                _ => core.navigation.spaces.first().map(|s| s.space_id.as_str()),
            };
            if let Some(space_id) = active_space_id {
                ui.add_space(6.0);
                ui.label(
                    RichText::new("Channels")
                        .size(11.5)
                        .strong()
                        .color(to_color32(pal.muted)),
                );
                if let Some(channels) = core.navigation.channels_by_space.get(space_id) {
                    for ch in channels {
                        if ch.archived && !drafts.show_archived {
                            continue;
                        }
                        let selected =
                            core.chat.channel_id.as_deref() == Some(ch.channel_id.as_str());
                        label_buf.clear();
                        if ch.pinned {
                            label_buf.push_str("📌 ");
                        }
                        label_buf.push_str("# ");
                        label_buf.push_str(&ch.name);
                        if ch.unread_count > 0 {
                            let _ = write!(label_buf, " ({})", ch.unread_count);
                        }
                        let resp = ui.selectable_label(selected, label_buf.as_str());
                        label_buf.clear();
                        label_buf.push_str("Channel ");
                        label_buf.push_str(&ch.name);
                        attach_accesskit_label(&resp, egui::Role::ListItem, true, &label_buf);
                        if resp.clicked() {
                            intents.push(NavUiIntent::SwitchCenterToMessages);
                            intents.push(NavUiIntent::CoreAction(Action::SelectChannel {
                                space_id: space_id.to_string(),
                                channel_id: ch.channel_id.clone(),
                            }));
                        }
                    }
                }
                if is_live_mode {
                    ui.horizontal(|ui| {
                        ui.add(
                            egui::TextEdit::singleline(&mut drafts.new_channel_name)
                                .hint_text("New channel...")
                                .desired_width(130.0),
                        );
                        if ui.small_button("+ Ch").clicked()
                            && !drafts.new_channel_name.trim().is_empty()
                        {
                            intents.push(NavUiIntent::CreateChannel {
                                space_id: space_id.to_string(),
                                name: drafts.new_channel_name.trim().to_string(),
                            });
                            drafts.new_channel_name.clear();
                        }
                    });
                }
            }
        });

    ui.separator();
    ui.label(
        RichText::new(format!(
            "Theme Safe-Start: {} ({safe_start_label})",
            theme.id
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
                intents.push(NavUiIntent::RequestThemeSwitch(id.to_string()));
            }
        }
    });

    intents
}

pub fn render_history_overlay(
    ctx: &egui::Context,
    core: &mut AppState,
    theme: &ThemeSnapshot,
    drafts: &mut NavigationUiDrafts,
    is_live_mode: bool,
) -> Vec<NavUiIntent> {
    let mut intents = Vec::new();
    if !core.navigation.history_overlay.is_open {
        return intents;
    }

    let pal = &theme.palette;
    egui::Window::new("History & Management")
        .collapsible(false)
        .resizable(true)
        .default_width(380.0)
        .default_height(420.0)
        .frame(
            Frame::new()
                .fill(to_color32(pal.elevated))
                .stroke(Stroke::new(1.5, to_color32(pal.border)))
                .corner_radius(CornerRadius::same(10))
                .inner_margin(Margin::same(12)),
        )
        .show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut core.navigation.history_overlay.search_query)
                        .hint_text("Search chats & spaces...")
                        .desired_width(220.0),
                );
                ui.checkbox(&mut drafts.show_archived, "Archived");
                if ui.button("Close").clicked() {
                    intents.push(NavUiIntent::CoreAction(Action::CloseHistoryOverlay));
                }
            });
            ui.separator();

            let q = core
                .navigation
                .history_overlay
                .search_query
                .trim()
                .to_lowercase();

            ScrollArea::vertical().max_height(320.0).show(ui, |ui| {
                ui.label(
                    RichText::new("Chats")
                        .strong()
                        .size(12.5)
                        .color(to_color32(pal.muted)),
                );
                for chat in &core.navigation.personal_chats {
                    if chat.archived && !drafts.show_archived {
                        continue;
                    }
                    if !q.is_empty() && !chat.title.to_lowercase().contains(&q) {
                        continue;
                    }
                    ui.horizontal(|ui| {
                        if drafts.rename_chat_id.as_deref() == Some(chat.chat_id.as_str()) {
                            ui.add(
                                egui::TextEdit::singleline(&mut drafts.rename_chat_draft)
                                    .desired_width(140.0),
                            );
                            if ui.small_button("Save").clicked() {
                                intents.push(NavUiIntent::UpdateChat {
                                    chat_id: chat.chat_id.clone(),
                                    title: Some(drafts.rename_chat_draft.trim().to_string()),
                                    pinned: None,
                                    archived: None,
                                });
                                drafts.rename_chat_id = None;
                            }
                        } else if ui
                            .selectable_label(false, format!("💬 {}", chat.title))
                            .clicked()
                        {
                            intents.push(NavUiIntent::SwitchCenterToMessages);
                            intents.push(NavUiIntent::CoreAction(Action::SelectPersonalChat {
                                chat_id: chat.chat_id.clone(),
                                channel_id: chat.channel_id.clone(),
                            }));
                        }

                        if is_live_mode {
                            let pin_lbl = if chat.pinned { "Unpin" } else { "Pin" };
                            if ui.small_button(pin_lbl).clicked() {
                                intents.push(NavUiIntent::UpdateChat {
                                    chat_id: chat.chat_id.clone(),
                                    title: None,
                                    pinned: Some(!chat.pinned),
                                    archived: None,
                                });
                            }
                            if ui.small_button("Rename").clicked() {
                                drafts.rename_chat_id = Some(chat.chat_id.clone());
                                drafts.rename_chat_draft = chat.title.clone();
                            }
                            let arch_lbl = if chat.archived { "Restore" } else { "Archive" };
                            if ui.small_button(arch_lbl).clicked() {
                                intents.push(NavUiIntent::UpdateChat {
                                    chat_id: chat.chat_id.clone(),
                                    title: None,
                                    pinned: None,
                                    archived: Some(!chat.archived),
                                });
                            }
                            if ui.small_button("Del").clicked() {
                                intents.push(NavUiIntent::DeleteChat {
                                    chat_id: chat.chat_id.clone(),
                                });
                            }
                        }
                    });
                }

                ui.add_space(8.0);
                ui.label(
                    RichText::new("Spaces")
                        .strong()
                        .size(12.5)
                        .color(to_color32(pal.muted)),
                );
                for sp in &core.navigation.spaces {
                    if sp.archived && !drafts.show_archived {
                        continue;
                    }
                    if !q.is_empty() && !sp.name.to_lowercase().contains(&q) {
                        continue;
                    }
                    ui.horizontal(|ui| {
                        if ui
                            .selectable_label(false, format!("📁 {}", sp.name))
                            .clicked()
                        {
                            intents.push(NavUiIntent::SwitchCenterToMessages);
                            intents.push(NavUiIntent::CoreAction(Action::SelectSpace {
                                space_id: sp.space_id.clone(),
                            }));
                        }
                        if is_live_mode {
                            let pin_lbl = if sp.pinned { "Unpin" } else { "Pin" };
                            if ui.small_button(pin_lbl).clicked() {
                                intents.push(NavUiIntent::UpdateSpace {
                                    space_id: sp.space_id.clone(),
                                    name: None,
                                    pinned: Some(!sp.pinned),
                                    archived: None,
                                });
                            }
                            let arch_lbl = if sp.archived { "Restore" } else { "Archive" };
                            if ui.small_button(arch_lbl).clicked() {
                                intents.push(NavUiIntent::UpdateSpace {
                                    space_id: sp.space_id.clone(),
                                    name: None,
                                    pinned: None,
                                    archived: Some(!sp.archived),
                                });
                            }
                            if ui.small_button("Del").clicked() {
                                intents.push(NavUiIntent::DeleteSpace {
                                    space_id: sp.space_id.clone(),
                                });
                            }
                        }
                    });
                }
            });
        });

    intents
}

#[allow(clippy::too_many_arguments)]
pub fn render_right_contextual_panel(
    ui: &mut egui::Ui,
    core: &mut AppState,
    theme: &ThemeSnapshot,
    activity: &ActivityResponseDto,
    studio: &StudioStateDto,
    quarantined_count: usize,
    drafts: &mut NavigationUiDrafts,
    is_live_mode: bool,
) -> Vec<NavUiIntent> {
    let mut intents = Vec::new();
    let pal = &theme.palette;

    ui.horizontal(|ui| {
        if ui
            .selectable_label(
                matches!(
                    core.navigation.right_panel,
                    RightPanel::RunsApprovals | RightPanel::Closed
                ),
                "Activity",
            )
            .clicked()
        {
            intents.push(NavUiIntent::CoreAction(Action::OpenRightPanel {
                panel: RightPanel::RunsApprovals,
            }));
        }
        if ui
            .selectable_label(
                matches!(core.navigation.right_panel, RightPanel::Thread { .. }),
                "Threads",
            )
            .clicked()
        {
            if let Some(ch_id) = core.chat.channel_id.clone() {
                intents.push(NavUiIntent::LoadThreads { channel_id: ch_id });
            }
            intents.push(NavUiIntent::CoreAction(Action::OpenRightPanel {
                panel: RightPanel::Thread {
                    thread_id: core.chat.thread_id.clone().unwrap_or_default(),
                },
            }));
        }
        if ui
            .selectable_label(
                matches!(core.navigation.right_panel, RightPanel::Notes { .. }),
                "Notes",
            )
            .clicked()
        {
            let scope_id = core
                .chat
                .channel_id
                .clone()
                .unwrap_or_else(|| "global".to_string());
            intents.push(NavUiIntent::LoadNotes {
                scope_kind: "channel".to_string(),
                scope_id: scope_id.clone(),
            });
            intents.push(NavUiIntent::CoreAction(Action::OpenRightPanel {
                panel: RightPanel::Notes {
                    scope_kind: "channel".to_string(),
                    scope_id,
                },
            }));
        }
    });
    ui.separator();

    match &core.navigation.right_panel {
        RightPanel::Thread { .. } => {
            ui.label(
                RichText::new("Channel Threads")
                    .strong()
                    .size(14.0)
                    .color(to_color32(pal.text)),
            );
            if core.chat.thread_id.is_some() && ui.small_button("← Back to main channel").clicked()
            {
                intents.push(NavUiIntent::SelectThread { thread_id: None });
            }
            if let Some(ch_id) = core.chat.channel_id.clone() {
                if let Some(threads) = core.navigation.threads_by_channel.get(&ch_id) {
                    for th in threads {
                        let active = core.chat.thread_id.as_deref() == Some(th.thread_id.as_str());
                        if ui
                            .selectable_label(
                                active,
                                format!("🧵 {} ({})", th.title, th.reply_count),
                            )
                            .clicked()
                        {
                            intents.push(NavUiIntent::SelectThread {
                                thread_id: Some(th.thread_id.clone()),
                            });
                        }
                    }
                }
                if is_live_mode {
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        ui.add(
                            egui::TextEdit::singleline(&mut drafts.new_thread_title)
                                .hint_text("Thread title...")
                                .desired_width(160.0),
                        );
                        if ui.small_button("+ Thread").clicked()
                            && !drafts.new_thread_title.trim().is_empty()
                        {
                            intents.push(NavUiIntent::CreateThread {
                                channel_id: ch_id,
                                title: drafts.new_thread_title.trim().to_string(),
                                root_message_id: None,
                            });
                            drafts.new_thread_title.clear();
                        }
                    });
                }
            } else {
                ui.label(
                    RichText::new("Select a channel to view or create threads.")
                        .size(12.0)
                        .color(to_color32(pal.muted)),
                );
            }
        }
        RightPanel::Notes {
            scope_kind,
            scope_id,
        } => {
            ui.label(
                RichText::new("Channel Notes")
                    .strong()
                    .size(14.0)
                    .color(to_color32(pal.text)),
            );
            ScrollArea::vertical().max_height(260.0).show(ui, |ui| {
                for note in &core.navigation.notes {
                    Frame::new()
                        .fill(to_color32(pal.elevated))
                        .stroke(Stroke::new(1.0, to_color32(pal.border)))
                        .corner_radius(CornerRadius::same(6))
                        .inner_margin(Margin::same(8))
                        .show(ui, |ui| {
                            ui.label(
                                RichText::new(&note.title)
                                    .strong()
                                    .color(to_color32(pal.text)),
                            );
                            ui.label(
                                RichText::new(&note.content)
                                    .size(12.0)
                                    .color(to_color32(pal.muted)),
                            );
                        });
                    ui.add_space(4.0);
                }
            });
            if is_live_mode {
                ui.separator();
                ui.add(
                    egui::TextEdit::singleline(&mut drafts.new_note_title)
                        .hint_text("Note title...")
                        .desired_width(240.0),
                );
                ui.add(
                    egui::TextEdit::multiline(&mut drafts.new_note_body)
                        .hint_text("Note content...")
                        .desired_rows(3)
                        .desired_width(240.0),
                );
                if ui.button("Save Note").clicked() && !drafts.new_note_title.trim().is_empty() {
                    intents.push(NavUiIntent::CreateNote {
                        scope_kind: scope_kind.clone(),
                        scope_id: scope_id.clone(),
                        title: drafts.new_note_title.trim().to_string(),
                        body: drafts.new_note_body.trim().to_string(),
                    });
                    drafts.new_note_title.clear();
                    drafts.new_note_body.clear();
                }
            }
        }
        _ => {
            ui.label(
                RichText::new("Activity Projection (Read-Only)")
                    .strong()
                    .size(14.0)
                    .color(to_color32(pal.text)),
            );
            let bc = &activity.badge_counts;
            ui.label(
                RichText::new(format!(
                    "Approvals: {} | Running: {} | Watches: {}",
                    bc.pending_approvals, bc.running_runs, bc.active_watches
                ))
                .size(12.0)
                .color(to_color32(pal.info)),
            );
            ui.add_space(4.0);
            for item in activity.items.iter().take(10) {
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
                    studio.revocation_epoch, studio.policy.wasm_enabled
                ))
                .size(11.5)
                .color(to_color32(pal.muted)),
            );
            ui.label(
                RichText::new(format!("Quarantined themes: {quarantined_count}"))
                    .size(11.5)
                    .color(to_color32(pal.warning)),
            );
        }
    }

    intents
}
