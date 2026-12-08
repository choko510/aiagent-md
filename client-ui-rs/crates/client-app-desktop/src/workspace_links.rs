use client_render_egui::to_color32;
use client_theme::ProtectedShellInvariants;
use client_transport::{OriginConfig, ProductOrigin};
use egui::{CornerRadius, Frame, Margin, RichText, Stroke};
use serde::{Deserialize, Serialize};

pub const CLASSIC_WEB_PARITY_NOTE: &str = "Classic Web fallback is an explicit exception for unimplemented settings only and does NOT count as Rust UI parity PASS.";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceDestination {
    Console,
    Ntlint,
    Marketplace,
    Device,
}

impl WorkspaceDestination {
    #[must_use]
    pub const fn all() -> [Self; 4] {
        [Self::Console, Self::Ntlint, Self::Marketplace, Self::Device]
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Console => "Console",
            Self::Ntlint => "ntlint",
            Self::Marketplace => "Marketplace",
            Self::Device => "Device",
        }
    }

    #[must_use]
    pub const fn native_route(self) -> &'static str {
        match self {
            Self::Console => "rust://status/console",
            Self::Ntlint => "rust://status/ntlint",
            Self::Marketplace => "rust://status/marketplace",
            Self::Device => "rust://status/device",
        }
    }

    #[must_use]
    pub const fn classic_web_exception_path(self) -> Option<&'static str> {
        match self {
            Self::Console => Some("/console/settings"),
            Self::Ntlint => Some("/ntlint/rules"),
            Self::Marketplace => Some("/marketplace/publish"),
            Self::Device => Some("/devices/pairing"),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DestinationParityStatus {
    NativeStatusImplemented,
    ClassicWebExceptionForUnimplementedSettings {
        relative_path: &'static str,
        reason: &'static str,
        counts_as_parity_pass: bool,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkspaceDestinationEntry {
    pub destination: WorkspaceDestination,
    pub status_summary: String,
    pub parity_status: DestinationParityStatus,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WorkspaceLinksAction {
    NavigateNative(WorkspaceDestination),
    OpenClassicWebException {
        destination: WorkspaceDestination,
        url: String,
        counts_as_parity_pass: bool,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrustedServerOrigin {
    Https(ProductOrigin),
    LoopbackHttp(OriginConfig),
}

impl TrustedServerOrigin {
    #[must_use]
    pub fn parse(raw: &str) -> Option<Self> {
        if let Ok(https) = ProductOrigin::parse(raw) {
            return Some(Self::Https(https));
        }
        #[cfg(feature = "allow-loopback-http")]
        {
            OriginConfig::parse(raw).ok().map(Self::LoopbackHttp)
        }
        #[cfg(not(feature = "allow-loopback-http"))]
        None
    }

    #[must_use]
    pub fn url_for(&self, relative_path: &str) -> String {
        match self {
            Self::Https(origin) => origin.url_for(relative_path),
            Self::LoopbackHttp(origin) => {
                format!("{}{}", origin.origin(), origin.full_path(relative_path))
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct WorkspaceLinksState {
    pub active_destination: Option<WorkspaceDestination>,
    pub trusted_origin: Option<TrustedServerOrigin>,
    pub entries: Vec<WorkspaceDestinationEntry>,
}

impl Default for WorkspaceLinksState {
    fn default() -> Self {
        Self {
            active_destination: Some(WorkspaceDestination::Console),
            trusted_origin: None,
            entries: vec![
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Console,
                    status_summary: "Native Rust Console status view ready.".to_string(),
                    parity_status:
                        DestinationParityStatus::ClassicWebExceptionForUnimplementedSettings {
                            relative_path: "/console/settings",
                            reason: "Advanced tenant console settings not yet ported to Rust UI",
                            counts_as_parity_pass: false,
                        },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Ntlint,
                    status_summary: "Native Rust ntlint diagnostics status view ready.".to_string(),
                    parity_status:
                        DestinationParityStatus::ClassicWebExceptionForUnimplementedSettings {
                            relative_path: "/ntlint/rules",
                            reason: "Custom lint rule editor remains on classic Web",
                            counts_as_parity_pass: false,
                        },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Marketplace,
                    status_summary: "Native Rust Marketplace catalog status view ready."
                        .to_string(),
                    parity_status:
                        DestinationParityStatus::ClassicWebExceptionForUnimplementedSettings {
                            relative_path: "/marketplace/publish",
                            reason: "Publisher submission settings remain on classic Web",
                            counts_as_parity_pass: false,
                        },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Device,
                    status_summary: "Native Rust Device status view ready.".to_string(),
                    parity_status:
                        DestinationParityStatus::ClassicWebExceptionForUnimplementedSettings {
                            relative_path: "/devices/pairing",
                            reason: "Legacy device provisioning settings remain on classic Web",
                            counts_as_parity_pass: false,
                        },
                },
            ],
        }
    }
}

impl WorkspaceLinksState {
    pub fn set_trusted_server_url(&mut self, server_url: Option<&str>) {
        self.trusted_origin = server_url.and_then(TrustedServerOrigin::parse);
    }

    #[must_use]
    pub fn classic_web_url(&self, relative_path: &str) -> Option<String> {
        self.trusted_origin
            .as_ref()
            .map(|origin| origin.url_for(relative_path))
    }
}

#[derive(Debug, Clone, Default)]
pub struct WorkspaceLinksTelemetry {
    pub actions: Vec<WorkspaceLinksAction>,
    pub rendered_destinations: usize,
    pub exception_notices_shown: usize,
}

pub fn render_workspace_links_panel(
    ui: &mut egui::Ui,
    state: &WorkspaceLinksState,
    invariants: &ProtectedShellInvariants,
) -> WorkspaceLinksTelemetry {
    let mut telemetry = WorkspaceLinksTelemetry::default();
    let pal = invariants.palette;

    ui.heading("Workspace Surfaces (Console / ntlint / Marketplace / Device)");
    ui.horizontal_wrapped(|ui| {
        for dest in WorkspaceDestination::all() {
            telemetry.rendered_destinations += 1;
            let selected = state.active_destination == Some(dest);
            if ui.selectable_label(selected, dest.label()).clicked() {
                telemetry
                    .actions
                    .push(WorkspaceLinksAction::NavigateNative(dest));
            }
        }
    });

    if let Some(active) = state.active_destination
        && let Some(entry) = state.entries.iter().find(|e| e.destination == active)
    {
        ui.add_space(6.0);
        ui.label(format!(
            "Native Route: {} ({})",
            active.label(),
            active.native_route()
        ));
        ui.label(&entry.status_summary);

        match &entry.parity_status {
            DestinationParityStatus::NativeStatusImplemented => {
                ui.label("Parity Status: Native Rust UI Implemented");
            }
            DestinationParityStatus::ClassicWebExceptionForUnimplementedSettings {
                relative_path,
                reason,
                counts_as_parity_pass,
            } => {
                telemetry.exception_notices_shown += 1;
                Frame::new()
                    .fill(to_color32(pal.shell_bg))
                    .stroke(Stroke::new(1.5, to_color32(pal.focus_ring)))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(8, 6))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new(format!(
                                "Classic Web Exception (parity PASS = {counts_as_parity_pass}): {reason}"
                            ))
                            .strong()
                            .color(to_color32(pal.shell_text)),
                        );
                        ui.label(CLASSIC_WEB_PARITY_NOTE);
                        if let Some(url) = state.classic_web_url(relative_path)
                            && ui
                                .button(format!("Open Classic Web Exception ({relative_path}) ↗"))
                                .clicked()
                        {
                            telemetry.actions.push(
                                WorkspaceLinksAction::OpenClassicWebException {
                                    destination: active,
                                    url,
                                    counts_as_parity_pass: *counts_as_parity_pass,
                                },
                            );
                        }
                    });
            }
        }
    }

    telemetry
}
