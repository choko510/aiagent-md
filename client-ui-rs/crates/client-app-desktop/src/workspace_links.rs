use client_render_egui::to_color32;
use client_theme::ProtectedShellInvariants;
use client_transport::{OriginConfig, ProductOrigin};
use egui::{CornerRadius, Frame, Margin, RichText, Stroke};
use serde::{Deserialize, Serialize};

pub const RUST_WEB_SURFACE_NOTE: &str =
    "All workspace surfaces are served by the Rust/WASM client (React UI has been retired).";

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

    /// Canonical Rust/WASM Web Hub path (zero React UI dependency).
    #[must_use]
    pub const fn rust_web_path(self) -> &'static str {
        match self {
            Self::Console => "/?tab=console&sub=tasks",
            Self::Ntlint => "/?tab=console&sub=development",
            Self::Marketplace => "/?tab=marketplace",
            Self::Device => "/?tab=console&sub=device",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DestinationParityStatus {
    NativeStatusImplemented,
    RustWebCompanionSurface {
        relative_path: &'static str,
        reason: &'static str,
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
    OpenRustWebSurface {
        destination: WorkspaceDestination,
        url: String,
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
                    parity_status: DestinationParityStatus::RustWebCompanionSurface {
                        relative_path: "/?tab=console&sub=tasks",
                        reason: "Full 11-subtab Console is available in Rust/WASM Web Hub",
                    },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Ntlint,
                    status_summary: "Native Rust ntlint diagnostics status view ready.".to_string(),
                    parity_status: DestinationParityStatus::RustWebCompanionSurface {
                        relative_path: "/?tab=console&sub=development",
                        reason: "Development & ntlint rules are available in Rust/WASM Web Hub",
                    },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Marketplace,
                    status_summary: "Native Rust Marketplace catalog status view ready."
                        .to_string(),
                    parity_status: DestinationParityStatus::RustWebCompanionSurface {
                        relative_path: "/?tab=marketplace",
                        reason: "Marketplace & Extensions are available in Rust/WASM Web Hub",
                    },
                },
                WorkspaceDestinationEntry {
                    destination: WorkspaceDestination::Device,
                    status_summary: "Native Rust Device status view ready.".to_string(),
                    parity_status: DestinationParityStatus::RustWebCompanionSurface {
                        relative_path: "/?tab=console&sub=device",
                        reason: "Device control & emergency stop are available in Rust/WASM Web Hub",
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
    pub fn rust_web_url(&self, relative_path: &str) -> Option<String> {
        self.trusted_origin
            .as_ref()
            .map(|origin| origin.url_for(relative_path))
    }
}

#[derive(Debug, Clone, Default)]
pub struct WorkspaceLinksTelemetry {
    pub actions: Vec<WorkspaceLinksAction>,
    pub rendered_destinations: usize,
    pub companion_notices_shown: usize,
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
            DestinationParityStatus::RustWebCompanionSurface {
                relative_path,
                reason,
            } => {
                telemetry.companion_notices_shown += 1;
                Frame::new()
                    .fill(to_color32(pal.shell_bg))
                    .stroke(Stroke::new(1.5, to_color32(pal.focus_ring)))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(8, 6))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new(format!("Rust/WASM Web Surface: {reason}"))
                                .strong()
                                .color(to_color32(pal.shell_text)),
                        );
                        ui.label(RUST_WEB_SURFACE_NOTE);
                        if let Some(url) = state.rust_web_url(relative_path)
                            && ui
                                .button(format!("Open Rust/WASM Web Hub ({relative_path}) ↗"))
                                .clicked()
                        {
                            telemetry
                                .actions
                                .push(WorkspaceLinksAction::OpenRustWebSurface {
                                    destination: active,
                                    url,
                                });
                        }
                    });
            }
        }
    }

    telemetry
}
