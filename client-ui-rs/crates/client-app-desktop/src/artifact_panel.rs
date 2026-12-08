use client_render_egui::to_color32;
use client_theme::ProtectedShellInvariants;
use egui::{CornerRadius, Frame, Margin, RichText, Stroke};
use serde::{Deserialize, Serialize};
use std::fmt;
use std::path::PathBuf;

pub const DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES: u64 = 10 * 1024 * 1024; // 10 MiB
pub const DEFAULT_MAX_ARTIFACT_DOWNLOAD_BYTES: u64 = 100 * 1024 * 1024; // 100 MiB
pub const MAX_SAFE_TEXT_PREVIEW_CHARS: usize = 32 * 1024;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ArtifactProjection {
    PlainText {
        text: String,
        truncated: bool,
    },
    Code {
        language: String,
        source: String,
        truncated: bool,
    },
    Markdown {
        heading_count: usize,
        line_count: usize,
        preview_text: String,
        truncated: bool,
    },
    ImageMetadata {
        mime_type: String,
        byte_length: u64,
        width: Option<u32>,
        height: Option<u32>,
        sha256: Option<String>,
    },
    IsolatedHtmlNotice {
        mime_type: String,
        byte_length: u64,
        safe_text_excerpt: String,
        notice: String,
    },
    TooLarge {
        byte_length: u64,
        max_bytes: u64,
    },
    UnsupportedBinary {
        mime_type: String,
        byte_length: u64,
    },
}

