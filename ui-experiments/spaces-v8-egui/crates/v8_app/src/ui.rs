use crate::theme::to_c32;
use eframe::egui::{
    self, Align, Color32, CornerRadius, FontFamily, Frame, Key, Layout, Margin, Pos2, Rect,
    RichText, ScrollArea, Sense, Stroke, TextEdit, Vec2,
};
use std::time::Instant;
use v8_core::fixture::generate_messages;
use v8_core::flyout::HomeFlyoutMachine;
use v8_core::markdown::{MdBlock, parse_markdown_blocks};
use v8_core::model::{
    ActivityFilter, AppState, AuthorRole, ChatMessage, MODELS, NoteItem, RightTab, RunStatus,
    SpaceIcon, SpaceItem, ThreadItem, simple_msg,
};
use v8_core::tokens::{
    CHANNEL_LIST_WIDTH, FLYOUT_WIDTH, HEADER_HEIGHT, PERSONAL_FEED_MAX_WIDTH, RAIL_WIDTH,
    RIGHT_PANEL_WIDTH, SPACE_FEED_MAX_WIDTH, ThemeTokens,
};
use v8_core::virtualizer::MessageVirtualizer;

#[derive(Debug, Clone)]
pub enum DialogKind {
    CreateSpace,
    CreateChannel,
    CreateThread { source_msg_id: Option<String> },
    CreateNote,
    RenameChat { chat_id: String },
    DeleteChat { chat_id: String, name: String },
    ApprovalConfirm { run_id: String, is_approve: bool },
    ArtifactPreview { artifact_id: String },
    Settings,
}

pub struct UiOverlays {
    pub dialog: Option<DialogKind>,
    pub dialog_input: String,
    pub dialog_body: String,
    pub flyout_search: String,
    pub toast: Option<(String, Instant)>,
    pub composer_text: String,
    pub thread_composer_text: String,
    pub scroll_to_bottom_requested: bool,
    pub program_scroll_y: Option<f32>,
    pub last_viewport_h: f32,
    pub last_content_w: f32,
    pub last_scroll_y: f32,
    pub last_visible_count: usize,
    pub home_rect: Option<Rect>,
    pub flyout_rect: Option<Rect>,
}

impl Default for UiOverlays {
    fn default() -> Self {
        Self {
            dialog: None,
            dialog_input: String::new(),
            dialog_body: String::new(),
            flyout_search: String::new(),
            toast: None,
            composer_text: String::new(),
            thread_composer_text: String::new(),
            scroll_to_bottom_requested: false,
            program_scroll_y: None,
            last_viewport_h: 600.0,
            last_content_w: 800.0,
            last_scroll_y: 0.0,
            last_visible_count: 0,
            home_rect: None,
            flyout_rect: None,
        }
    }
}

impl UiOverlays {
    pub fn show_toast(&mut self, msg: impl Into<String>) {
        self.toast = Some((msg.into(), Instant::now()));
    }
}

pub fn render_rail(
    ui: &mut egui::Ui,
    state: &mut AppState,
    flyout: &mut HomeFlyoutMachine,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
    now: Instant,
) {
    let ctx = ui.ctx().clone();
    egui::Panel::left("v8_rail")
        .exact_size(RAIL_WIDTH)
        .resizable(false)
        .frame(
            Frame::new()
                .fill(to_c32(t.rail))
                .inner_margin(Margin::symmetric(0, 14)),
        )
        .show(ui, |ui| {
            ui.with_layout(Layout::top_down(Align::Center), |ui| {
                ui.spacing_mut().item_spacing = Vec2::new(0.0, 10.0);

                // Home button
                let is_home = state.active_space == "home" && !state.activity_open;
                let home_resp = rail_space_button(
                    ui,
                    "ホーム",
                    "H",
                    is_home,
                    false,
                    0,
                    t,
                    true,
                );
                overlays.home_rect = Some(home_resp.rect);

                if home_resp.hovered() {
                    flyout.on_home_hover_enter(now);
                } else if flyout.home_hovered {
                    flyout.on_home_hover_leave(now);
                }

                if home_resp.clicked() {
                    stash_draft(state, overlays);
                    if state.active_space != "home" {
                        flyout.close();
                        state.select_space("home");
                        restore_draft(state, overlays);
                        overlays.scroll_to_bottom_requested = true;
                    } else {
                        flyout.on_home_click();
                    }
                }

                // Activity button (always below Home, before separator, matching spaces-v8.html)
                let pending_all = state.pending_count(None);
                let act_resp = rail_space_button(
                    ui,
                    "アクティビティ",
                    "ACT",
                    state.activity_open,
                    false,
                    pending_all,
                    t,
                    false,
                );
                if act_resp.clicked() {
                    flyout.close();
                    state.activity_open = !state.activity_open;
                }

                // Separator (32px)
                let (sep_rect, _) = ui.allocate_exact_size(Vec2::new(32.0, 2.0), Sense::hover());
                ui.painter()
                    .hline(sep_rect.x_range(), sep_rect.center().y, Stroke::new(1.0, to_c32(t.line)));

                // Space buttons (excluding home)
                let space_ids: Vec<(String, String, SpaceIcon, usize)> = state
                    .spaces
                    .iter()
                    .filter(|s| s.id != "home")
                    .map(|s| {
                        (
                            s.id.clone(),
                            s.name.clone(),
                            s.icon,
                            state.pending_count(Some(&s.id)),
                        )
                    })
                    .collect();

                for (sid, sname, sicon, pending) in space_ids {
                    let glyph = match sicon {
                        SpaceIcon::Code => "</>",
                        SpaceIcon::Plane => "旅",
                        _ => sname.chars().next().map(|_| "S").unwrap_or("S"),
                    };
                    let active = state.active_space == sid && !state.activity_open;
                    let is_travel = sid == "trip";
                    let resp = rail_space_button(
                        ui,
                        &sname,
                        glyph,
                        active,
                        is_travel,
                        pending,
                        t,
                        false,
                    );
                    if resp.clicked() {
                        flyout.close();
                        stash_draft(state, overlays);
                        state.select_space(&sid);
                        restore_draft(state, overlays);
                        overlays.scroll_to_bottom_requested = true;
                    }
                }

                // Add Space button
                let (add_rect, add_resp) =
                    ui.allocate_exact_size(Vec2::splat(48.0), Sense::click());
                let stroke = Stroke::new(1.0, to_c32(t.muted));
                ui.painter().rect(
                    add_rect,
                    CornerRadius::same(16),
                    Color32::TRANSPARENT,
                    stroke,
                    egui::StrokeKind::Inside,
                );
                ui.painter().text(
                    add_rect.center(),
                    egui::Align2::CENTER_CENTER,
                    "+",
                    egui::FontId::proportional(20.0),
                    to_c32(t.green),
                );
                if add_resp.on_hover_text("スペースを作成").clicked() {
                    overlays.dialog = Some(DialogKind::CreateSpace);
                    overlays.dialog_input.clear();
                    overlays.dialog_body.clear();
                }

                // Push footer controls to bottom
                let avail_h = ui.available_height();
                if avail_h > 96.0 {
                    ui.add_space(avail_h - 96.0);
                }

                // Theme toggle
                let theme_label = if state.light { "☀" } else { "☾" };
                let theme_btn = ui.add_sized(
                    Vec2::splat(34.0),
                    egui::Button::new(RichText::new(theme_label).size(16.0).color(to_c32(t.muted)))
                        .fill(Color32::TRANSPARENT)
                        .stroke(Stroke::NONE),
                );
                if theme_btn.on_hover_text("テーマ切替 (Dark / Light)").clicked() {
                    state.light = !state.light;
                    crate::theme::apply_v8_visuals(&ctx, state.light);
                }

                // Profile / Settings button with online dot
                let (prof_rect, prof_resp) =
                    ui.allocate_exact_size(Vec2::splat(36.0), Sense::click());
                ui.painter()
                    .circle_filled(prof_rect.center(), 18.0, to_c32(t.profile_bg));
                ui.painter().text(
                    prof_rect.center(),
                    egui::Align2::CENTER_CENTER,
                    "E",
                    egui::FontId::proportional(14.0),
                    Color32::WHITE,
                );
                let dot_center = prof_rect.right_bottom() - Vec2::new(5.0, 5.0);
                ui.painter()
                    .circle_filled(dot_center, 5.5, to_c32(t.rail));
                ui.painter()
                    .circle_filled(dot_center, 4.0, to_c32(t.green));
                if prof_resp.on_hover_text("設定").clicked() {
                    overlays.dialog = Some(DialogKind::Settings);
                }
            });
        });
}

