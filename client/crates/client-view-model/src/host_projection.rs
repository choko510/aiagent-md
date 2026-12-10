use client_theme::{ProtectedShellTokens, ResolvedThemeV2, to_cssom_properties};
use client_ui_model::{SlotId, SlotKind, SurfaceV2};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// ADR-044 mobile simultaneous visible extension cap (excess overflowed/deferred).
pub const MAX_MOBILE_VISIBLE_EXTENSIONS: usize = 12;
pub const MOBILE_BREAKPOINT_PX: u32 = 768;
pub const COMPACT_MOBILE_BREAKPOINT_PX: u32 = 390;
pub const TABLET_BREAKPOINT_PX: u32 = 1024;
pub const MIN_MOBILE_TOUCH_TARGET_PX: u32 = 44;
pub const MIN_DESKTOP_TARGET_PX: u32 = 32;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TargetPlatform {
    Desktop,
    Web,
    Android,
    Ios,
}

impl TargetPlatform {
    pub fn is_mobile(self) -> bool {
        matches!(self, Self::Android | Self::Ios)
    }

    pub fn is_touch_first(self) -> bool {
        matches!(self, Self::Android | Self::Ios)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ViewportClass {
    CompactMobile,
    Mobile,
    Tablet,
    Desktop,
}

impl ViewportClass {
    pub fn from_width(width_px: u32) -> Self {
        if width_px < COMPACT_MOBILE_BREAKPOINT_PX {
            Self::CompactMobile
        } else if width_px < MOBILE_BREAKPOINT_PX {
            Self::Mobile
        } else if width_px < TABLET_BREAKPOINT_PX {
            Self::Tablet
        } else {
            Self::Desktop
        }
    }

    pub fn is_narrow(self) -> bool {
        matches!(self, Self::CompactMobile | Self::Mobile)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SlotPresentationMode {
    Inline,
    BottomSheet,
    OverflowMenu,
    SingleColumnStack,
    BottomNavigationBar,
    ModalDrawer,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InteractionAdaptation {
    pub hover_to_tap_or_long_press: bool,
    pub min_touch_target_px: u32,
    pub grid_columns: usize,
    pub keyboard_shortcuts_primary: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HostSlotEntry {
    pub extension_id: String,
    pub contribution_id: String,
    pub display_name: String,
    pub slot: SlotId,
    pub surface_id: Option<String>,
    pub surface: Option<SurfaceV2>,
    pub priority: i32,
    pub shortcut: Option<String>,
    pub route: Option<String>,
    pub command: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HostCompositionInput {
    pub config_revision: u64,
    pub safe_mode: bool,
    pub safe_mode_reason: Option<String>,
    pub slots: HashMap<SlotId, Vec<HostSlotEntry>>,
    pub theme: ResolvedThemeV2,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectedSlotItem {
    pub extension_id: String,
    pub contribution_id: String,
    pub display_name: String,
    pub surface_id: Option<String>,
    pub surface: Option<SurfaceV2>,
    pub provenance_badge: Option<String>,
    pub shortcut_hint: Option<String>,
    pub touch_alternative_label: Option<String>,
    pub min_touch_target_px: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectedSlot {
    pub slot: SlotId,
    pub kind: SlotKind,
    pub presentation: SlotPresentationMode,
    pub visible_items: Vec<ProjectedSlotItem>,
    pub overflow_items: Vec<ProjectedSlotItem>,
    pub standard_ui_fallback_available: bool,
    pub columns: usize,
}

/// Safe Mode banner & recovery controls — strictly independent of Extension Host.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SafeModeBannerProjection {
    pub active: bool,
    pub title: String,
    pub reason: Option<String>,
    pub can_exit_safe_mode: bool,
    pub can_run_bisect: bool,
    pub can_rollback_lkg: bool,
    pub independent_of_extension_host: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectedHostView {
    pub config_revision: u64,
    pub platform: TargetPlatform,
    pub viewport_width_px: u32,
    pub viewport_class: ViewportClass,
    pub interaction: InteractionAdaptation,
    pub theme_cssom: BTreeMap<String, String>,
    pub protected_shell: ProtectedShellTokens,
    pub safe_mode: SafeModeBannerProjection,
    pub slots: HashMap<SlotId, ProjectedSlot>,
    pub total_visible_extensions: usize,
    pub mobile_cap_overflowed: usize,
}

fn slot_presentation_for_viewport(
    slot: SlotId,
    platform: TargetPlatform,
    viewport: ViewportClass,
) -> (SlotPresentationMode, usize, usize) {
    let narrow = platform.is_mobile() || viewport.is_narrow();
    match slot {
        SlotId::WorkspacePanels => {
            if narrow {
                (SlotPresentationMode::BottomSheet, 1, 2)
            } else {
                (SlotPresentationMode::Inline, 1, 6)
            }
        }
        SlotId::NavigationItems => {
            if narrow {
                (SlotPresentationMode::ModalDrawer, 1, 5)
            } else {
                (SlotPresentationMode::Inline, 1, 8)
            }
        }
        SlotId::MobileBottomNavigation => (SlotPresentationMode::BottomNavigationBar, 1, 5),
        SlotId::ChatHeaderActions | SlotId::ComposerActions | SlotId::ChatMessageActions => {
            if narrow {
                (SlotPresentationMode::OverflowMenu, 1, 2)
            } else {
                (SlotPresentationMode::Inline, 1, 4)
            }
        }
        SlotId::ChatHeaderWidgets => {
            if narrow {
                (SlotPresentationMode::OverflowMenu, 1, 1)
            } else {
                (SlotPresentationMode::Inline, 1, 3)
            }
        }
        SlotId::HomeWidgets | SlotId::HomeLayout | SlotId::WorkspaceDashboard => {
            if narrow {
                (
                    SlotPresentationMode::SingleColumnStack,
                    1,
                    if slot.kind() == SlotKind::Exclusive {
                        1
                    } else {
                        6
                    },
                )
            } else {
                let cols = match viewport {
                    ViewportClass::Tablet => 2,
                    _ => 3,
                };
                (
                    SlotPresentationMode::Inline,
                    cols,
                    if slot.kind() == SlotKind::Exclusive {
                        1
                    } else {
                        8
                    },
                )
            }
        }
        _ => {
            let cap = if narrow { 3 } else { 8 };
            (SlotPresentationMode::Inline, 1, cap)
        }
    }
}

/// Projects active composition + resolved Theme v2 + platform/viewport into an adaptive,
/// platform-neutral [`ProjectedHostView`].
pub fn project_host_view(
    input: &HostCompositionInput,
    platform: TargetPlatform,
    viewport_width_px: u32,
) -> ProjectedHostView {
    let viewport_class = ViewportClass::from_width(viewport_width_px);
    let narrow_or_mobile = platform.is_mobile() || viewport_class.is_narrow();

    let interaction = InteractionAdaptation {
        hover_to_tap_or_long_press: platform.is_touch_first() || viewport_class.is_narrow(),
        min_touch_target_px: if narrow_or_mobile {
            MIN_MOBILE_TOUCH_TARGET_PX
        } else {
            MIN_DESKTOP_TARGET_PX
        },
        grid_columns: if narrow_or_mobile {
            1
        } else if viewport_class == ViewportClass::Tablet {
            2
        } else {
            3
        },
        keyboard_shortcuts_primary: !platform.is_mobile(),
    };

    let safe_mode = SafeModeBannerProjection {
        active: input.safe_mode,
        title: if input.safe_mode {
            "Safe Mode Active — Extensions Suspended".to_string()
        } else {
            "Standard Extension Host Active".to_string()
        },
        reason: input.safe_mode_reason.clone(),
        can_exit_safe_mode: input.safe_mode,
        can_run_bisect: true,
        can_rollback_lkg: true,
        independent_of_extension_host: true,
    };

    let mut slots = HashMap::new();
    let mut visible_ext_ids: BTreeSet<String> = BTreeSet::new();
    let mut mobile_cap_overflowed = 0usize;

    for slot in SlotId::ALL {
        let (presentation, columns, visible_cap) =
            slot_presentation_for_viewport(slot, platform, viewport_class);

        let mut visible_items = Vec::new();
        let mut overflow_items = Vec::new();

        if !input.safe_mode
            && let Some(entries) = input.slots.get(&slot)
        {
            for entry in entries {
                let provenance_badge = if slot == SlotId::NotificationsItems {
                    Some(format!("[Extension: {}]", entry.display_name))
                } else {
                    None
                };
                let touch_alternative_label = if interaction.hover_to_tap_or_long_press {
                    entry
                        .shortcut
                        .as_ref()
                        .map(|_| format!("Tap or long-press {}", entry.display_name))
                } else {
                    None
                };
                let item = ProjectedSlotItem {
                    extension_id: entry.extension_id.clone(),
                    contribution_id: entry.contribution_id.clone(),
                    display_name: entry.display_name.clone(),
                    surface_id: entry.surface_id.clone(),
                    surface: entry.surface.clone(),
                    provenance_badge,
                    shortcut_hint: if interaction.keyboard_shortcuts_primary {
                        entry.shortcut.clone()
                    } else {
                        None
                    },
                    touch_alternative_label,
                    min_touch_target_px: interaction.min_touch_target_px,
                };

                let hits_mobile_cap = platform.is_mobile()
                    && !visible_ext_ids.contains(&entry.extension_id)
                    && visible_ext_ids.len() >= MAX_MOBILE_VISIBLE_EXTENSIONS;

                if visible_items.len() < visible_cap && !hits_mobile_cap {
                    visible_ext_ids.insert(entry.extension_id.clone());
                    visible_items.push(item);
                } else {
                    if hits_mobile_cap {
                        mobile_cap_overflowed += 1;
                    }
                    overflow_items.push(item);
                }
            }
        }

        slots.insert(
            slot,
            ProjectedSlot {
                slot,
                kind: slot.kind(),
                presentation,
                visible_items,
                overflow_items,
                standard_ui_fallback_available: true,
                columns,
            },
        );
    }

    ProjectedHostView {
        config_revision: input.config_revision,
        platform,
        viewport_width_px,
        viewport_class,
        interaction,
        theme_cssom: to_cssom_properties(&input.theme),
        protected_shell: input.theme.protected_shell.clone(),
        safe_mode,
        slots,
        total_visible_extensions: visible_ext_ids.len(),
        mobile_cap_overflowed,
    }
}
