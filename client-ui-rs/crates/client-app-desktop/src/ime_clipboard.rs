use client_core::ImeCompositionGuard;
use std::path::PathBuf;

#[derive(Debug, Clone, Default)]
pub struct ImeFrameOutcome {
    pub composition_started: bool,
    pub composition_ended: bool,
    pub committed_text: Option<String>,
    pub preedit_active: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KeyboardNavCommand {
    ToggleHistory,
    CloseOverlayOrPanel,
    NewChat,
    SelectPrevItem,
    SelectNextItem,
}

#[derive(Debug, Clone)]
pub struct DroppedAttachmentInput {
    pub file_name: String,
    pub media_type: String,
    pub bytes: Vec<u8>,
    pub source_path: Option<PathBuf>,
}

/// Bridges `egui::Event::Ime` (`Enabled | Preedit | Commit | Disabled`) with
/// `client_core::ImeCompositionGuard` so Japanese/English IME composition
/// never misfires Enter-to-submit, while preserving `Shift+Enter` newlines.
#[derive(Debug, Clone, Default)]
pub struct DesktopImeController {
    pub guard: ImeCompositionGuard,
    pub active_preedit: String,
    pub ime_enabled: bool,
}

impl DesktopImeController {
    pub fn new() -> Self {
        Self::default()
    }

    #[allow(deprecated)]
    pub fn process_egui_events(&mut self, events: &[egui::Event], now_ms: u64) -> ImeFrameOutcome {
        let mut outcome = ImeFrameOutcome::default();
        for event in events {
            if let egui::Event::Ime(ime_ev) = event {
                match ime_ev {
                    egui::ImeEvent::Enabled => {
                        self.ime_enabled = true;
                    }
                    egui::ImeEvent::Preedit {
                        text,
                        active_range_chars: _,
                    } => {
                        if text.is_empty() {
                            if !self.active_preedit.is_empty() || self.guard.is_composing {
                                self.active_preedit.clear();
                                self.guard.on_composition_end(now_ms);
                                outcome.composition_ended = true;
                            }
                        } else {
                            self.active_preedit = text.clone();
                            self.guard.on_composition_start();
                            outcome.composition_started = true;
                        }
                    }
                    egui::ImeEvent::Commit(text) => {
                        self.active_preedit.clear();
                        self.guard.on_composition_end(now_ms);
                        outcome.composition_ended = true;
                        if !text.is_empty() {
                            outcome.committed_text = Some(text.clone());
                        }
                    }
                    egui::ImeEvent::Disabled => {
                        self.ime_enabled = false;
                        self.active_preedit.clear();
                        if self.guard.is_composing {
                            self.guard.on_composition_end(now_ms);
                            outcome.composition_ended = true;
                        }
                    }
                    egui::ImeEvent::DeleteSurrounding { .. } => {}
                }
            }
        }
        outcome.preedit_active = self.guard.is_composing || !self.active_preedit.is_empty();
        outcome
    }