#[allow(clippy::too_many_arguments)]
fn rail_space_button(
    ui: &mut egui::Ui,
    tooltip: &str,
    label: &str,
    active: bool,
    is_travel: bool,
    badge: usize,
    t: ThemeTokens,
    is_home: bool,
) -> egui::Response {
    let (rect, resp) = ui.allocate_exact_size(Vec2::splat(48.0), Sense::click());
    let hovered = resp.hovered();

    let bg = if active || hovered {
        if is_travel {
            to_c32(t.travel_active)
        } else {
            to_c32(t.solid)
        }
    } else if is_travel {
        to_c32(t.travel_bg)
    } else {
        to_c32(t.raised)
    };

    let fg = if active || hovered {
        Color32::WHITE
    } else if is_travel {
        to_c32(t.travel_fg)
    } else if is_home {
        to_c32(t.accent)
    } else {
        to_c32(t.muted)
    };

    let rounding = if active || hovered { 12 } else { 18 };
    ui.painter().rect_filled(rect, CornerRadius::same(rounding), bg);

    if active {
        let bar_rect = Rect::from_min_size(
            Pos2::new(rect.left() - 14.0, rect.center().y - 17.0),
            Vec2::new(4.0, 34.0),
        );
        ui.painter()
            .rect_filled(bar_rect, CornerRadius::same(2), to_c32(t.accent));
    }

    ui.painter().text(
        rect.center(),
        egui::Align2::CENTER_CENTER,
        label,
        egui::FontId::proportional(14.0),
        fg,
    );

    if badge > 0 {
        let b_center = Pos2::new(rect.right() - 4.0, rect.bottom() - 4.0);
        ui.painter().circle_filled(b_center, 10.0, to_c32(t.rail));
        ui.painter().circle_filled(b_center, 8.0, to_c32(t.notif_bg));
        ui.painter().text(
            b_center,
            egui::Align2::CENTER_CENTER,
            badge.to_string(),
            egui::FontId::proportional(10.0),
            to_c32(t.notif_fg),
        );
    }

    resp.on_hover_text(tooltip)
}

pub fn render_channel_column(
    ui: &mut egui::Ui,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
) {
    if state.active_space == "home" || state.activity_open {
        return;
    }

    egui::Panel::left("v8_channels")
        .exact_size(CHANNEL_LIST_WIDTH)
        .resizable(false)
        .frame(
            Frame::new()
                .fill(to_c32(t.side))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .inner_margin(Margin::ZERO),
        )
        .show(ui, |ui| {
            let sp = state.current_space().clone();

            // Header (66px)
            Frame::new()
                .inner_margin(Margin::symmetric(15, 0))
                .show(ui, |ui| {
                    ui.set_min_height(HEADER_HEIGHT);
                    ui.with_layout(Layout::left_to_right(Align::Center), |ui| {
                        ui.label(
                            RichText::new(&sp.name)
                                .size(14.0)
                                .strong()
                                .color(to_c32(t.fg)),
                        );
                    });
                });
            ui.separator();

            ScrollArea::vertical().show(ui, |ui| {
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    ui.add_space(12.0);
                    ui.label(
                        RichText::new("テキストチャンネル")
                            .size(11.0)
                            .strong()
                            .color(to_c32(t.muted)),
                    );
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        ui.add_space(8.0);
                        if ui
                            .small_button(RichText::new("＋").color(to_c32(t.muted)))
                            .on_hover_text("チャンネルを追加")
                            .clicked()
                        {
                            overlays.dialog = Some(DialogKind::CreateChannel);
                            overlays.dialog_input.clear();
                        }
                    });
                });

                ui.add_space(4.0);
                let mut clicked_channel: Option<String> = None;

                let mut items = vec![("main".to_string(), "メインチャット".to_string())];
                for ch in &sp.channels {
                    items.push((ch.id.clone(), ch.name.clone()));
                }

                for (cid, cname) in items {
                    let selected = state.active_channel == cid;
                    let fill = if selected {
                        to_c32(t.selected)
                    } else {
                        Color32::TRANSPARENT
                    };
                    let fg = if selected {
                        to_c32(t.fg)
                    } else {
                        to_c32(t.muted)
                    };
                    ui.horizontal(|ui| {
                        ui.add_space(8.0);
                        let btn = egui::Button::new(
                            RichText::new(format!("#  {cname}")).size(13.0).color(fg),
                        )
                        .fill(fill)
                        .stroke(Stroke::NONE)
                        .min_size(Vec2::new(CHANNEL_LIST_WIDTH - 16.0, 34.0));
                        if ui.add(btn).clicked() {
                            clicked_channel = Some(cid);
                        }
                    });
                }

                if let Some(cid) = clicked_channel {
                    stash_draft(state, overlays);
                    state.select_channel(&cid);
                    restore_draft(state, overlays);
                    overlays.scroll_to_bottom_requested = true;
                }

                ui.add_space(12.0);
                ui.horizontal(|ui| {
                    ui.add_space(12.0);
                    ui.label(
                        RichText::new("スペース資料")
                            .size(11.0)
                            .strong()
                            .color(to_c32(t.muted)),
                    );
                });
                ui.horizontal(|ui| {
                    ui.add_space(8.0);
                    let btn = egui::Button::new(
                        RichText::new(format!("共有メモ ({})", sp.notes.len()))
                            .size(13.0)
                            .color(to_c32(t.muted)),
                    )
                    .fill(Color32::TRANSPARENT)
                    .stroke(Stroke::NONE)
                    .min_size(Vec2::new(CHANNEL_LIST_WIDTH - 16.0, 34.0));
                    if ui.add(btn).clicked() {
                        state.active_thread = None;
                        state.panel_open = true;
                        state.active_tab = RightTab::Notes;
                    }
                });
            });
        });
}