impl ArtifactProjection {
    #[must_use]
    pub const fn executes_raw_html_or_js(&self) -> bool {
        false
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArtifactPanelItem {
    pub artifact_id: String,
    pub file_name: String,
    pub mime_type: String,
    pub byte_length: u64,
    pub sha256: Option<String>,
    pub projection: Option<ArtifactProjection>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArtifactDownloadPolicy {
    pub max_download_bytes: u64,
    pub authorized: bool,
    pub auth_denial_reason: Option<String>,
}

impl Default for ArtifactDownloadPolicy {
    fn default() -> Self {
        Self {
            max_download_bytes: DEFAULT_MAX_ARTIFACT_DOWNLOAD_BYTES,
            authorized: false,
            auth_denial_reason: Some("authentication required".to_string()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArtifactDownloadIntent {
    pub artifact_id: String,
    pub file_name: String,
    pub mime_type: String,
    pub byte_length: u64,
    pub requires_user_save_dialog: bool,
    pub confirmed_destination: Option<PathBuf>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArtifactDownloadError {
    Unauthorized(String),
    ExceedsMaxSize { byte_length: u64, max_bytes: u64 },
    DestinationConfirmationRequired,
}

impl fmt::Display for ArtifactDownloadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unauthorized(reason) => write!(f, "download unauthorized: {reason}"),
            Self::ExceedsMaxSize {
                byte_length,
                max_bytes,
            } => write!(
                f,
                "artifact size {byte_length} bytes exceeds download limit {max_bytes} bytes"
            ),
            Self::DestinationConfirmationRequired => {
                write!(f, "user must select and confirm a destination path")
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArtifactPanelAction {
    SelectArtifact {
        artifact_id: String,
    },
    RequestPreview {
        artifact_id: String,
    },
    RequestDownloadSaveDialog {
        artifact_id: String,
        file_name: String,
        byte_length: u64,
    },
    ConfirmedDownload(ArtifactDownloadIntent),
    OpenIsolatedViewer {
        artifact_id: String,
    },
}

#[derive(Debug, Clone)]
pub struct ArtifactPanelState {
    pub artifacts: Vec<ArtifactPanelItem>,
    pub selected_artifact_id: Option<String>,
    pub max_preview_bytes: u64,
    pub download_policy: ArtifactDownloadPolicy,
    pub pending_save_destination: Option<PathBuf>,
    pub last_download_error: Option<String>,
}

impl Default for ArtifactPanelState {
    fn default() -> Self {
        Self {
            artifacts: Vec::new(),
            selected_artifact_id: None,
            max_preview_bytes: DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES,
            download_policy: ArtifactDownloadPolicy::default(),
            pending_save_destination: None,
            last_download_error: None,
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct ArtifactPanelTelemetry {
    pub actions: Vec<ArtifactPanelAction>,
    pub rendered_artifact_count: usize,
    pub isolated_html_notice_shown: bool,
    pub too_large_notice_shown: bool,
    pub download_button_enabled: bool,
}

#[must_use]
pub fn is_active_html_or_script(file_name: &str, mime_type: &str) -> bool {
    let mime = mime_type.trim().to_ascii_lowercase();
    let name = file_name.trim().to_ascii_lowercase();
    matches!(
        mime.as_str(),
        "text/html"
            | "application/xhtml+xml"
            | "text/javascript"
            | "application/javascript"
            | "image/svg+xml"
    ) || name.ends_with(".html")
        || name.ends_with(".htm")
        || name.ends_with(".xhtml")
        || name.ends_with(".js")
        || name.ends_with(".mjs")
        || name.ends_with(".svg")
}

#[must_use]
pub fn project_artifact_safely(
    file_name: &str,
    mime_type: &str,
    bytes: &[u8],
    total_byte_length: u64,
    max_preview_bytes: u64,
    sha256: Option<&str>,
) -> ArtifactProjection {
    let observed_len = total_byte_length.max(bytes.len() as u64);
    if observed_len > max_preview_bytes {
        return ArtifactProjection::TooLarge {
            byte_length: observed_len,
            max_bytes: max_preview_bytes,
        };
    }

    if is_active_html_or_script(file_name, mime_type) {
        let (excerpt, _) = bounded_utf8_preview(bytes, 4096);
        return ArtifactProjection::IsolatedHtmlNotice {
            mime_type: mime_type.to_string(),
            byte_length: observed_len,
            safe_text_excerpt: excerpt,
            notice: "Raw HTML/JS execution is strictly disabled in native UI. Safe plain-text excerpt shown; use an isolated sandbox viewer to inspect rendered output.".to_string(),
        };
    }

    let mime_lower = mime_type.trim().to_ascii_lowercase();
    let name_lower = file_name.trim().to_ascii_lowercase();

    if mime_lower.starts_with("image/") {
        let dims = parse_basic_image_dims(bytes);
        return ArtifactProjection::ImageMetadata {
            mime_type: mime_type.to_string(),
            byte_length: observed_len,
            width: dims.map(|d| d.0),
            height: dims.map(|d| d.1),
            sha256: sha256.map(str::to_string),
        };
    }

    if mime_lower == "text/markdown"
        || name_lower.ends_with(".md")
        || name_lower.ends_with(".markdown")
    {
        let (preview_text, truncated) = bounded_utf8_preview(bytes, MAX_SAFE_TEXT_PREVIEW_CHARS);
        let heading_count = preview_text
            .lines()
            .filter(|l| l.trim_start().starts_with('#'))
            .count();
        let line_count = preview_text.lines().count();
        return ArtifactProjection::Markdown {
            heading_count,
            line_count,
            preview_text,
            truncated,
        };
    }

    if let Some(lang) = detect_code_language(&name_lower, &mime_lower) {
        let (source, truncated) = bounded_utf8_preview(bytes, MAX_SAFE_TEXT_PREVIEW_CHARS);
        return ArtifactProjection::Code {
            language: lang.to_string(),
            source,
            truncated,
        };
    }

    if mime_lower.starts_with("text/")
        || name_lower.ends_with(".txt")
        || name_lower.ends_with(".log")
    {
        let (text, truncated) = bounded_utf8_preview(bytes, MAX_SAFE_TEXT_PREVIEW_CHARS);
        return ArtifactProjection::PlainText { text, truncated };
    }

    ArtifactProjection::UnsupportedBinary {
        mime_type: mime_type.to_string(),
        byte_length: observed_len,
    }
}

pub fn validate_download_intent(
    item: &ArtifactPanelItem,
    policy: &ArtifactDownloadPolicy,
    confirmed_destination: Option<PathBuf>,
) -> Result<ArtifactDownloadIntent, ArtifactDownloadError> {
    if !policy.authorized {
        return Err(ArtifactDownloadError::Unauthorized(
            policy
                .auth_denial_reason
                .clone()
                .unwrap_or_else(|| "session not authorized".to_string()),
        ));
    }
    if item.byte_length > policy.max_download_bytes {
        return Err(ArtifactDownloadError::ExceedsMaxSize {
            byte_length: item.byte_length,
            max_bytes: policy.max_download_bytes,
        });
    }
    let dest =
        confirmed_destination.ok_or(ArtifactDownloadError::DestinationConfirmationRequired)?;
    if dest.as_os_str().is_empty() {
        return Err(ArtifactDownloadError::DestinationConfirmationRequired);
    }
    Ok(ArtifactDownloadIntent {
        artifact_id: item.artifact_id.clone(),
        file_name: item.file_name.clone(),
        mime_type: item.mime_type.clone(),
        byte_length: item.byte_length,
        requires_user_save_dialog: true,
        confirmed_destination: Some(dest),
    })
}

fn bounded_utf8_preview(bytes: &[u8], max_chars: usize) -> (String, bool) {
    let text = String::from_utf8_lossy(bytes);
    let mut out = String::new();
    for (idx, ch) in text.chars().enumerate() {
        if idx >= max_chars {
            return (out, true);
        }
        out.push(ch);
    }
    (out, false)
}

fn detect_code_language<'a>(name_lower: &str, mime_lower: &str) -> Option<&'a str> {
    if name_lower.ends_with(".rs") {
        Some("rust")
    } else if name_lower.ends_with(".py") {
        Some("python")
    } else if name_lower.ends_with(".ts") || name_lower.ends_with(".tsx") {
        Some("typescript")
    } else if name_lower.ends_with(".json") || mime_lower == "application/json" {
        Some("json")
    } else if name_lower.ends_with(".toml") {
        Some("toml")
    } else if name_lower.ends_with(".yaml") || name_lower.ends_with(".yml") {
        Some("yaml")
    } else {
        None
    }
}

fn parse_basic_image_dims(bytes: &[u8]) -> Option<(u32, u32)> {
    if bytes.len() >= 24 && bytes.starts_with(b"\x89PNG\r\n\x1a\n") && &bytes[12..16] == b"IHDR" {
        let w = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
        let h = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
        return Some((w, h));
    }
    None
}

pub fn render_artifact_panel(
    ui: &mut egui::Ui,
    state: &ArtifactPanelState,
    invariants: &ProtectedShellInvariants,
) -> ArtifactPanelTelemetry {
    let mut telemetry = ArtifactPanelTelemetry::default();
    let pal = invariants.palette;

    ui.heading("Artifacts (Typed Safe Preview & Download)");
    ui.label(format!("Preview cap: {} bytes", state.max_preview_bytes));
    if state.artifacts.is_empty() {
        ui.label("No artifacts available.");
        return telemetry;
    }

    ui.horizontal_wrapped(|ui| {
        for item in &state.artifacts {
            telemetry.rendered_artifact_count += 1;
            let selected = state.selected_artifact_id.as_deref() == Some(item.artifact_id.as_str());
            if ui
                .selectable_label(
                    selected,
                    format!("{} ({} B)", item.file_name, item.byte_length),
                )
                .clicked()
            {
                telemetry.actions.push(ArtifactPanelAction::SelectArtifact {
                    artifact_id: item.artifact_id.clone(),
                });
            }
        }
    });

    let selected = state
        .selected_artifact_id
        .as_deref()
        .and_then(|id| state.artifacts.iter().find(|a| a.artifact_id == id))
        .or_else(|| state.artifacts.first());

    if let Some(item) = selected {
        ui.add_space(6.0);
        ui.label(format!(
            "File: {} | MIME: {} | Size: {} bytes",
            item.file_name, item.mime_type, item.byte_length
        ));

        match &item.projection {
            None => {
                if ui.button("Load Safe Preview").clicked() {
                    telemetry.actions.push(ArtifactPanelAction::RequestPreview {
                        artifact_id: item.artifact_id.clone(),
                    });
                }
            }
            Some(ArtifactProjection::PlainText { text, truncated }) => {
                ui.monospace(text);
                if *truncated {
                    ui.label("(Preview truncated)");
                }
            }
            Some(ArtifactProjection::Code {
                language,
                source,
                truncated,
            }) => {
                ui.label(format!("Language: {language}"));
                ui.monospace(source);
                if *truncated {
                    ui.label("(Code preview truncated)");
                }
            }
            Some(ArtifactProjection::Markdown {
                heading_count,
                line_count,
                preview_text,
                truncated,
            }) => {
                ui.label(format!(
                    "Markdown ({heading_count} headings, {line_count} lines)"
                ));
                ui.monospace(preview_text);
                if *truncated {
                    ui.label("(Markdown preview truncated)");
                }
            }
            Some(ArtifactProjection::ImageMetadata {
                mime_type,
                byte_length,
                width,
                height,
                sha256,
            }) => {
                ui.label(format!(
                    "Image Metadata: {mime_type}, {byte_length} bytes, dims={:?}x{:?}, sha256={}",
                    width,
                    height,
                    sha256.as_deref().unwrap_or("n/a")
                ));
            }
            Some(ArtifactProjection::IsolatedHtmlNotice {
                mime_type,
                byte_length,
                safe_text_excerpt,
                notice,
            }) => {
                telemetry.isolated_html_notice_shown = true;
                Frame::new()
                    .fill(to_color32(pal.shell_bg))
                    .stroke(Stroke::new(1.5, to_color32(pal.focus_ring)))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(8, 6))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new(notice)
                                .strong()
                                .color(to_color32(pal.shell_text)),
                        );
                        ui.label(format!("MIME: {mime_type} ({byte_length} bytes)"));
                        ui.monospace(safe_text_excerpt);
                        if ui.button("Open in Isolated Viewer").clicked() {
                            telemetry
                                .actions
                                .push(ArtifactPanelAction::OpenIsolatedViewer {
                                    artifact_id: item.artifact_id.clone(),
                                });
                        }
                    });
            }
            Some(ArtifactProjection::TooLarge {
                byte_length,
                max_bytes,
            }) => {
                telemetry.too_large_notice_shown = true;
                ui.label(format!(
                    "Preview disabled: {byte_length} bytes exceeds preview limit ({max_bytes} bytes)."
                ));
            }
            Some(ArtifactProjection::UnsupportedBinary {
                mime_type,
                byte_length,
            }) => {
                ui.label(format!(
                    "Binary artifact ({mime_type}, {byte_length} bytes) — preview not available."
                ));
            }
        }

        ui.add_space(6.0);
        let size_ok = item.byte_length <= state.download_policy.max_download_bytes;
        let can_request_download = state.download_policy.authorized && size_ok;
        telemetry.download_button_enabled = can_request_download;

        if !state.download_policy.authorized {
            ui.label(format!(
                "Download locked: {}",
                state
                    .download_policy
                    .auth_denial_reason
                    .as_deref()
                    .unwrap_or("unauthorized")
            ));
        } else if !size_ok {
            ui.label(format!(
                "Download blocked: {} bytes exceeds max download limit ({} bytes).",
                item.byte_length, state.download_policy.max_download_bytes
            ));
        } else {
            ui.horizontal(|ui| {
                if ui.button("Choose Save Location & Download...").clicked() {
                    telemetry
                        .actions
                        .push(ArtifactPanelAction::RequestDownloadSaveDialog {
                            artifact_id: item.artifact_id.clone(),
                            file_name: item.file_name.clone(),
                            byte_length: item.byte_length,
                        });
                }
                if let Some(dest) = &state.pending_save_destination
                    && ui
                        .button(format!("Confirm Save to {}", dest.display()))
                        .clicked()
                    && let Ok(intent) =
                        validate_download_intent(item, &state.download_policy, Some(dest.clone()))
                {
                    telemetry
                        .actions
                        .push(ArtifactPanelAction::ConfirmedDownload(intent));
                }
            });
        }

        if let Some(err) = &state.last_download_error {
            ui.label(format!("Download error: {err}"));
        }
    }

    telemetry
}