    /// Returns `true` only when Enter was pressed without Shift AND IME composition
    /// is neither active nor within the post-commit grace window.
    #[must_use]
    pub fn should_submit_on_enter(
        &self,
        enter_pressed: bool,
        modifiers: &egui::Modifiers,
        now_ms: u64,
    ) -> bool {
        if !enter_pressed {
            return false;
        }
        // Shift+Enter inserts a newline in multiline composer.
        if modifiers.shift {
            return false;
        }
        if !self.active_preedit.is_empty() {
            return false;
        }
        !self.guard.should_suppress_enter_submit(now_ms)
    }
}

/// Extracts keyboard navigation shortcuts from `egui::Event`s.
pub fn extract_keyboard_nav(
    events: &[egui::Event],
    composer_focused: bool,
) -> Vec<KeyboardNavCommand> {
    let mut cmds = Vec::new();
    for event in events {
        if let egui::Event::Key {
            key,
            pressed: true,
            modifiers,
            ..
        } = event
        {
            let primary_mod = modifiers.ctrl || modifiers.command;
            match key {
                egui::Key::K if primary_mod => cmds.push(KeyboardNavCommand::ToggleHistory),
                egui::Key::N if primary_mod => cmds.push(KeyboardNavCommand::NewChat),
                egui::Key::Escape => cmds.push(KeyboardNavCommand::CloseOverlayOrPanel),
                egui::Key::ArrowUp if !composer_focused && modifiers.alt => {
                    cmds.push(KeyboardNavCommand::SelectPrevItem);
                }
                egui::Key::ArrowDown if !composer_focused && modifiers.alt => {
                    cmds.push(KeyboardNavCommand::SelectNextItem);
                }
                _ => {}
            }
        }
    }
    cmds
}

pub fn collect_dropped_attachments(
    dropped_files: &[egui::DroppedFileHandle],
) -> Vec<DroppedAttachmentInput> {
    let mut out = Vec::new();
    for file in dropped_files {
        if let Ok(loaded) = load_attachment_from_path(file.path()) {
            out.push(loaded);
        }
    }
    out
}

pub const MAX_DESKTOP_ATTACHMENT_BYTES: u64 = 25 * 1024 * 1024;

pub fn load_attachment_from_path(path: &std::path::Path) -> Result<DroppedAttachmentInput, String> {
    let meta = std::fs::metadata(path).map_err(|e| format!("Failed to stat file: {e}"))?;
    if meta.len() > MAX_DESKTOP_ATTACHMENT_BYTES {
        return Err(format!(
            "Attachment exceeds maximum allowed size ({} > {} bytes)",
            meta.len(),
            MAX_DESKTOP_ATTACHMENT_BYTES
        ));
    }
    let bytes = std::fs::read(path).map_err(|e| format!("Failed to read file: {e}"))?;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("attachment.bin")
        .to_string();
    let media_type = guess_media_type(&file_name);
    Ok(DroppedAttachmentInput {
        file_name,
        media_type,
        bytes,
        source_path: Some(path.to_path_buf()),
    })
}

pub fn guess_media_type(file_name: &str) -> String {
    let lower = file_name.to_ascii_lowercase();
    if lower.ends_with(".png") {
        "image/png".to_string()
    } else if lower.ends_with(".jpg") || lower.ends_with(".jpeg") {
        "image/jpeg".to_string()
    } else if lower.ends_with(".webp") {
        "image/webp".to_string()
    } else if lower.ends_with(".pdf") {
        "application/pdf".to_string()
    } else if lower.ends_with(".json") {
        "application/json".to_string()
    } else if lower.ends_with(".md") {
        "text/markdown".to_string()
    } else if lower.ends_with(".txt") || lower.ends_with(".log") || lower.ends_with(".rs") {
        "text/plain".to_string()
    } else {
        "application/octet-stream".to_string()
    }
}

pub fn copy_to_clipboard(ctx: &egui::Context, text: &str) {
    ctx.copy_text(text.to_owned());
}

pub fn attach_accesskit_label(
    response: &egui::Response,
    role: egui::Role,
    enabled: bool,
    label: &str,
) {
    response.widget_info(|| egui::WidgetInfo::labeled(role, enabled, label.to_owned()));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[allow(deprecated)]
    fn ime_preedit_suppresses_enter_submit_and_allows_shift_enter_newline() {
        let mut ime = DesktopImeController::new();
        let no_mod = egui::Modifiers::NONE;
        let shift_mod = egui::Modifiers {
            shift: true,
            ..Default::default()
        };

        // 1. Before IME: Enter submits, Shift+Enter does not.
        assert!(ime.should_submit_on_enter(true, &no_mod, 1000));
        assert!(!ime.should_submit_on_enter(true, &shift_mod, 1000));

        // 2. IME Enabled + Preedit("にほんご") -> Enter MUST be suppressed.
        let out = ime.process_egui_events(
            &[
                egui::Event::Ime(egui::ImeEvent::Enabled),
                egui::Event::Ime(egui::ImeEvent::Preedit {
                    text: "にほんご".to_string(),
                    active_range_chars: None,
                }),
            ],
            1100,
        );
        assert!(out.composition_started);
        assert!(out.preedit_active);
        assert!(!ime.should_submit_on_enter(true, &no_mod, 1105));

        // 3. IME Commit("日本語") -> still suppressed within grace window (50ms).
        let out_commit = ime.process_egui_events(
            &[egui::Event::Ime(egui::ImeEvent::Commit(
                "日本語".to_string(),
            ))],
            1120,
        );
        assert!(out_commit.composition_ended);
        assert_eq!(out_commit.committed_text.as_deref(), Some("日本語"));
        assert!(!ime.should_submit_on_enter(true, &no_mod, 1140));

        // 4. After grace window elapses -> Enter submits again, Shift+Enter still does not.
        assert!(ime.should_submit_on_enter(true, &no_mod, 1200));
        assert!(!ime.should_submit_on_enter(true, &shift_mod, 1200));
    }

    #[test]
    fn keyboard_nav_extracts_shortcuts_and_attachment_loader_reads_bytes() {
        let events = vec![
            egui::Event::Key {
                key: egui::Key::K,
                physical_key: None,
                pressed: true,
                repeat: false,
                modifiers: egui::Modifiers {
                    ctrl: true,
                    ..Default::default()
                },
            },
            egui::Event::Key {
                key: egui::Key::Escape,
                physical_key: None,
                pressed: true,
                repeat: false,
                modifiers: egui::Modifiers::NONE,
            },
        ];
        let cmds = extract_keyboard_nav(&events, true);
        assert_eq!(
            cmds,
            vec![
                KeyboardNavCommand::ToggleHistory,
                KeyboardNavCommand::CloseOverlayOrPanel
            ]
        );

        let tmp =
            std::env::temp_dir().join(format!("ime_clipboard_test_{}.md", std::process::id()));
        std::fs::write(&tmp, b"# Hello").unwrap();
        let loaded = load_attachment_from_path(&tmp).unwrap();
        assert!(loaded.file_name.ends_with(".md"));
        assert_eq!(loaded.media_type, "text/markdown");
        assert_eq!(loaded.bytes, b"# Hello");
        let _ = std::fs::remove_file(&tmp);
    }
}