pub fn render_right_panel(
    ui: &mut egui::Ui,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
) {
    if !state.panel_open || state.activity_open {
        return;
    }

    egui::Panel::right("v8_right_panel")
        .exact_size(RIGHT_PANEL_WIDTH)
        .resizable(false)
        .frame(
            Frame::new()
                .fill(to_c32(t.side))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .inner_margin(Margin::ZERO),
        )
        .show(ui, |ui| {
            // Top bar (66px)
            Frame::new()
                .inner_margin(Margin::symmetric(14, 0))
                .show(ui, |ui| {
                    ui.set_min_height(HEADER_HEIGHT);
                    ui.horizontal(|ui| {
                        if state.active_thread.is_some() {
                            if ui.small_button("←").clicked() {
                                state.active_thread = None;
                            }
                            ui.label(
                                RichText::new("スレッド")
                                    .size(13.0)
                                    .strong()
                                    .color(to_c32(t.fg)),
                            );
                        } else {
                            ui.label(
                                RichText::new("ワークスペース")
                                    .size(13.0)
                                    .strong()
                                    .color(to_c32(t.fg)),
                            );
                        }
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if ui.small_button("✕").clicked() {
                                state.panel_open = false;
                            }
                        });
                    });
                });
            ui.separator();

            if let Some(tid) = state.active_thread.clone() {
                render_thread_detail(ui, state, overlays, &tid, t);
                return;
            }

            // 4-tab bar
            ui.add_space(4.0);
            ui.horizontal(|ui| {
                ui.add_space(8.0);
                let thread_count = state
                    .current_space()
                    .threads
                    .iter()
                    .filter(|th| th.channel_id == state.active_channel)
                    .count();
                let note_count = state.current_space().notes.len();
                let tabs = [
                    (RightTab::Threads, format!("スレッド {thread_count}")),
                    (RightTab::Notes, format!("メモ {note_count}")),
                    (RightTab::Artifacts, "成果物".into()),
                    (RightTab::Runs, "実行".into()),
                ];
                for (tab, label) in tabs {
                    let active = state.active_tab == tab;
                    let color = if active {
                        to_c32(t.accent)
                    } else {
                        to_c32(t.muted)
                    };
                    if ui
                        .selectable_label(active, RichText::new(label).size(12.0).color(color))
                        .clicked()
                    {
                        state.active_tab = tab;
                    }
                }
            });
            ui.separator();

            ScrollArea::vertical().show(ui, |ui| {
                Frame::new()
                    .inner_margin(Margin::symmetric(13, 12))
                    .show(ui, |ui| match state.active_tab {
                        RightTab::Threads => {
                            ui.horizontal(|ui| {
                                ui.label(
                                    RichText::new("関連する話題")
                                        .size(11.0)
                                        .strong()
                                        .color(to_c32(t.muted)),
                                );
                                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                    if ui.small_button("＋").clicked() {
                                        overlays.dialog = Some(DialogKind::CreateThread {
                                            source_msg_id: None,
                                        });
                                        overlays.dialog_input.clear();
                                    }
                                });
                            });
                            let threads: Vec<ThreadItem> = state
                                .current_space()
                                .threads
                                .iter()
                                .filter(|th| th.channel_id == state.active_channel)
                                .cloned()
                                .collect();
                            if threads.is_empty() {
                                ui.label(
                                    RichText::new("まだスレッドはありません。")
                                        .size(12.0)
                                        .color(to_c32(t.muted)),
                                );
                            }
                            for th in threads {
                                let card = Frame::new()
                                    .fill(to_c32(t.raised))
                                    .stroke(Stroke::new(1.0, to_c32(t.line)))
                                    .corner_radius(CornerRadius::same(8))
                                    .inner_margin(Margin::same(10));
                                card.show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    if ui
                                        .button(
                                            RichText::new(format!(
                                                "⑂ {} ({}件)",
                                                th.name,
                                                th.messages.len()
                                            ))
                                            .color(to_c32(t.fg)),
                                        )
                                        .clicked()
                                    {
                                        state.active_thread = Some(th.id);
                                    }
                                });
                                ui.add_space(4.0);
                            }
                        }
                        RightTab::Notes => {
                            ui.horizontal(|ui| {
                                ui.label(
                                    RichText::new("共有メモ")
                                        .size(11.0)
                                        .strong()
                                        .color(to_c32(t.muted)),
                                );
                                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                    if ui.small_button("＋").clicked() {
                                        overlays.dialog = Some(DialogKind::CreateNote);
                                        overlays.dialog_input.clear();
                                        overlays.dialog_body.clear();
                                    }
                                });
                            });
                            let notes = state.current_space().notes.clone();
                            let mut delete_idx: Option<usize> = None;
                            if notes.is_empty() {
                                ui.label(
                                    RichText::new("まだメモはありません。")
                                        .size(12.0)
                                        .color(to_c32(t.muted)),
                                );
                            }
                            for (i, n) in notes.iter().enumerate() {
                                Frame::new()
                                    .fill(to_c32(t.raised))
                                    .stroke(Stroke::new(1.0, to_c32(t.line)))
                                    .corner_radius(CornerRadius::same(8))
                                    .inner_margin(Margin::same(10))
                                    .show(ui, |ui| {
                                        ui.set_width(ui.available_width());
                                        ui.horizontal(|ui| {
                                            ui.label(
                                                RichText::new(&n.title)
                                                    .strong()
                                                    .size(12.0)
                                                    .color(to_c32(t.fg)),
                                            );
                                            ui.with_layout(
                                                Layout::right_to_left(Align::Center),
                                                |ui| {
                                                    if ui.small_button("×").clicked() {
                                                        delete_idx = Some(i);
                                                    }
                                                },
                                            );
                                        });
                                        ui.add(
                                            egui::Label::new(
                                                RichText::new(&n.text).size(12.0).color(to_c32(t.fg)),
                                            )
                                            .selectable(true),
                                        );
                                        ui.label(
                                            RichText::new(&n.source)
                                                .size(10.0)
                                                .color(to_c32(t.muted)),
                                        );
                                    });
                                ui.add_space(6.0);
                            }
                            if let Some(idx) = delete_idx {
                                state.current_space_mut().notes.remove(idx);
                            }
                            if ui.button("＋ メモを追加").clicked() {
                                overlays.dialog = Some(DialogKind::CreateNote);
                                overlays.dialog_input.clear();
                                overlays.dialog_body.clear();
                            }
                        }
                        RightTab::Artifacts => {
                            ui.label(
                                RichText::new("この会話の成果物")
                                    .size(11.0)
                                    .strong()
                                    .color(to_c32(t.muted)),
                            );
                            ui.add_space(6.0);
                            let arts: Vec<_> = state
                                .artifacts
                                .iter()
                                .filter(|a| {
                                    if state.active_space == "home" {
                                        a.chat == state.active_channel
                                    } else {
                                        a.space == state.active_space
                                    }
                                })
                                .cloned()
                                .collect();
                            if arts.is_empty() {
                                ui.label(
                                    RichText::new("成果物はまだありません。")
                                        .size(12.0)
                                        .color(to_c32(t.muted)),
                                );
                            }
                            for art in arts {
                                if ui
                                    .button(
                                        RichText::new(format!(
                                            "📄 {}\n{} · {}",
                                            art.name, art.kind, art.size_label
                                        ))
                                        .size(12.0)
                                        .color(to_c32(t.fg)),
                                    )
                                    .clicked()
                                {
                                    overlays.dialog = Some(DialogKind::ArtifactPreview {
                                        artifact_id: art.id,
                                    });
                                }
                                ui.add_space(4.0);
                            }
                        }
                        RightTab::Runs => {
                            ui.label(
                                RichText::new("MOCK_PROJECTION · ローカルモック実行")
                                    .size(10.0)
                                    .color(to_c32(t.wait)),
                            );
                            ui.add_space(6.0);
                            let scoped: Vec<_> = state
                                .runs
                                .iter()
                                .filter(|r| {
                                    if state.active_space == "home" {
                                        r.chat == state.active_channel
                                    } else {
                                        r.space == state.active_space
                                    }
                                })
                                .cloned()
                                .collect();
                            if scoped.is_empty() {
                                ui.label(
                                    RichText::new("実行中の作業はありません。")
                                        .size(12.0)
                                        .color(to_c32(t.muted)),
                                );
                            }
                            for r in scoped {
                                render_run_card(ui, &r, state, overlays, t);
                                ui.add_space(6.0);
                            }
                        }
                    });
            });
        });
}

fn render_thread_detail(
    ui: &mut egui::Ui,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    tid: &str,
    t: ThemeTokens,
) {
    let Some(thread) = state
        .current_space()
        .threads
        .iter()
        .find(|x| x.id == tid)
        .cloned()
    else {
        state.active_thread = None;
        return;
    };

    Frame::new().inner_margin(Margin::same(12)).show(ui, |ui| {
        ui.label(RichText::new(&thread.name).strong().size(14.0).color(to_c32(t.fg)));
        ui.label(
            RichText::new(format!("分岐元：{}", thread.origin))
                .size(11.0)
                .color(to_c32(t.muted)),
        );
    });
    ui.separator();

    ScrollArea::vertical()
        .max_height(ui.available_height() - 90.0)
        .show(ui, |ui| {
            Frame::new().inner_margin(Margin::same(12)).show(ui, |ui| {
                for m in &thread.messages {
                    ui.label(
                        RichText::new(format!(
                            "{} ({})",
                            if m.who == AuthorRole::Ai {
                                "aiagent"
                            } else {
                                "あなた"
                            },
                            m.time
                        ))
                        .size(11.0)
                        .strong()
                        .color(to_c32(t.muted)),
                    );
                    ui.add(
                        egui::Label::new(RichText::new(&m.text).size(12.0).color(to_c32(t.fg)))
                            .selectable(true),
                    );
                    ui.add_space(8.0);
                }
            });
        });

    ui.separator();
    Frame::new().inner_margin(Margin::same(10)).show(ui, |ui| {
        let resp = ui.add(
            TextEdit::multiline(&mut overlays.thread_composer_text)
                .desired_rows(2)
                .desired_width(ui.available_width())
                .hint_text("スレッドに返信…"),
        );
        let ime_active = is_ime_composing(ui);
        let enter_send = resp.has_focus()
            && !ime_active
            && ui.input(|i| i.key_pressed(Key::Enter) && !i.modifiers.shift);
        if ui.button("返信").clicked() || enter_send {
            let txt = overlays.thread_composer_text.trim().to_string();
            if !txt.is_empty() {
                overlays.thread_composer_text.clear();
                let u_id = state.next_uid("tm");
                let a_id = state.next_uid("tm");
                if let Some(th) = state
                    .current_space_mut()
                    .threads
                    .iter_mut()
                    .find(|x| x.id == tid)
                {
                    th.messages
                        .push(simple_msg(&u_id, AuthorRole::You, &txt, "now", None));
                    th.messages.push(simple_msg(
                        &a_id,
                        AuthorRole::Ai,
                        "（モック応答）スレッドに返信を記録しました。",
                        "now",
                        None,
                    ));
                }
            }
        }
    });
}

