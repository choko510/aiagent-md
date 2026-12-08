use client_render_egui::to_color32;
use client_theme::{ProtectedShellInvariants, ThemeSnapshot, sha256::sha256_hex};
use client_transport::{
    ProductClient, StudioGenerateRequest, StudioGenerateResponse, StudioLifecycleRequest,
    StudioPreviewRequest, StudioPreviewResponse, StudioReleaseActionResponse, StudioReleaseDto,
    StudioRollbackRequest, StudioStateDto, TransportError,
};
use egui::{CornerRadius, Frame, Margin, Rect, RichText, Stroke};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

pub const DEFAULT_MAX_REPAIR_ATTEMPTS: u8 = 3;
pub const TEMPLATE_FALLBACK_LABEL: &str = "テンプレート生成（LLM 未使用）";
pub const READ_ONLY_PREVIEW_NOTICE: &str =
    "READ-ONLY PREVIEW — 承認前（未承認）のため提案された Space / Channel は永続化されません";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub enum StudioPackageKind {
    #[default]
    ClientTheme,
    UiWidget,
}

impl StudioPackageKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ClientTheme => "client_theme",
            Self::UiWidget => "ui_widget",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::ClientTheme => "Client Theme (Tier 1)",
            Self::UiWidget => "UI Widget (Tier 2)",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub enum IrGenerationPhase {
    #[default]
    Idle,
    Generating,
    Repairing {
        attempt: u8,
        max_attempts: u8,
    },
    Ready,
    BudgetExhausted,
    Failed(String),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BoundedIrProgress {
    pub phase: IrGenerationPhase,
    pub repair_attempts: u8,
    pub max_repair_attempts: u8,
    pub last_error: Option<String>,
}

impl Default for BoundedIrProgress {
    fn default() -> Self {
        Self {
            phase: IrGenerationPhase::Idle,
            repair_attempts: 0,
            max_repair_attempts: DEFAULT_MAX_REPAIR_ATTEMPTS,
            last_error: None,
        }
    }
}

impl BoundedIrProgress {
    pub fn begin_generation(&mut self) {
        self.phase = IrGenerationPhase::Generating;
        self.repair_attempts = 0;
        self.last_error = None;
    }

    pub fn record_repair_attempt(
        &mut self,
        error: impl Into<String>,
    ) -> Result<u8, StudioPanelError> {
        let err_msg = error.into();
        if self.repair_attempts >= self.max_repair_attempts {
            self.phase = IrGenerationPhase::BudgetExhausted;
            self.last_error = Some(err_msg);
            return Err(StudioPanelError::RepairBudgetExhausted {
                max_attempts: self.max_repair_attempts,
            });
        }
        self.repair_attempts += 1;
        self.phase = IrGenerationPhase::Repairing {
            attempt: self.repair_attempts,
            max_attempts: self.max_repair_attempts,
        };
        self.last_error = Some(err_msg);
        Ok(self.repair_attempts)
    }

    pub fn mark_ready(&mut self) {
        self.phase = IrGenerationPhase::Ready;
        self.last_error = None;
    }

    pub fn mark_failed(&mut self, error: impl Into<String>) {
        let msg = error.into();
        self.phase = IrGenerationPhase::Failed(msg.clone());
        self.last_error = Some(msg);
    }

    pub fn status_text(&self) -> String {
        match &self.phase {
            IrGenerationPhase::Idle => "待機中 (Idle)".to_string(),
            IrGenerationPhase::Generating => "生成中 (Generating bounded IR)...".to_string(),
            IrGenerationPhase::Repairing {
                attempt,
                max_attempts,
            } => format!("修復中 (Repair attempt {attempt}/{max_attempts})"),
            IrGenerationPhase::Ready => format!(
                "準備完了 (Ready, repairs: {}/{})",
                self.repair_attempts, self.max_repair_attempts
            ),
            IrGenerationPhase::BudgetExhausted => format!(
                "修復上限到達 (Budget exhausted: {}/{})",
                self.repair_attempts, self.max_repair_attempts
            ),
            IrGenerationPhase::Failed(err) => format!("失敗 (Failed): {err}"),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StudioPanelError {
    ApprovalRequired,
    ReauthRequired,
    InvalidReleaseId,
    DigestMismatch { expected: String, actual: String },
    RepairBudgetExhausted { max_attempts: u8 },
    Transport(String),
}

impl fmt::Display for StudioPanelError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ApprovalRequired => {
                write!(f, "Explicit approval is required before persistence")
            }
            Self::ReauthRequired => {
                write!(f, "confirm_reauth=true is required for Studio rollback")
            }
            Self::InvalidReleaseId => write!(f, "release_id must not be empty"),
            Self::DigestMismatch { expected, actual } => {
                write!(
                    f,
                    "SHA-256 digest mismatch: expected {expected}, got {actual}"
                )
            }
            Self::RepairBudgetExhausted { max_attempts } => {
                write!(
                    f,
                    "Bounded IR repair budget exhausted ({max_attempts} attempts)"
                )
            }
            Self::Transport(msg) => write!(f, "Studio Gateway RPC error: {msg}"),
        }
    }
}

impl std::error::Error for StudioPanelError {}

impl From<TransportError> for StudioPanelError {
    fn from(value: TransportError) -> Self {
        Self::Transport(value.to_string())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum StudioCommand {
    RefreshState,
    Generate(StudioGenerateRequest),
    Preview(StudioPreviewRequest),
    Approve {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Install {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Activate {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Revoke {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Rollback {
        confirm_reauth: bool,
        target_release_id: Option<String>,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub enum StudioCommandOutcome {
    StateRefreshed(Box<StudioStateDto>),
    Generated(StudioGenerateResponse),
    Previewed(StudioPreviewResponse),
    Approved(StudioReleaseActionResponse),
    Installed(StudioReleaseActionResponse),
    Activated(StudioReleaseActionResponse),
    Revoked(StudioReleaseActionResponse),
    RolledBack(StudioReleaseActionResponse),
}

pub trait StudioGatewayClient {
    fn get_studio_state(&self) -> Result<StudioStateDto, TransportError>;
    fn studio_generate(
        &self,
        req: &StudioGenerateRequest,
    ) -> Result<StudioGenerateResponse, TransportError>;
    fn studio_preview(
        &self,
        req: &StudioPreviewRequest,
    ) -> Result<StudioPreviewResponse, TransportError>;
    fn studio_approve(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError>;
    fn studio_install(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError>;
    fn studio_activate(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError>;
    fn studio_revoke(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError>;
    fn studio_rollback(
        &self,
        req: &StudioRollbackRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError>;
}

impl StudioGatewayClient for ProductClient {
    fn get_studio_state(&self) -> Result<StudioStateDto, TransportError> {
        ProductClient::get_studio_state(self)
    }

    fn studio_generate(
        &self,
        req: &StudioGenerateRequest,
    ) -> Result<StudioGenerateResponse, TransportError> {
        ProductClient::studio_generate(self, req)
    }

    fn studio_preview(
        &self,
        req: &StudioPreviewRequest,
    ) -> Result<StudioPreviewResponse, TransportError> {
        ProductClient::studio_preview(self, req)
    }

    fn studio_approve(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        ProductClient::studio_approve(self, release_id, req)
    }

    fn studio_install(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        ProductClient::studio_install(self, release_id, req)
    }

    fn studio_activate(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        ProductClient::studio_activate(self, release_id, req)
    }

    fn studio_revoke(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        ProductClient::studio_revoke(self, release_id, req)
    }

    fn studio_rollback(
        &self,
        req: &StudioRollbackRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        ProductClient::studio_rollback(self, req)
    }
}

/// Executes a `StudioCommand` against the #166 Gateway RPC endpoints (`/v1/ui/studio/*`).
/// Enforces fail-closed client guards before issuing network calls (e.g. `confirm_reauth` on rollback).
pub fn execute_studio_command<C: StudioGatewayClient + ?Sized>(
    client: &C,
    cmd: &StudioCommand,
) -> Result<StudioCommandOutcome, StudioPanelError> {
    match cmd {
        StudioCommand::RefreshState => Ok(StudioCommandOutcome::StateRefreshed(Box::new(
            client.get_studio_state()?,
        ))),
        StudioCommand::Generate(req) => Ok(StudioCommandOutcome::Generated(
            client.studio_generate(req)?,
        )),
        StudioCommand::Preview(req) => {
            Ok(StudioCommandOutcome::Previewed(client.studio_preview(req)?))
        }
        StudioCommand::Approve {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioPanelError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            Ok(StudioCommandOutcome::Approved(
                client.studio_approve(release_id, &req)?,
            ))
        }
        StudioCommand::Install {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioPanelError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            Ok(StudioCommandOutcome::Installed(
                client.studio_install(release_id, &req)?,
            ))
        }
        StudioCommand::Activate {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioPanelError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            Ok(StudioCommandOutcome::Activated(
                client.studio_activate(release_id, &req)?,
            ))
        }
        StudioCommand::Revoke {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioPanelError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            Ok(StudioCommandOutcome::Revoked(
                client.studio_revoke(release_id, &req)?,
            ))
        }
        StudioCommand::Rollback {
            confirm_reauth,
            target_release_id,
        } => {
            if !*confirm_reauth {
                return Err(StudioPanelError::ReauthRequired);
            }
            let req = StudioRollbackRequest {
                confirm_reauth: true,
                target_release_id: target_release_id.clone(),
            };
            Ok(StudioCommandOutcome::RolledBack(
                client.studio_rollback(&req)?,
            ))
        }
    }
}

/// Returns `true` when the generation response came from a template fallback rather than an LLM.
pub fn is_template_fallback(resp: &StudioGenerateResponse) -> bool {
    !resp.ai_generated
        || resp.generation_mode.as_deref() == Some("template")
        || resp.fallback_reason.is_some()
}

/// Produces an honest provenance label. Template fallbacks are explicitly labeled
/// `"テンプレート生成（LLM 未使用）"` and never spoof an LLM model.
pub fn generation_provenance_label(resp: &StudioGenerateResponse) -> String {
    if is_template_fallback(resp) {
        match resp
            .fallback_reason
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(reason) => format!("{TEMPLATE_FALLBACK_LABEL}: {reason}"),
            None => TEMPLATE_FALLBACK_LABEL.to_string(),
        }
    } else {
        let model = resp
            .model_used
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("llm");
        format!("LLM 生成 ({model})")
    }
}

/// Computes the canonical SHA-256 hex digest of a JSON artifact, or returns the server-supplied digest.
pub fn resolve_release_sha256(release: &StudioReleaseDto) -> String {
    if let Some(sha) = release
        .artifact_sha256
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return sha.to_string();
    }
    let serialized = serde_json::to_vec(&release.artifact).unwrap_or_default();
    sha256_hex(&serialized)
}

pub fn verify_release_digest(
    release: &StudioReleaseDto,
    expected_sha256: &str,
) -> Result<(), StudioPanelError> {
    let actual = resolve_release_sha256(release);
    if actual != expected_sha256 {
        return Err(StudioPanelError::DigestMismatch {
            expected: expected_sha256.to_string(),
            actual,
        });
    }
    Ok(())
}

#[derive(Debug, Clone, Default)]
pub struct StudioPanelTelemetry {
    pub emitted_commands: Vec<StudioCommand>,
    pub rendered_digest_text: Option<String>,
    pub rendered_provenance_label: Option<String>,
    pub rendered_preview_read_only_badge: bool,
    pub rendered_lkg_badge: bool,
    pub quarantine_count: usize,
    pub rollback_dialog_open: bool,
    pub approve_button_rect: Option<Rect>,
    pub rollback_button_rect: Option<Rect>,
}

pub struct StudioPanelState {
    pub studio_state: StudioStateDto,
    pub prompt_input: String,
    pub package_kind: StudioPackageKind,
    pub model_input: String,
    pub generation_mode_input: String,
    pub preview_space_id_input: String,
    pub ir_progress: BoundedIrProgress,
    pub last_generate: Option<StudioGenerateResponse>,
    pub last_preview: Option<StudioPreviewResponse>,
    pub persisted_spaces: Vec<String>,
    pub persisted_channels: Vec<String>,
    pub proposal_approved: bool,
    pub proposal_persisted: bool,
    pub rollback_dialog_open: bool,
    pub rollback_confirm_reauth_checked: bool,
    pub rollback_target_release_id: String,
    pub status_banner: Option<String>,
    pub error_banner: Option<String>,
}

impl Default for StudioPanelState {
    fn default() -> Self {
        Self {
            studio_state: StudioStateDto::default(),
            prompt_input: String::new(),
            package_kind: StudioPackageKind::ClientTheme,
            model_input: String::new(),
            generation_mode_input: "auto".to_string(),
            preview_space_id_input: String::new(),
            ir_progress: BoundedIrProgress::default(),
            last_generate: None,
            last_preview: None,
            persisted_spaces: Vec::new(),
            persisted_channels: Vec::new(),
            proposal_approved: false,
            proposal_persisted: false,
            rollback_dialog_open: false,
            rollback_confirm_reauth_checked: false,
            rollback_target_release_id: String::new(),
            status_banner: None,
            error_banner: None,
        }
    }
}

impl StudioPanelState {
    pub fn apply_generate_response(&mut self, resp: StudioGenerateResponse) {
        self.ir_progress.mark_ready();
        self.proposal_approved = false;
        self.proposal_persisted = false;
        self.status_banner = Some(generation_provenance_label(&resp));
        self.error_banner = None;
        self.last_generate = Some(resp);
    }

    /// Stores a read-only space/channel proposal preview.
    /// Invariant: NEVER mutates `persisted_spaces` or `persisted_channels` before explicit approval.
    pub fn apply_preview_response(&mut self, resp: StudioPreviewResponse) {
        self.proposal_approved = false;
        self.proposal_persisted = false;
        self.last_preview = Some(resp);
        self.error_banner = None;
        self.status_banner = Some(READ_ONLY_PREVIEW_NOTICE.to_string());
    }

    pub fn can_persist_proposal(&self) -> bool {
        self.proposal_approved && !self.proposal_persisted
    }

    /// Explicitly marks the current preview proposal as approved after user confirmation.
    pub fn approve_preview_proposal(&mut self) {
        if self.last_preview.is_some() {
            self.proposal_approved = true;
        }
    }

    /// Persists proposed Space/Channel names ONLY if explicitly approved.
    /// Fails closed with `StudioPanelError::ApprovalRequired` if unapproved.
    pub fn persist_approved_proposal(&mut self) -> Result<(), StudioPanelError> {
        if !self.proposal_approved {
            return Err(StudioPanelError::ApprovalRequired);
        }
        let Some(preview) = &self.last_preview else {
            return Err(StudioPanelError::ApprovalRequired);
        };
        for space_name in extract_proposal_names(&preview.proposal, "spaces") {
            if !self.persisted_spaces.contains(&space_name) {
                self.persisted_spaces.push(space_name);
            }
        }
        for channel_name in extract_proposal_names(&preview.proposal, "channels") {
            if !self.persisted_channels.contains(&channel_name) {
                self.persisted_channels.push(channel_name);
            }
        }
        self.proposal_persisted = true;
        Ok(())
    }

    pub fn apply_outcome(&mut self, outcome: StudioCommandOutcome) {
        match outcome {
            StudioCommandOutcome::StateRefreshed(state) => {
                self.studio_state = *state;
            }
            StudioCommandOutcome::Generated(resp) => {
                self.apply_generate_response(resp);
            }
            StudioCommandOutcome::Previewed(resp) => {
                self.apply_preview_response(resp);
            }
            StudioCommandOutcome::Approved(action) => {
                self.update_release_from_action("承認完了 (Approved)", action);
            }
            StudioCommandOutcome::Installed(action) => {
                self.update_release_from_action("インストール完了 (Installed)", action);
            }
            StudioCommandOutcome::Activated(action) => {
                self.update_release_from_action("有効化完了 (Activated)", action);
            }
            StudioCommandOutcome::Revoked(action) => {
                self.update_release_from_action("失効完了 (Revoked)", action);
            }
            StudioCommandOutcome::RolledBack(action) => {
                self.rollback_dialog_open = false;
                self.rollback_confirm_reauth_checked = false;
                self.update_release_from_action("ロールバック完了 (Rolled back to LKG)", action);
            }
        }
    }

    fn update_release_from_action(&mut self, label: &str, action: StudioReleaseActionResponse) {
        if let Some(epoch) = action.revocation_epoch {
            self.studio_state.revocation_epoch = epoch;
        }
        if let Some(rel) = action.release {
            if let Some(gen_resp) = &mut self.last_generate {
                gen_resp.release = Some(rel.clone());
            }
            if rel.status.eq_ignore_ascii_case("active") && rel.package_kind == "client_theme" {
                self.studio_state.active_theme_release = Some(rel);
            }
        }
        self.status_banner = Some(label.to_string());
        self.error_banner = None;
    }

    pub fn render(
        &mut self,
        ui: &mut egui::Ui,
        theme: &ThemeSnapshot,
        invariants: &ProtectedShellInvariants,
    ) -> StudioPanelTelemetry {
        let mut telemetry = StudioPanelTelemetry {
            quarantine_count: self.studio_state.quarantine_events.len(),
            rollback_dialog_open: self.rollback_dialog_open,
            ..Default::default()
        };

        let surface_bg = to_color32(theme.palette.surface);
        let text_primary = to_color32(theme.palette.text);
        let text_muted = to_color32(theme.palette.muted);
        let border = to_color32(theme.palette.border);
        let pal = invariants.palette;

        ui.horizontal(|ui| {
            ui.heading(RichText::new("AI Customization Studio").color(text_primary));
            if ui.button("状態更新 (Refresh)").clicked() {
                telemetry.emitted_commands.push(StudioCommand::RefreshState);
            }
        });

        if let Some(err) = &self.error_banner {
            Frame::new()
                .fill(to_color32(pal.stop_bg))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(8, 4))
                .show(ui, |ui| {
                    ui.label(RichText::new(err).color(to_color32(pal.stop_fg)));
                });
        }
        if let Some(status) = &self.status_banner {
            Frame::new()
                .fill(to_color32(pal.auth_bg))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(8, 4))
                .show(ui, |ui| {
                    ui.label(RichText::new(status).color(to_color32(pal.auth_fg)));
                });
        }

        ui.add_space(6.0);

        // 1. Generation & Bounded IR Repair Progress
        Frame::new()
            .fill(surface_bg)
            .stroke(Stroke::new(1.0, border))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::same(10))
            .show(ui, |ui| {
                ui.label(
                    RichText::new("1. Bounded IR 生成 / プレビュー")
                        .strong()
                        .color(text_primary),
                );
                ui.horizontal(|ui| {
                    ui.selectable_value(
                        &mut self.package_kind,
                        StudioPackageKind::ClientTheme,
                        StudioPackageKind::ClientTheme.label(),
                    );
                    ui.selectable_value(
                        &mut self.package_kind,
                        StudioPackageKind::UiWidget,
                        StudioPackageKind::UiWidget.label(),
                    );
                });
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Prompt:").color(text_muted));
                    ui.text_edit_singleline(&mut self.prompt_input);
                });
                ui.horizontal(|ui| {
                    if ui.button("生成 (studio_generate)").clicked() {
                        self.ir_progress.begin_generation();
                        telemetry.emitted_commands.push(StudioCommand::Generate(
                            StudioGenerateRequest {
                                package_kind: self.package_kind.as_str().to_string(),
                                prompt: self.prompt_input.clone(),
                                generation_mode: if self.generation_mode_input.trim().is_empty() {
                                    None
                                } else {
                                    Some(self.generation_mode_input.clone())
                                },
                                model: if self.model_input.trim().is_empty() {
                                    None
                                } else {
                                    Some(self.model_input.clone())
                                },
                                requested_capabilities: Vec::new(),
                            },
                        ));
                    }
                    if ui
                        .button("Space/Channel プレビュー (studio_preview)")
                        .clicked()
                    {
                        telemetry.emitted_commands.push(StudioCommand::Preview(
                            StudioPreviewRequest {
                                prompt: self.prompt_input.clone(),
                                space_id: if self.preview_space_id_input.trim().is_empty() {
                                    None
                                } else {
                                    Some(self.preview_space_id_input.clone())
                                },
                                model: if self.model_input.trim().is_empty() {
                                    None
                                } else {
                                    Some(self.model_input.clone())
                                },
                            },
                        ));
                    }
                });
                ui.label(
                    RichText::new(format!("IR 進捗: {}", self.ir_progress.status_text()))
                        .size(12.0)
                        .color(text_muted),
                );
            });

        ui.add_space(6.0);

        // 2. Candidate Release / Provenance / SHA-256 Digest / Explicit Approval
        if let Some(gen_resp) = &self.last_generate {
            let provenance = generation_provenance_label(gen_resp);
            telemetry.rendered_provenance_label = Some(provenance.clone());

            Frame::new()
                .fill(surface_bg)
                .stroke(Stroke::new(1.0, border))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new("2. 生成候補 & SHA-256 ダイジェスト")
                            .strong()
                            .color(text_primary),
                    );
                    ui.label(RichText::new(format!("生成元: {provenance}")).color(text_primary));

                    if let Some(rel) = &gen_resp.release {
                        let sha = resolve_release_sha256(rel);
                        telemetry.rendered_digest_text = Some(sha.clone());
                        ui.label(
                            RichText::new(format!(
                                "Release: {} ({} v{}, status: {})",
                                rel.id, rel.extension_id, rel.version, rel.status
                            ))
                            .color(text_primary),
                        );
                        ui.label(
                            RichText::new(format!("SHA-256: {sha}"))
                                .monospace()
                                .size(11.5)
                                .color(text_muted),
                        );
                        ui.horizontal(|ui| {
                            let approve_resp = ui.button("明示承認 (Approve)");
                            telemetry.approve_button_rect = Some(approve_resp.rect);
                            if approve_resp.clicked() {
                                telemetry.emitted_commands.push(StudioCommand::Approve {
                                    release_id: rel.id.clone(),
                                    expected_artifact_sha256: Some(sha.clone()),
                                });
                            }
                            if ui.button("インストール (Install)").clicked() {
                                telemetry.emitted_commands.push(StudioCommand::Install {
                                    release_id: rel.id.clone(),
                                    expected_artifact_sha256: Some(sha.clone()),
                                });
                            }
                            if ui.button("有効化 (Activate)").clicked() {
                                telemetry.emitted_commands.push(StudioCommand::Activate {
                                    release_id: rel.id.clone(),
                                    expected_artifact_sha256: Some(sha.clone()),
                                });
                            }
                            if ui.button("失効 (Revoke)").clicked() {
                                telemetry.emitted_commands.push(StudioCommand::Revoke {
                                    release_id: rel.id.clone(),
                                    expected_artifact_sha256: Some(sha),
                                });
                            }
                        });
                    }
                });
            ui.add_space(6.0);
        }

        // 3. Read-Only Preview (AI-proposed Space/Channel is NEVER persisted before approval)
        if let Some(preview) = &self.last_preview {
            telemetry.rendered_preview_read_only_badge = true;
            Frame::new()
                .fill(surface_bg)
                .stroke(Stroke::new(1.5, to_color32(pal.focus_ring)))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new(READ_ONLY_PREVIEW_NOTICE)
                            .strong()
                            .color(to_color32(pal.focus_ring)),
                    );
                    let spaces = extract_proposal_names(&preview.proposal, "spaces");
                    let channels = extract_proposal_names(&preview.proposal, "channels");
                    ui.label(
                        RichText::new(format!(
                            "提案 Spaces: {} | 提案 Channels: {} | 永続化済み: {}",
                            if spaces.is_empty() {
                                "(none)".to_string()
                            } else {
                                spaces.join(", ")
                            },
                            if channels.is_empty() {
                                "(none)".to_string()
                            } else {
                                channels.join(", ")
                            },
                            if self.proposal_persisted {
                                "Yes"
                            } else {
                                "No (未保存)"
                            }
                        ))
                        .color(text_primary),
                    );
                });
            ui.add_space(6.0);
        }

        // 4. LKG / Quarantine / Revocation / Rollback
        Frame::new()
            .fill(surface_bg)
            .stroke(Stroke::new(1.0, border))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::same(10))
            .show(ui, |ui| {
                ui.label(
                    RichText::new("3. LKG / Quarantine / Revoke / Rollback")
                        .strong()
                        .color(text_primary),
                );
                ui.label(
                    RichText::new(format!(
                        "Revocation Epoch: {} | WASM Tier 2: {}",
                        self.studio_state.revocation_epoch,
                        if self.studio_state.policy.wasm_enabled {
                            "Enabled"
                        } else {
                            "Disabled"
                        }
                    ))
                    .color(text_muted),
                );
                if let Some(active) = &self.studio_state.active_theme_release {
                    ui.label(
                        RichText::new(format!(
                            "Active Theme: {} (v{}, LKG={})",
                            active.id, active.version, active.is_lkg
                        ))
                        .color(text_primary),
                    );
                }
                if let Some(lkg) = &self.studio_state.lkg_theme_release {
                    telemetry.rendered_lkg_badge = true;
                    ui.label(
                        RichText::new(format!(
                            "LKG (Last Known Good): {} ({} v{})",
                            lkg.id, lkg.extension_id, lkg.version
                        ))
                        .color(text_primary),
                    );
                }
                if !self.studio_state.quarantine_events.is_empty() {
                    ui.label(
                        RichText::new(format!(
                            "Quarantine イベント ({} 件):",
                            self.studio_state.quarantine_events.len()
                        ))
                        .color(text_primary),
                    );
                    for ev in &self.studio_state.quarantine_events {
                        ui.label(
                            RichText::new(format!(
                                "- {} ({}) crashes={} reason={}",
                                ev.release_id,
                                ev.extension_id,
                                ev.crash_count,
                                ev.reason.as_deref().unwrap_or("unknown")
                            ))
                            .size(11.5)
                            .color(text_muted),
                        );
                    }
                }

                let rb_btn = ui.button("LKG へロールバック (Rollback)");
                telemetry.rollback_button_rect = Some(rb_btn.rect);
                if rb_btn.clicked() {
                    self.rollback_dialog_open = true;
                    self.rollback_confirm_reauth_checked = false;
                }
            });

        // 5. confirm_reauth Rollback Confirmation Dialog
        if self.rollback_dialog_open {
            telemetry.rollback_dialog_open = true;
            egui::Window::new("ロールバック再認証確認 (confirm_reauth)")
                .collapsible(false)
                .resizable(false)
                .show(ui.ctx(), |ui| {
                    ui.label("LKG へのロールバックには再認証確認 (confirm_reauth) が必須です。");
                    ui.checkbox(
                        &mut self.rollback_confirm_reauth_checked,
                        "再認証を確認しました (confirm_reauth = true)",
                    );
                    ui.horizontal(|ui| {
                        ui.label("Target Release ID (任意):");
                        ui.text_edit_singleline(&mut self.rollback_target_release_id);
                    });
                    ui.horizontal(|ui| {
                        if ui.button("キャンセル").clicked() {
                            self.rollback_dialog_open = false;
                            self.rollback_confirm_reauth_checked = false;
                        }
                        let confirm_resp = ui.add_enabled(
                            self.rollback_confirm_reauth_checked,
                            egui::Button::new("ロールバック実行"),
                        );
                        if confirm_resp.clicked() && self.rollback_confirm_reauth_checked {
                            let target = self.rollback_target_release_id.trim();
                            telemetry.emitted_commands.push(StudioCommand::Rollback {
                                confirm_reauth: true,
                                target_release_id: if target.is_empty() {
                                    None
                                } else {
                                    Some(target.to_string())
                                },
                            });
                        }
                    });
                });
        }

        telemetry
    }
}

fn extract_proposal_names(proposal: &Value, key: &str) -> Vec<String> {
    let Some(arr) = proposal.get(key).and_then(Value::as_array) else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            item.as_str()
                .map(ToString::to_string)
                .or_else(|| {
                    item.get("name")
                        .and_then(Value::as_str)
                        .map(ToString::to_string)
                })
                .or_else(|| {
                    item.get("id")
                        .and_then(Value::as_str)
                        .map(ToString::to_string)
                })
        })
        .collect()
}