fn render_run_card(
    ui: &mut egui::Ui,
    r: &v8_core::model::RunProjection,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
) {
    Frame::new()
        .fill(to_c32(t.raised))
        .stroke(Stroke::new(1.0, to_c32(t.line)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::same(12))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.horizontal(|ui| {
                ui.label(RichText::new(&r.title).strong().size(13.0).color(to_c32(t.fg)));
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    ui.label(
                        RichText::new("MOCK_PROJECTION")
                            .size(9.0)
                            .color(to_c32(t.wait)),
                    );
                });
            });
            let dot_color = match r.status {
                RunStatus::Approval => to_c32(t.wait),
                RunStatus::Done => to_c32(t.done),
                RunStatus::Stopped | RunStatus::Rejected => to_c32(t.danger),
                _ => to_c32(t.green),
            };
            ui.horizontal(|ui| {
                let (d_rect, _) = ui.allocate_exact_size(Vec2::splat(8.0), Sense::hover());
                ui.painter().circle_filled(d_rect.center(), 3.5, dot_color);
                ui.label(
                    RichText::new(r.status.label_ja())
                        .size(11.0)
                        .color(to_c32(t.muted)),
                );
            });
            ui.label(RichText::new(&r.detail).size(11.0).color(to_c32(t.muted)));
            if r.status == RunStatus::Running {
                ui.add_space(4.0);
                let prog = (r.progress as f32 / 100.0).clamp(0.0, 1.0);
                let bar = egui::ProgressBar::new(prog).desired_height(4.0);
                ui.add(bar);
            }
            ui.add_space(6.0);
            ui.horizontal(|ui| {
                if ui.small_button("会話を開く").clicked() {
                    state.activity_open = false;
                    state.select_space(&r.space);
                    state.panel_open = true;
                    state.active_tab = RightTab::Runs;
                }
                if r.status == RunStatus::Approval {
                    let btn = egui::Button::new(
                        RichText::new("内容を確認").size(11.0).color(Color32::WHITE),
                    )
                    .fill(to_c32(t.solid));
                    if ui.add(btn).clicked() {
                        overlays.dialog = Some(DialogKind::ApprovalConfirm {
                            run_id: r.id.clone(),
                            is_approve: true,
                        });
                    }
                } else if matches!(r.status, RunStatus::Running | RunStatus::Watch)
                    && ui.small_button("停止").clicked()
                {
                    overlays.dialog = Some(DialogKind::ApprovalConfirm {
                        run_id: r.id.clone(),
                        is_approve: false,
                    });
                }
            });
        });
}

#[allow(clippy::too_many_arguments)]
pub fn render_main_area(
    root_ui: &mut egui::Ui,
    state: &mut AppState,
    virt: &mut MessageVirtualizer,
    overlays: &mut UiOverlays,
    stream_running: bool,
    queue_len: usize,
    on_toggle_stream: &mut dyn FnMut(),
    on_load_fixture: &mut dyn FnMut(usize),
    t: ThemeTokens,
) {
    let ctx = root_ui.ctx().clone();
    egui::CentralPanel::default()
        .frame(Frame::new().fill(to_c32(t.bg)).inner_margin(Margin::ZERO))
        .show(root_ui, |ui| {
            if state.activity_open {
                render_activity_overlay(ui, state, overlays, t);
                return;
            }

            // Header (66px)
            Frame::new()
                .fill(to_c32(t.bg))
                .inner_margin(Margin::symmetric(20, 0))
                .show(ui, |ui| {
                    ui.set_min_height(HEADER_HEIGHT);
                    ui.horizontal_centered(|ui| {
                        let glyph = if state.active_space == "home" {
                            "H"
                        } else {
                            "#"
                        };
                        Frame::new()
                            .fill(to_c32(t.raised))
                            .corner_radius(CornerRadius::same(10))
                            .inner_margin(Margin::symmetric(10, 6))
                            .show(ui, |ui| {
                                ui.label(
                                    RichText::new(glyph).strong().color(to_c32(t.accent)),
                                );
                            });
                        ui.add_space(6.0);
                        ui.vertical(|ui| {
                            ui.label(
                                RichText::new(state.current_channel_name())
                                    .size(15.0)
                                    .strong()
                                    .color(to_c32(t.fg)),
                            );
                            let sub = if state.active_space == "home" {
                                "個別チャット".to_string()
                            } else {
                                format!(
                                    "{} · {}",
                                    state.current_space().name,
                                    state.current_channel_desc()
                                )
                            };
                            ui.label(RichText::new(sub).size(11.0).color(to_c32(t.muted)));
                        });

                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            let panel_btn = egui::Button::new(
                                RichText::new(if state.panel_open {
                                    "パネル閉"
                                } else {
                                    "ワークスペース"
                                })
                                .size(11.0)
                                .color(if state.panel_open {
                                    Color32::WHITE
                                } else {
                                    to_c32(t.muted)
                                }),
                            )
                            .fill(if state.panel_open {
                                to_c32(t.solid)
                            } else {
                                to_c32(t.raised)
                            });
                            if ui.add(panel_btn).clicked() {
                                state.panel_open = !state.panel_open;
                            }

                            if ui.small_button("共有メモ").clicked() {
                                state.active_thread = None;
                                state.panel_open = true;
                                state.active_tab = RightTab::Notes;
                            }

                            // PoC bench/fixture quick toggles
                            let stream_lbl = if stream_running {
                                format!("■ Stream停止 (q:{queue_len}/32)")
                            } else {
                                "▶ Stream 50/s".into()
                            };
                            if ui.small_button(stream_lbl).clicked() {
                                on_toggle_stream();
                            }
                            if ui.small_button("10k件").clicked() {
                                on_load_fixture(10_000);
                            }
                            if ui.small_button("100件").clicked() {
                                on_load_fixture(100);
                            }
                        });
                    });
                });
            ui.separator();

            // Reserve space at bottom for composer (~126px)
            let composer_reserve = 128.0;
            let feed_height = (ui.available_height() - composer_reserve).max(120.0);
            let max_content_w = if state.active_space == "home" {
                PERSONAL_FEED_MAX_WIDTH
            } else {
                SPACE_FEED_MAX_WIDTH
            };

            let is_welcome = state.active_space == "home"
                && state.active_channel == "main"
                && state.current_messages().is_empty();

            if is_welcome {
                ui.allocate_ui(Vec2::new(ui.available_width(), feed_height), |ui| {
                    ui.vertical_centered(|ui| {
                        ui.add_space((feed_height * 0.28).max(20.0));
                        ui.label(
                            RichText::new("✦")
                                .size(28.0)
                                .color(to_c32(t.accent)),
                        );
                        ui.add_space(10.0);
                        ui.label(
                            RichText::new("今日は何をしましょう？")
                                .size(26.0)
                                .strong()
                                .color(to_c32(t.fg)),
                        );
                        ui.label(
                            RichText::new("質問も、調査も、長く続くプロジェクトも。")
                                .size(13.0)
                                .color(to_c32(t.muted)),
                        );
                    });
                });
            } else {
                const INTRO_HEADER_HEIGHT: f32 = 84.0;
                let messages = state.current_messages().to_vec();
                let avail_w = ui.available_width();
                let feed_inner_w = (avail_w - 40.0).clamp(260.0, max_content_w);
                overlays.last_content_w = feed_inner_w;
                virt.sync_messages(&messages, feed_inner_w);

                let feed_scroll_prev = (overlays.last_scroll_y - INTRO_HEADER_HEIGHT).max(0.0);
                let anchor = virt.capture_anchor(feed_scroll_prev, overlays.last_viewport_h);

                let mut scroll_area = ScrollArea::vertical()
                    .id_salt(("main_feed", &state.active_space, &state.active_channel))
                    .max_height(feed_height)
                    .auto_shrink([false, false]);

                if let Some(target_y) = overlays.program_scroll_y.take() {
                    scroll_area = scroll_area.vertical_scroll_offset(target_y.max(0.0));
                } else if overlays.scroll_to_bottom_requested {
                    let total_h = INTRO_HEADER_HEIGHT + virt.total_height() + 24.0;
                    let bottom_y = (total_h - feed_height).max(0.0);
                    scroll_area = scroll_area.vertical_scroll_offset(bottom_y);
                    overlays.scroll_to_bottom_requested = false;
                }

                let mut clicked_channel_link: Option<String> = None;
                let mut clicked_thread_link: Option<String> = None;
                let mut clicked_space_link: Option<String> = None;
                let mut fork_msg: Option<ChatMessage> = None;
                let mut pin_msg: Option<ChatMessage> = None;
                let mut copy_msg_text: Option<String> = None;

                scroll_area.show_viewport(ui, |ui, viewport| {
                    overlays.last_viewport_h = viewport.height();
                    overlays.last_scroll_y = viewport.min.y;

                    let pad_x = ((avail_w - feed_inner_w) * 0.5).max(16.0);
                    let intro_h = INTRO_HEADER_HEIGHT;
                    let total_h = intro_h + virt.total_height() + 24.0;
                    ui.set_min_height(total_h);
                    ui.set_min_width(avail_w);

                    // Intro header (only draw if scrolled near top)
                    if viewport.min.y < intro_h + 20.0 {
                        ui.horizontal(|ui| {
                            ui.add_space(pad_x);
                            ui.vertical(|ui| {
                                ui.set_width(feed_inner_w);
                                let eyebrow = if state.active_space == "home" {
                                    "PERSONAL CHAT"
                                } else if state.active_channel == "main" {
                                    "SPACE / MAIN CHAT"
                                } else {
                                    "SPACE / CHANNEL"
                                };
                                ui.label(
                                    RichText::new(eyebrow)
                                        .size(10.0)
                                        .strong()
                                        .color(to_c32(t.muted)),
                                );
                                ui.label(
                                    RichText::new(state.current_channel_name())
                                        .size(22.0)
                                        .strong()
                                        .color(to_c32(t.fg)),
                                );
                                ui.label(
                                    RichText::new(format!(
                                        "今日 · {}件のメッセージ",
                                        messages.len()
                                    ))
                                    .size(11.0)
                                    .color(to_c32(t.muted)),
                                );
                            });
                        });
                    } else {
                        ui.allocate_space(Vec2::new(avail_w, intro_h));
                    }

                    let feed_scroll_y = (viewport.min.y - intro_h).max(0.0);
                    let range = virt.visible_range(feed_scroll_y, viewport.height(), 4);
                    overlays.last_visible_count = range.len();

                    if !range.is_empty() {
                        let top_spacer = virt.item_top(range.start);
                        if top_spacer > 0.0 {
                            ui.allocate_space(Vec2::new(avail_w, top_spacer));
                        }

                        for idx in range.clone() {
                            let m = &messages[idx];
                            let mut row_h = 0.0f32;
                            ui.horizontal(|ui| {
                                ui.add_space(pad_x);
                                let scope_resp = ui.scope(|ui| {
                                    ui.set_width(feed_inner_w);
                                    render_message_item(
                                        ui,
                                        m,
                                        state,
                                        t,
                                        &mut clicked_channel_link,
                                        &mut clicked_thread_link,
                                        &mut clicked_space_link,
                                        &mut fork_msg,
                                        &mut pin_msg,
                                        &mut copy_msg_text,
                                    );
                                });
                                row_h = scope_resp.response.rect.height();
                            });
                            ui.add_space(virt.item_spacing);
                            virt.record_measured_height(idx, row_h, feed_inner_w, m.revision);
                        }

                        let last_end_y = if range.end < messages.len() {
                            virt.item_top(range.end)
                        } else {
                            virt.total_height()
                        };
                        let bottom_spacer = (virt.total_height() - last_end_y).max(0.0);
                        if bottom_spacer > 0.0 {
                            ui.allocate_space(Vec2::new(avail_w, bottom_spacer));
                        }
                    }

                    // Keep bottom anchor if user was pinned to bottom during streaming
                    if anchor.at_bottom && stream_running {
                        let desired = (INTRO_HEADER_HEIGHT + virt.resolve_anchor(&anchor, viewport.height()) + 24.0)
                            .min((total_h - viewport.height()).max(0.0));
                        if (desired - viewport.min.y).abs() > 2.0 {
                            overlays.program_scroll_y = Some(desired);
                        }
                    }
                });

                if let Some(cid) = clicked_channel_link {
                    stash_draft(state, overlays);
                    state.select_channel(&cid);
                    restore_draft(state, overlays);
                }
                if let Some(tid) = clicked_thread_link {
                    state.active_thread = Some(tid);
                    state.panel_open = true;
                    state.active_tab = RightTab::Threads;
                }
                if let Some(sid) = clicked_space_link {
                    stash_draft(state, overlays);
                    state.select_space(&sid);
                    restore_draft(state, overlays);
                }
                if let Some(m) = fork_msg {
                    overlays.dialog = Some(DialogKind::CreateThread {
                        source_msg_id: Some(m.id),
                    });
                    overlays.dialog_input.clear();
                }
                if let Some(m) = pin_msg {
                    let title: String = m.text.chars().take(24).collect();
                    let source = state.current_channel_name().to_string();
                    state.current_space_mut().notes.push(NoteItem {
                        title,
                        text: m.text,
                        source,
                    });
                    state.panel_open = true;
                    state.active_tab = RightTab::Notes;
                    overlays.show_toast("メモに保存しました");
                }
                if let Some(txt) = copy_msg_text {
                    ctx.copy_text(txt);
                    overlays.show_toast("テキストをコピーしました");
                }
            }

            // Bottom Composer
            render_composer(ui, state, overlays, max_content_w, t);
        });
}

#[allow(clippy::too_many_arguments)]
fn render_message_item(
    ui: &mut egui::Ui,
    m: &ChatMessage,
    state: &AppState,
    t: ThemeTokens,
    clicked_channel_link: &mut Option<String>,
    clicked_thread_link: &mut Option<String>,
    clicked_space_link: &mut Option<String>,
    fork_msg: &mut Option<ChatMessage>,
    pin_msg: &mut Option<ChatMessage>,
    copy_msg_text: &mut Option<String>,
) {
    let row_frame = Frame::new()
        .inner_margin(Margin::symmetric(8, 8))
        .corner_radius(CornerRadius::same(6));
    row_frame.show(ui, |ui| {
        ui.horizontal_top(|ui| {
            // Avatar 36x36
            let (av_rect, _) = ui.allocate_exact_size(Vec2::splat(36.0), Sense::hover());
            let av_bg = if m.who == AuthorRole::Ai {
                to_c32(t.avatar_ai)
            } else {
                to_c32(t.avatar_user)
            };
            ui.painter()
                .rect_filled(av_rect, CornerRadius::same(12), av_bg);
            ui.painter().text(
                av_rect.center(),
                egui::Align2::CENTER_CENTER,
                if m.who == AuthorRole::Ai { "✦" } else { "E" },
                egui::FontId::proportional(14.0),
                Color32::WHITE,
            );

            ui.add_space(10.0);
            ui.vertical(|ui| {
                ui.set_width((ui.available_width() - 4.0).max(160.0));
                // Author line
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new(if m.who == AuthorRole::Ai {
                            "aiagent"
                        } else {
                            "あなた"
                        })
                        .strong()
                        .size(13.5)
                        .color(to_c32(t.fg)),
                    );
                    if m.who == AuthorRole::Ai {
                        Frame::new()
                            .fill(to_c32(t.solid))
                            .corner_radius(CornerRadius::same(3))
                            .inner_margin(Margin::symmetric(4, 1))
                            .show(ui, |ui| {
                                ui.label(
                                    RichText::new("AGENT").size(9.0).color(Color32::WHITE),
                                );
                            });
                    }
                    ui.label(RichText::new(&m.time).size(11.0).color(to_c32(t.muted)));
                });

                // Markdown body (headings, code blocks, tables, bullets, selectable text)
                let blocks = parse_markdown_blocks(&m.text);
                for (block_idx, block) in blocks.into_iter().enumerate() {
                    match block {
                        MdBlock::Heading { level, text } => {
                            let sz = match level {
                                1 => 18.0,
                                2 => 16.0,
                                _ => 14.5,
                            };
                            ui.add_space(3.0);
                            ui.add(
                                egui::Label::new(
                                    RichText::new(text).size(sz).strong().color(to_c32(t.fg)),
                                )
                                .selectable(true),
                            );
                        }
                        MdBlock::Paragraph(text) => {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(text).size(14.0).color(to_c32(t.fg)),
                                )
                                .selectable(true),
                            );
                        }
                        MdBlock::Bullet(text) => {
                            ui.horizontal_top(|ui| {
                                ui.label(RichText::new("•").color(to_c32(t.accent)));
                                ui.add(
                                    egui::Label::new(
                                        RichText::new(text).size(13.5).color(to_c32(t.fg)),
                                    )
                                    .selectable(true),
                                );
                            });
                        }
                        MdBlock::CodeBlock { lang, code } => {
                            ui.add_space(3.0);
                            Frame::new()
                                .fill(to_c32(t.code_bg))
                                .stroke(Stroke::new(1.0, to_c32(t.line)))
                                .corner_radius(CornerRadius::same(6))
                                .inner_margin(Margin::same(8))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    if !lang.is_empty() {
                                        ui.label(
                                            RichText::new(lang)
                                                .size(10.0)
                                                .color(to_c32(t.muted)),
                                        );
                                    }
                                    ui.add(
                                        egui::Label::new(
                                            RichText::new(code)
                                                .family(FontFamily::Monospace)
                                                .size(12.0)
                                                .color(to_c32(t.fg)),
                                        )
                                        .selectable(true),
                                    );
                                });
                            ui.add_space(3.0);
                        }
                        MdBlock::Table { headers, rows } => {
                            ui.add_space(3.0);
                            Frame::new()
                                .fill(to_c32(t.side))
                                .stroke(Stroke::new(1.0, to_c32(t.line)))
                                .corner_radius(CornerRadius::same(6))
                                .inner_margin(Margin::same(6))
                                .show(ui, |ui| {
                                    egui::Grid::new(("md_tbl", &m.id, block_idx, headers.len()))
                                        .striped(true)
                                        .min_col_width(80.0)
                                        .show(ui, |ui| {
                                            for h in &headers {
                                                ui.add(
                                                    egui::Label::new(
                                                        RichText::new(*h)
                                                            .strong()
                                                            .size(12.0)
                                                            .color(to_c32(t.fg)),
                                                    )
                                                    .selectable(true),
                                                );
                                            }
                                            ui.end_row();
                                            for row in &rows {
                                                for cell in row {
                                                    ui.add(
                                                        egui::Label::new(
                                                            RichText::new(*cell)
                                                                .size(12.0)
                                                                .color(to_c32(t.fg)),
                                                        )
                                                        .selectable(true),
                                                    );
                                                }
                                                ui.end_row();
                                            }
                                        });
                                });
                            ui.add_space(3.0);
                        }
                    }
                }

                // Channel/Thread/Space cards
                let sp = state.current_space();
                for cid in &m.channel_links {
                    if let Some(ch) = sp.channels.iter().find(|c| &c.id == cid) {
                        if ui
                            .button(
                                RichText::new(format!(
                                    "# {} (チャンネル · {}件)",
                                    ch.name,
                                    ch.messages.len()
                                ))
                                .size(12.0)
                                .color(to_c32(t.green)),
                            )
                            .clicked()
                        {
                            *clicked_channel_link = Some(ch.id.clone());
                        }
                    }
                }
                for tid in &m.branches {
                    if let Some(th) = sp.threads.iter().find(|x| &x.id == tid) {
                        if ui
                            .button(
                                RichText::new(format!(
                                    "⑂ {} ({}件の会話)",
                                    th.name,
                                    th.messages.len()
                                ))
                                .size(12.0)
                                .color(to_c32(t.accent)),
                            )
                            .clicked()
                        {
                            *clicked_thread_link = Some(th.id.clone());
                        }
                    }
                }
                if let Some(sid) = &m.space_link {
                    if let Some(target) = state.spaces.iter().find(|s| &s.id == sid) {
                        if ui
                            .button(
                                RichText::new(format!("→ {} スペースを開く", target.name))
                                    .size(12.0)
                                    .color(to_c32(t.accent)),
                            )
                            .clicked()
                        {
                            *clicked_space_link = Some(target.id.clone());
                        }
                    }
                }

                // Message action bar
                ui.add_space(2.0);
                ui.horizontal(|ui| {
                    if ui
                        .small_button(RichText::new("⑂ 分岐").size(11.0).color(to_c32(t.muted)))
                        .clicked()
                    {
                        *fork_msg = Some(m.clone());
                    }
                    if ui
                        .small_button(
                            RichText::new("📌 メモに保存").size(11.0).color(to_c32(t.muted)),
                        )
                        .clicked()
                    {
                        *pin_msg = Some(m.clone());
                    }
                    if ui
                        .small_button(RichText::new("コピー").size(11.0).color(to_c32(t.muted)))
                        .clicked()
                    {
                        *copy_msg_text = Some(m.text.clone());
                    }
                });
            });
        });
    });
}

fn render_composer(
    ui: &mut egui::Ui,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    max_content_w: f32,
    t: ThemeTokens,
) {
    let avail_w = ui.available_width();
    let comp_w = (avail_w - 40.0).clamp(260.0, max_content_w);
    let pad_x = ((avail_w - comp_w) * 0.5).max(16.0);

    ui.add_space(6.0);
    ui.horizontal(|ui| {
        ui.add_space(pad_x);
        ui.vertical(|ui| {
            ui.set_width(comp_w);
            Frame::new()
                .fill(to_c32(t.raised))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .corner_radius(CornerRadius::same(10))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    let hint = if state.active_space == "home" {
                        "何でも聞いてください… (日本語IME対応)".to_string()
                    } else {
                        format!("# {} にメッセージを送る", state.current_channel_name())
                    };
                    let resp = ui.add(
                        TextEdit::multiline(&mut overlays.composer_text)
                            .desired_rows(2)
                            .desired_width(comp_w - 22.0)
                            .frame(Frame::NONE)
                            .hint_text(hint),
                    );
                    if resp.changed() {
                        let k = state.draft_key();
                        state.drafts.insert(k, overlays.composer_text.clone());
                    }

                    // Do NOT submit while IME composition is active!
                    let ime_active = is_ime_composing(ui);
                    let enter_pressed = resp.has_focus()
                        && !ime_active
                        && ui.input(|i| i.key_pressed(Key::Enter) && !i.modifiers.shift);

                    ui.add_space(4.0);
                    ui.horizontal(|ui| {
                        let key = state.draft_key();
                        let model_idx = state.models.entry(key).or_insert(0);
                        egui::ComboBox::from_id_salt("v8_model_select")
                            .selected_text(MODELS[*model_idx])
                            .show_ui(ui, |ui| {
                                for (idx, name) in MODELS.iter().enumerate() {
                                    ui.selectable_value(model_idx, idx, *name);
                                }
                            });

                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            let send_btn = egui::Button::new(
                                RichText::new("送信 ↑").size(12.0).color(Color32::WHITE),
                            )
                            .fill(to_c32(t.solid));
                            if ui.add(send_btn).clicked() || enter_pressed {
                                submit_main_composer(state, overlays);
                            }
                        });
                    });
                });

            ui.add_space(4.0);
            ui.horizontal(|ui| {
                ui.label(
                    RichText::new("● ローカルモック (MOCK_PROJECTION) · AI未接続")
                        .size(10.0)
                        .color(to_c32(t.muted)),
                );
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    ui.label(
                        RichText::new("Enter 送信 · Shift + Enter 改行")
                            .size(10.0)
                            .color(to_c32(t.muted)),
                    );
                });
            });
        });
    });
}

fn submit_main_composer(state: &mut AppState, overlays: &mut UiOverlays) {
    let text = overlays.composer_text.trim().to_string();
    if text.is_empty() {
        return;
    }
    overlays.composer_text.clear();
    let old_key = state.draft_key();
    state.drafts.remove(&old_key);

    if state.active_space == "home" && state.active_channel == "main" {
        let id = state.next_uid("chat");
        let name: String = text.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(36).collect();
        state.spaces[0].channels.insert(
            0,
            v8_core::model::ChannelItem {
                id: id.clone(),
                name,
                desc: "個人チャット".into(),
                messages: vec![],
                notes: vec![],
                pinned: false,
                archived: false,
            },
        );
        state.active_channel = id.clone();
        state.home_chat = id;
    }

    let u_id = state.next_uid("msg");
    let a_id = state.next_uid("msg");
    let msgs = state.current_messages_mut();
    msgs.push(simple_msg(&u_id, AuthorRole::You, &text, "now", None));
    msgs.push(simple_msg(
        &a_id,
        AuthorRole::Ai,
        "（モック応答）内容を受け取りました。この話題について引き続き整理できます。",
        "now",
        None,
    ));
    overlays.scroll_to_bottom_requested = true;
}

pub fn render_home_flyout(
    ctx: &egui::Context,
    state: &mut AppState,
    flyout: &mut HomeFlyoutMachine,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
    now: Instant,
) {
    if !flyout.open {
        overlays.flyout_rect = None;
        return;
    }

    let screen = ctx.content_rect();
    let area_resp = egui::Area::new(egui::Id::unique("v8_home_flyout"))
        .fixed_pos(Pos2::new(RAIL_WIDTH, 0.0))
        .order(egui::Order::Foreground)
        .show(ctx, |ui| {
            let rect = Rect::from_min_size(
                Pos2::new(RAIL_WIDTH, 0.0),
                Vec2::new(FLYOUT_WIDTH, screen.height()),
            );
            overlays.flyout_rect = Some(rect);
            Frame::new()
                .fill(to_c32(t.side))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .inner_margin(Margin::same(12))
                .show(ui, |ui| {
                    ui.set_min_size(Vec2::new(FLYOUT_WIDTH - 24.0, screen.height() - 24.0));
                    ui.set_max_size(Vec2::new(FLYOUT_WIDTH - 24.0, screen.height() - 24.0));

                    ui.horizontal(|ui| {
                        ui.label(
                            RichText::new("チャット")
                                .size(15.0)
                                .strong()
                                .color(to_c32(t.fg)),
                        );
                        if flyout.pinned {
                            ui.label(
                                RichText::new("固定")
                                    .size(10.0)
                                    .color(to_c32(t.accent)),
                            );
                        }
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if ui.small_button("✕").clicked() {
                                flyout.close();
                            }
                        });
                    });
                    ui.separator();
                    ui.add_space(6.0);

                    if ui
                        .add(
                            egui::Button::new(
                                RichText::new("＋ 新しいチャット").color(to_c32(t.fg)),
                            )
                            .fill(to_c32(t.raised))
                            .min_size(Vec2::new(ui.available_width(), 34.0)),
                        )
                        .clicked()
                    {
                        flyout.close();
                        stash_draft(state, overlays);
                        state.select_space("home");
                        state.select_channel("main");
                        restore_draft(state, overlays);
                    }

                    ui.add_space(6.0);
                    let search_resp = ui.add(
                        TextEdit::singleline(&mut overlays.flyout_search)
                            .desired_width(ui.available_width())
                            .hint_text("チャットを検索"),
                    );
                    flyout.on_search_focus(search_resp.has_focus(), now);

                    ui.add_space(8.0);
                    ui.label(
                        RichText::new("最近のチャット")
                            .size(10.5)
                            .strong()
                            .color(to_c32(t.muted)),
                    );
                    ui.add_space(4.0);

                    let q = overlays.flyout_search.trim().to_lowercase();
                    let mut chats = state.spaces[0].channels.clone();
                    chats.sort_by_key(|c| !c.pinned);

                    let mut select_chat: Option<String> = None;
                    let mut toggle_pin: Option<String> = None;
                    let mut rename_chat: Option<(String, String)> = None;
                    let mut delete_chat: Option<(String, String)> = None;

                    ScrollArea::vertical().show(ui, |ui| {
                        for c in chats.iter().filter(|c| !c.archived) {
                            if !q.is_empty() && !c.name.to_lowercase().contains(&q) {
                                continue;
                            }
                            let selected = state.active_space == "home" && state.active_channel == c.id;
                            ui.horizontal(|ui| {
                                let label = if c.pinned {
                                    format!("📌 {}", c.name)
                                } else {
                                    format!("💬 {}", c.name)
                                };
                                let btn = egui::Button::new(
                                    RichText::new(label).size(12.5).color(if selected {
                                        to_c32(t.fg)
                                    } else {
                                        to_c32(t.muted)
                                    }),
                                )
                                .fill(if selected {
                                    to_c32(t.selected)
                                } else {
                                    Color32::TRANSPARENT
                                })
                                .stroke(Stroke::NONE)
                                .min_size(Vec2::new(ui.available_width() - 56.0, 30.0));
                                if ui.add(btn).clicked() {
                                    select_chat = Some(c.id.clone());
                                }
                                if ui.small_button(if c.pinned { "解除" } else { "固定" }).clicked()
                                {
                                    toggle_pin = Some(c.id.clone());
                                }
                                if ui.small_button("✎").clicked() {
                                    rename_chat = Some((c.id.clone(), c.name.clone()));
                                }
                                if ui.small_button("🗑").clicked() {
                                    delete_chat = Some((c.id.clone(), c.name.clone()));
                                }
                            });
                        }
                    });

                    if let Some(cid) = select_chat {
                        flyout.close();
                        stash_draft(state, overlays);
                        state.select_space("home");
                        state.select_channel(&cid);
                        restore_draft(state, overlays);
                        overlays.scroll_to_bottom_requested = true;
                    }
                    if let Some(cid) = toggle_pin {
                        if let Some(c) = state.spaces[0].channels.iter_mut().find(|x| x.id == cid) {
                            c.pinned = !c.pinned;
                        }
                    }
                    if let Some((cid, name)) = rename_chat {
                        flyout.open_pinned();
                        overlays.dialog = Some(DialogKind::RenameChat { chat_id: cid });
                        overlays.dialog_input = name;
                    }
                    if let Some((cid, name)) = delete_chat {
                        flyout.open_pinned();
                        overlays.dialog = Some(DialogKind::DeleteChat { chat_id: cid, name });
                    }
                });
        });

    if area_resp.response.hovered() {
        flyout.on_flyout_enter();
    } else if flyout.flyout_hovered {
        flyout.on_flyout_leave(now);
    }

    // Outside click & Escape handling
    if ctx.input(|i| i.key_pressed(Key::Escape)) {
        flyout.on_escape();
    }
    if ctx.input(|i| i.pointer.primary_clicked()) {
        if let Some(pos) = ctx.input(|i| i.pointer.interact_pos()) {
            let in_fly = overlays.flyout_rect.is_some_and(|r| r.contains(pos));
            let in_home = overlays.home_rect.is_some_and(|r| r.contains(pos));
            if !in_fly && !in_home && overlays.dialog.is_none() {
                flyout.on_outside_click();
            }
        }
    }
}

fn render_activity_overlay(
    ui: &mut egui::Ui,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
) {
    if ui.input(|i| i.key_pressed(Key::Escape)) && overlays.dialog.is_none() {
        state.activity_open = false;
        return;
    }

    Frame::new()
        .fill(to_c32(t.bg))
        .inner_margin(Margin::symmetric(24, 16))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new("アクティビティ").size(18.0).strong().color(to_c32(t.fg)));
                ui.add_space(10.0);
                Frame::new()
                    .fill(to_c32(t.raised))
                    .stroke(Stroke::new(1.0, to_c32(t.wait)))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(8, 3))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new("MOCK_PROJECTION · 実際の外部操作は動きません")
                                .size(11.0)
                                .color(to_c32(t.wait)),
                        );
                    });
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    if ui.button("✕ 閉じる").clicked() {
                        state.activity_open = false;
                    }
                });
            });
            ui.separator();
            ui.add_space(8.0);
            ui.label(
                RichText::new("離れている間の作業や承認待ちを、ここから確認できます。")
                    .size(13.0)
                    .color(to_c32(t.muted)),
            );
            ui.add_space(10.0);

            ui.horizontal(|ui| {
                let filters = [
                    ActivityFilter::All,
                    ActivityFilter::Running,
                    ActivityFilter::Watch,
                    ActivityFilter::Approval,
                    ActivityFilter::Done,
                ];
                for f in filters {
                    let on = state.activity_filter == f;
                    let lbl = if f == ActivityFilter::Approval {
                        format!("{} {}", f.label_ja(), state.pending_count(None))
                    } else {
                        f.label_ja().to_string()
                    };
                    let btn = egui::Button::new(RichText::new(lbl).size(12.0).color(if on {
                        Color32::WHITE
                    } else {
                        to_c32(t.muted)
                    }))
                    .fill(if on { to_c32(t.solid) } else { to_c32(t.raised) });
                    if ui.add(btn).clicked() {
                        state.activity_filter = f;
                    }
                }
            });

            ui.add_space(12.0);
            ScrollArea::vertical().show(ui, |ui| {
                let list: Vec<_> = state
                    .runs
                    .iter()
                    .filter(|r| state.activity_filter.matches(r.status))
                    .cloned()
                    .collect();
                for r in list {
                    render_run_card(ui, &r, state, overlays, t);
                    ui.add_space(8.0);
                }
            });
        });
}

pub fn render_dialogs(
    ctx: &egui::Context,
    state: &mut AppState,
    overlays: &mut UiOverlays,
    t: ThemeTokens,
) {
    let Some(dialog) = overlays.dialog.clone() else {
        return;
    };
    let mut close = false;

    egui::Window::new("v8_modal")
        .title_bar(false)
        .collapsible(false)
        .resizable(false)
        .anchor(egui::Align2::CENTER_CENTER, Vec2::ZERO)
        .default_width(430.0)
        .max_width(430.0)
        .frame(
            Frame::new()
                .fill(to_c32(t.side))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(20)),
        )
        .show(ctx, |ui| match &dialog {
            DialogKind::CreateSpace => {
                ui.label(RichText::new("スペースを作成").size(16.0).strong());
                ui.label(
                    RichText::new("新しいテーマ専用のメインチャットを作ります。")
                        .size(12.0)
                        .color(to_c32(t.muted)),
                );
                ui.add_space(8.0);
                ui.add(
                    TextEdit::singleline(&mut overlays.dialog_input)
                        .desired_width(ui.available_width())
                        .hint_text("スペース名"),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui.button("作成").clicked() && !overlays.dialog_input.trim().is_empty() {
                        let name = overlays.dialog_input.trim().to_string();
                        let id = state.next_uid("sp");
                        state.spaces.push(SpaceItem {
                            id: id.clone(),
                            name,
                            icon: SpaceIcon::Chat,
                            desc: "会話や分岐、メモをまとめる場所。".into(),
                            messages: vec![],
                            channels: vec![],
                            threads: vec![],
                            notes: vec![],
                        });
                        state.select_space(&id);
                        overlays.show_toast("スペースを作成しました");
                        close = true;
                    }
                });
            }
            DialogKind::CreateChannel => {
                ui.label(RichText::new("チャンネルを作成").size(16.0).strong());
                ui.add_space(8.0);
                ui.add(
                    TextEdit::singleline(&mut overlays.dialog_input)
                        .desired_width(ui.available_width())
                        .hint_text("チャンネル名"),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui.button("作成").clicked() && !overlays.dialog_input.trim().is_empty() {
                        let name = overlays.dialog_input.trim().to_string();
                        let id = state.next_uid("ch");
                        state.current_space_mut().channels.push(v8_core::model::ChannelItem {
                            id: id.clone(),
                            name,
                            desc: "この話題について話しましょう。".into(),
                            messages: vec![],
                            notes: vec![],
                            pinned: false,
                            archived: false,
                        });
                        state.select_channel(&id);
                        overlays.show_toast("チャンネルを作成しました");
                        close = true;
                    }
                });
            }
            DialogKind::CreateThread { source_msg_id } => {
                ui.label(RichText::new("話題を分岐").size(16.0).strong());
                ui.add_space(8.0);
                ui.add(
                    TextEdit::singleline(&mut overlays.dialog_input)
                        .desired_width(ui.available_width())
                        .hint_text("スレッド名"),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui.button("作成").clicked() && !overlays.dialog_input.trim().is_empty() {
                        let name = overlays.dialog_input.trim().to_string();
                        let id = state.next_uid("th");
                        let ch_id = state.active_channel.clone();
                        let origin = state.current_channel_name().to_string();
                        state.current_space_mut().threads.push(ThreadItem {
                            id: id.clone(),
                            name,
                            origin,
                            channel_id: ch_id,
                            messages: vec![],
                        });
                        if let Some(mid) = source_msg_id {
                            if let Some(m) =
                                state.current_messages_mut().iter_mut().find(|x| &x.id == mid)
                            {
                                m.branches.push(id.clone());
                            }
                        }
                        state.active_thread = Some(id);
                        state.panel_open = true;
                        state.active_tab = RightTab::Threads;
                        close = true;
                    }
                });
            }
            DialogKind::CreateNote => {
                ui.label(RichText::new("共有メモを追加").size(16.0).strong());
                ui.add_space(8.0);
                ui.add(
                    TextEdit::singleline(&mut overlays.dialog_input)
                        .desired_width(ui.available_width())
                        .hint_text("タイトル"),
                );
                ui.add_space(6.0);
                ui.add(
                    TextEdit::multiline(&mut overlays.dialog_body)
                        .desired_rows(4)
                        .desired_width(ui.available_width())
                        .hint_text("メモの内容"),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui.button("保存").clicked() && !overlays.dialog_input.trim().is_empty() {
                        let title = overlays.dialog_input.trim().to_string();
                        let text = overlays.dialog_body.trim().to_string();
                        state.current_space_mut().notes.push(NoteItem {
                            title,
                            text,
                            source: "手動メモ".into(),
                        });
                        close = true;
                    }
                });
            }
            DialogKind::RenameChat { chat_id } => {
                ui.label(RichText::new("チャット名を変更").size(16.0).strong());
                ui.add_space(8.0);
                ui.add(
                    TextEdit::singleline(&mut overlays.dialog_input)
                        .desired_width(ui.available_width()),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui.button("変更").clicked() && !overlays.dialog_input.trim().is_empty() {
                        let name = overlays.dialog_input.trim().to_string();
                        if let Some(c) =
                            state.spaces[0].channels.iter_mut().find(|x| &x.id == chat_id)
                        {
                            c.name = name;
                        }
                        close = true;
                    }
                });
            }
            DialogKind::DeleteChat { chat_id, name } => {
                ui.label(RichText::new("チャットを削除").size(16.0).strong());
                ui.label(
                    RichText::new(format!("「{name}」をローカルの履歴から削除します。"))
                        .size(12.0)
                        .color(to_c32(t.muted)),
                );
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if ui
                        .button(RichText::new("削除").color(to_c32(t.danger)))
                        .clicked()
                    {
                        state.spaces[0].channels.retain(|x| &x.id != chat_id);
                        if state.active_space == "home" && &state.active_channel == chat_id {
                            state.active_channel = "main".into();
                            state.home_chat = "main".into();
                        }
                        close = true;
                    }
                });
            }
            DialogKind::ApprovalConfirm { run_id, is_approve } => {
                let title = if *is_approve {
                    "操作内容を確認 (MOCK_PROJECTION)"
                } else {
                    "作業を停止 (MOCK_PROJECTION)"
                };
                ui.label(RichText::new(title).size(16.0).strong());
                ui.label(
                    RichText::new(
                        "これは MOCK_PROJECTION の操作確認です。実際の外部操作は発生しません。",
                    )
                    .size(12.0)
                    .color(to_c32(t.wait)),
                );
                if let Some(r) = state.runs.iter().find(|x| &x.id == run_id) {
                    ui.add_space(6.0);
                    Frame::new()
                        .fill(to_c32(t.raised))
                        .corner_radius(CornerRadius::same(6))
                        .inner_margin(Margin::same(10))
                        .show(ui, |ui| {
                            ui.label(RichText::new(&r.title).strong());
                            ui.label(RichText::new(&r.detail).size(12.0).color(to_c32(t.muted)));
                        });
                }
                ui.add_space(12.0);
                ui.horizontal(|ui| {
                    if ui.button("キャンセル").clicked() {
                        close = true;
                    }
                    if *is_approve {
                        if ui
                            .button(RichText::new("却下 (MOCK)").color(to_c32(t.danger)))
                            .clicked()
                        {
                            if let Some(r) = state.runs.iter_mut().find(|x| &x.id == run_id) {
                                r.status = RunStatus::Rejected;
                            }
                            overlays.show_toast("MOCK状態を却下に更新しました");
                            close = true;
                        }
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("承認 (MOCK)").color(Color32::WHITE),
                                )
                                .fill(to_c32(t.solid)),
                            )
                            .clicked()
                        {
                            if let Some(r) = state.runs.iter_mut().find(|x| &x.id == run_id) {
                                r.status = RunStatus::Approved;
                            }
                            overlays.show_toast("MOCK状態を承認に更新しました");
                            close = true;
                        }
                    } else if ui
                        .add(
                            egui::Button::new(
                                RichText::new("停止 (MOCK)").color(Color32::WHITE),
                            )
                            .fill(to_c32(t.solid)),
                        )
                        .clicked()
                    {
                        if let Some(r) = state.runs.iter_mut().find(|x| &x.id == run_id) {
                            r.status = RunStatus::Stopped;
                        }
                        overlays.show_toast("MOCK作業を停止しました");
                        close = true;
                    }
                });
            }
            DialogKind::ArtifactPreview { artifact_id } => {
                if let Some(art) = state.artifacts.iter().find(|a| &a.id == artifact_id) {
                    ui.label(RichText::new(&art.name).size(16.0).strong());
                    ui.label(
                        RichText::new("ローカルのサンプル成果物")
                            .size(11.0)
                            .color(to_c32(t.muted)),
                    );
                    ui.add_space(8.0);
                    Frame::new()
                        .fill(to_c32(t.bg))
                        .stroke(Stroke::new(1.0, to_c32(t.line)))
                        .corner_radius(CornerRadius::same(8))
                        .inner_margin(Margin::same(10))
                        .show(ui, |ui| {
                            ui.add(egui::Label::new(&art.text).selectable(true));
                        });
                }
                ui.add_space(10.0);
                if ui.button("閉じる").clicked() {
                    close = true;
                }
            }
            DialogKind::Settings => {
                ui.label(RichText::new("設定 (Wave 0 PoC)").size(16.0).strong());
                ui.add_space(8.0);
                if ui
                    .button(if state.light {
                        "ダークモードへ切替"
                    } else {
                        "ライトモードへ切替"
                    })
                    .clicked()
                {
                    state.light = !state.light;
                    crate::theme::apply_v8_visuals(ctx, state.light);
                }
                ui.add_space(6.0);
                ui.label(
                    RichText::new("外部API・実行環境は未接続です (MOCK_PROJECTION)。")
                        .size(12.0)
                        .color(to_c32(t.muted)),
                );
                ui.add_space(10.0);
                if ui.button("閉じる").clicked() {
                    close = true;
                }
            }
        });

    if close {
        overlays.dialog = None;
    }
}

pub fn render_toast(ctx: &egui::Context, overlays: &mut UiOverlays, t: ThemeTokens) {
    let Some((text, at)) = &overlays.toast else {
        return;
    };
    if at.elapsed().as_secs_f32() > 2.4 {
        overlays.toast = None;
        return;
    }
    egui::Area::new(egui::Id::unique("v8_toast"))
        .anchor(egui::Align2::CENTER_BOTTOM, Vec2::new(0.0, -24.0))
        .order(egui::Order::Tooltip)
        .show(ctx, |ui| {
            Frame::new()
                .fill(to_c32(t.raised))
                .stroke(Stroke::new(1.0, to_c32(t.line)))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::symmetric(16, 8))
                .show(ui, |ui| {
                    ui.label(RichText::new(text).size(12.0).color(to_c32(t.fg)));
                });
        });
}

pub fn load_fixture_into_active(state: &mut AppState, virt: &mut MessageVirtualizer, count: usize) {
    let generated = generate_messages(count);
    *state.current_messages_mut() = generated;
    *virt = MessageVirtualizer::new(8.0);
}

fn is_ime_composing(ui: &egui::Ui) -> bool {
    ui.input(|i| {
        i.events.iter().any(|e| {
            matches!(
                e,
                egui::Event::Ime(egui::ImeEvent::Preedit { text: s, .. })
                    if !s.is_empty()
            )
        })
    })
}

fn stash_draft(state: &mut AppState, overlays: &UiOverlays) {
    let k = state.draft_key();
    state.drafts.insert(k, overlays.composer_text.clone());
}

fn restore_draft(state: &AppState, overlays: &mut UiOverlays) {
    let k = state.draft_key();
    overlays.composer_text = state.drafts.get(&k).cloned().unwrap_or_default();
}
