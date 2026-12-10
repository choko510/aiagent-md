//! Extension Host Contribution Registry, deterministic 16-slot ordering,
//! overflow grouping, and reversible non-protected host mutations.

use client_ui_model::{
    ContributionV2, ManifestV2, RejectCode, SlotId, SlotKind, classify_slot_id, has_reserved_prefix,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fmt;

/// Default visible item cap for a shared slot before excess items move to overflow.
pub fn default_slot_visible_cap(slot: SlotId) -> usize {
    match slot {
        SlotId::HomeLayout | SlotId::WorkspaceDashboard => 1,
        SlotId::ChatHeaderWidgets => 3,
        SlotId::ChatHeaderActions => 4,
        SlotId::ChatMessageActions => 3,
        SlotId::ChatMessageFooter => 2,
        SlotId::ComposerActions => 4,
        SlotId::ComposerShortcuts => 4,
        SlotId::MobileBottomNavigation => 5,
        SlotId::NavigationItems => 8,
        SlotId::WorkspacePanels => 6,
        SlotId::HomeWidgets => 8,
        SlotId::SettingsSections => 8,
        SlotId::AppRoutes => 16,
        SlotId::CommandPalette => 16,
        SlotId::NotificationsItems => 8,
    }
}

/// Host-owned slot policy (caps and explicit host priority boosts).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HostSlotPolicy {
    pub slot_visible_caps: HashMap<SlotId, usize>,
    /// Optional host priority override keyed by `"{extension_id}:{contribution_id}"`.
    pub host_priority_overrides: BTreeMap<String, i32>,
}

impl Default for HostSlotPolicy {
    fn default() -> Self {
        let mut caps = HashMap::new();
        for slot in SlotId::ALL {
            caps.insert(slot, default_slot_visible_cap(slot));
        }
        Self {
            slot_visible_caps: caps,
            host_priority_overrides: BTreeMap::new(),
        }
    }
}

impl HostSlotPolicy {
    pub fn visible_cap(&self, slot: SlotId) -> usize {
        self.slot_visible_caps
            .get(&slot)
            .copied()
            .unwrap_or_else(|| default_slot_visible_cap(slot))
    }
}

/// User-owned slot preferences (highest precedence in slot ordering).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UserSlotPreferences {
    /// Explicit user ordering per slot, entries are `"{extension_id}:{contribution_id}"`.
    pub slot_order: HashMap<SlotId, Vec<String>>,
    /// Explicit user-chosen owner `extension_id` for Exclusive slots (`home.layout`, `workspace.dashboard`).
    pub exclusive_owners: HashMap<SlotId, String>,
    /// Contribution keys explicitly hidden by user preference.
    pub hidden_contributions: BTreeSet<String>,
}

/// A validated contribution registered in the Extension Host.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RegisteredContribution {
    pub extension_id: String,
    pub contribution_id: String,
    pub slot: SlotId,
    pub surface_id: Option<String>,
    pub priority: i32,
    pub shortcut: Option<String>,
    pub route: Option<String>,
    pub command: Option<String>,
    pub provenance_display_name: String,
}

impl RegisteredContribution {
    pub fn key(&self) -> String {
        format!("{}:{}", self.extension_id, self.contribution_id)
    }

    pub fn from_manifest(manifest: &ManifestV2, contribution: &ContributionV2) -> Self {
        let display_name = manifest
            .provenance
            .as_ref()
            .and_then(|p| p.display_name.clone())
            .unwrap_or_else(|| manifest.extension_id.clone());
        Self {
            extension_id: manifest.extension_id.clone(),
            contribution_id: contribution.id.clone(),
            slot: contribution.slot,
            surface_id: contribution.surface_id.clone(),
            priority: contribution.priority.unwrap_or(0),
            shortcut: contribution.shortcut.clone(),
            route: contribution.route.clone(),
            command: contribution.command.clone(),
            provenance_display_name: display_name,
        }
    }
}

/// Resolved rendering plan for a single host slot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SlotRenderPlan {
    pub slot: SlotId,
    pub kind: SlotKind,
    pub visible: Vec<RegisteredContribution>,
    pub overflow: Vec<RegisteredContribution>,
    pub exclusive_owner: Option<String>,
    pub using_standard_ui: bool,
}

/// Supported non-protected host UI mutation operations.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostMutationOp {
    Append {
        item_id: String,
    },
    Insert {
        index: usize,
        item_id: String,
    },
    Move {
        item_id: String,
        to_index: usize,
    },
    Hide {
        item_id: String,
    },
    Replace {
        target_item_id: String,
        replacement_id: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HostMutationRecord {
    pub extension_id: String,
    pub target_region: String,
    pub op: HostMutationOp,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExtensionHostError {
    ProtectedSlotRejected { slot: String, code: RejectCode },
    ProtectedRegionRejected { region: String },
    UnknownSlot { slot: String },
    DuplicateContribution { key: String },
    InvalidMutationTarget { region: String, item_id: String },
}

impl fmt::Display for ExtensionHostError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ProtectedSlotRejected { slot, .. } => {
                write!(
                    f,
                    "protected/reserved slot '{slot}' cannot be targeted by extensions"
                )
            }
            Self::ProtectedRegionRejected { region } => {
                write!(
                    f,
                    "protected host region '{region}' cannot be mutated by extensions"
                )
            }
            Self::UnknownSlot { slot } => write!(f, "unknown slot identifier '{slot}'"),
            Self::DuplicateContribution { key } => write!(f, "duplicate contribution key '{key}'"),
            Self::InvalidMutationTarget { region, item_id } => {
                write!(f, "item '{item_id}' not found in host region '{region}'")
            }
        }
    }
}

impl std::error::Error for ExtensionHostError {}

/// Extension Host managing all 16 stable slots and reversible non-protected host UI mutations.
#[derive(Debug, Clone)]
pub struct ExtensionHost {
    contributions: HashMap<SlotId, Vec<RegisteredContribution>>,
    /// Standard UI baseline for non-protected host regions (for guaranteed restore).
    standard_regions: BTreeMap<String, Vec<String>>,
    /// Current effective state of non-protected host regions after applied mutations.
    effective_regions: BTreeMap<String, Vec<String>>,
    /// Ordered mutation log for per-extension revert or full standard-UI restoration.
    applied_mutations: Vec<HostMutationRecord>,
}

impl Default for ExtensionHost {
    fn default() -> Self {
        Self::new()
    }
}

impl ExtensionHost {
    pub fn new() -> Self {
        let mut contributions = HashMap::new();
        for slot in SlotId::ALL {
            contributions.insert(slot, Vec::new());
        }
        Self {
            contributions,
            standard_regions: BTreeMap::new(),
            effective_regions: BTreeMap::new(),
            applied_mutations: Vec::new(),
        }
    }

    /// Validates a raw slot string against the 16 stable slots and rejects `protected.*`/`trusted_shell.*`.
    pub fn validate_slot_target(raw_slot: &str) -> Result<(SlotId, SlotKind), ExtensionHostError> {
        match classify_slot_id(raw_slot) {
            Ok((id, kind)) => {
                if kind == SlotKind::Protected {
                    Err(ExtensionHostError::ProtectedSlotRejected {
                        slot: raw_slot.to_string(),
                        code: RejectCode::SPOOFED_PROTECTED_CONTROL,
                    })
                } else {
                    Ok((id, kind))
                }
            }
            Err(RejectCode::SPOOFED_PROTECTED_CONTROL) => {
                Err(ExtensionHostError::ProtectedSlotRejected {
                    slot: raw_slot.to_string(),
                    code: RejectCode::SPOOFED_PROTECTED_CONTROL,
                })
            }
            Err(_) => Err(ExtensionHostError::UnknownSlot {
                slot: raw_slot.to_string(),
            }),
        }
    }

    /// Registers all contributions from a validated `ManifestV2`.
    pub fn register_manifest(&mut self, manifest: &ManifestV2) -> Result<(), ExtensionHostError> {
        if has_reserved_prefix(&manifest.extension_id) {
            return Err(ExtensionHostError::ProtectedRegionRejected {
                region: manifest.extension_id.clone(),
            });
        }
        for c in &manifest.contributions {
            let entry = RegisteredContribution::from_manifest(manifest, c);
            self.register_contribution(entry)?;
        }
        Ok(())
    }

    /// Registers a single validated contribution.
    pub fn register_contribution(
        &mut self,
        contribution: RegisteredContribution,
    ) -> Result<(), ExtensionHostError> {
        let key = contribution.key();
        let list = self.contributions.entry(contribution.slot).or_default();
        if list.iter().any(|existing| existing.key() == key) {
            return Err(ExtensionHostError::DuplicateContribution { key });
        }
        list.push(contribution);
        Ok(())
    }

    /// Removes all contributions and host mutations belonging to `extension_id`.
    pub fn unregister_extension(&mut self, extension_id: &str) {
        for list in self.contributions.values_mut() {
            list.retain(|c| c.extension_id != extension_id);
        }
        self.revert_extension_mutations(extension_id);
    }

    /// Deterministic ordering for a slot:
    /// 1. Explicit user preference index (lower index first)
    /// 2. Host policy priority override (higher first)
    /// 3. Manifest contribution priority (higher first)
    /// 4. Lexical tie-break on `(extension_id, contribution_id)`
    pub fn resolve_slot(
        &self,
        slot: SlotId,
        policy: &HostSlotPolicy,
        prefs: &UserSlotPreferences,
    ) -> SlotRenderPlan {
        let kind = slot.kind();
        let raw = self.contributions.get(&slot).cloned().unwrap_or_default();

        let mut filtered: Vec<RegisteredContribution> = raw
            .into_iter()
            .filter(|c| !prefs.hidden_contributions.contains(&c.key()))
            .collect();

        let user_order = prefs.slot_order.get(&slot);
        filtered.sort_by(|a, b| {
            let a_key = a.key();
            let b_key = b.key();
            let a_user_rank = user_order
                .and_then(|o| o.iter().position(|k| k == &a_key))
                .unwrap_or(usize::MAX);
            let b_user_rank = user_order
                .and_then(|o| o.iter().position(|k| k == &b_key))
                .unwrap_or(usize::MAX);
            let a_host_prio = policy
                .host_priority_overrides
                .get(&a_key)
                .copied()
                .unwrap_or(0);
            let b_host_prio = policy
                .host_priority_overrides
                .get(&b_key)
                .copied()
                .unwrap_or(0);

            a_user_rank
                .cmp(&b_user_rank)
                .then_with(|| b_host_prio.cmp(&a_host_prio))
                .then_with(|| b.priority.cmp(&a.priority))
                .then_with(|| a.extension_id.cmp(&b.extension_id))
                .then_with(|| a.contribution_id.cmp(&b.contribution_id))
        });

        match kind {
            SlotKind::Protected => SlotRenderPlan {
                slot,
                kind,
                visible: Vec::new(),
                overflow: Vec::new(),
                exclusive_owner: None,
                using_standard_ui: true,
            },
            SlotKind::Exclusive => {
                if filtered.is_empty() {
                    return SlotRenderPlan {
                        slot,
                        kind,
                        visible: Vec::new(),
                        overflow: Vec::new(),
                        exclusive_owner: None,
                        using_standard_ui: true,
                    };
                }
                if let Some(chosen_owner) = prefs.exclusive_owners.get(&slot) {
                    if let Some(pos) = filtered
                        .iter()
                        .position(|c| &c.extension_id == chosen_owner)
                    {
                        let winner = filtered.remove(pos);
                        return SlotRenderPlan {
                            slot,
                            kind,
                            exclusive_owner: Some(winner.extension_id.clone()),
                            visible: vec![winner],
                            overflow: filtered,
                            using_standard_ui: false,
                        };
                    }
                    if chosen_owner == "standard_ui" {
                        return SlotRenderPlan {
                            slot,
                            kind,
                            visible: Vec::new(),
                            overflow: filtered,
                            exclusive_owner: None,
                            using_standard_ui: true,
                        };
                    }
                }
                if filtered.len() == 1 {
                    let winner = filtered.remove(0);
                    SlotRenderPlan {
                        slot,
                        kind,
                        exclusive_owner: Some(winner.extension_id.clone()),
                        visible: vec![winner],
                        overflow: Vec::new(),
                        using_standard_ui: false,
                    }
                } else {
                    // Multiple exclusive claimants without explicit user decision:
                    // keep standard UI active and defer claimants to overflow until resolved.
                    SlotRenderPlan {
                        slot,
                        kind,
                        visible: Vec::new(),
                        overflow: filtered,
                        exclusive_owner: None,
                        using_standard_ui: true,
                    }
                }
            }
            SlotKind::Shared => {
                let cap = policy.visible_cap(slot);
                let mut visible = filtered;
                let overflow = if visible.len() > cap {
                    visible.split_off(cap)
                } else {
                    Vec::new()
                };
                let using_standard_ui = visible.is_empty();
                SlotRenderPlan {
                    slot,
                    kind,
                    visible,
                    overflow,
                    exclusive_owner: None,
                    using_standard_ui,
                }
            }
        }
    }

    /// Resolves all 16 stable slots deterministically.
    pub fn resolve_all_slots(
        &self,
        policy: &HostSlotPolicy,
        prefs: &UserSlotPreferences,
    ) -> HashMap<SlotId, SlotRenderPlan> {
        let mut out = HashMap::new();
        for slot in SlotId::ALL {
            out.insert(slot, self.resolve_slot(slot, policy, prefs));
        }
        out
    }

    pub fn total_contributions(&self) -> usize {
        self.contributions.values().map(Vec::len).sum()
    }

    // ---------- Non-Protected Host Mutations with Guaranteed Standard-UI Restore ----------

    /// Registers a standard non-protected host region baseline (e.g. `"chat.toolbar"`).
    pub fn define_standard_region(
        &mut self,
        region: impl Into<String>,
        items: Vec<String>,
    ) -> Result<(), ExtensionHostError> {
        let region = region.into();
        if has_reserved_prefix(&region) {
            return Err(ExtensionHostError::ProtectedRegionRejected { region });
        }
        self.standard_regions.insert(region.clone(), items.clone());
        self.effective_regions.insert(region, items);
        Ok(())
    }

    /// Applies a reversible mutation to a non-protected host region.
    pub fn apply_host_mutation(
        &mut self,
        record: HostMutationRecord,
    ) -> Result<(), ExtensionHostError> {
        if has_reserved_prefix(&record.target_region) {
            return Err(ExtensionHostError::ProtectedRegionRejected {
                region: record.target_region,
            });
        }
        Self::apply_single_mutation(
            self.effective_regions
                .entry(record.target_region.clone())
                .or_default(),
            &record.target_region,
            &record.op,
        )?;
        self.applied_mutations.push(record);
        Ok(())
    }

    fn apply_single_mutation(
        items: &mut Vec<String>,
        region: &str,
        op: &HostMutationOp,
    ) -> Result<(), ExtensionHostError> {
        match op {
            HostMutationOp::Append { item_id } => {
                if !items.contains(item_id) {
                    items.push(item_id.clone());
                }
                Ok(())
            }
            HostMutationOp::Insert { index, item_id } => {
                items.retain(|x| x != item_id);
                let idx = (*index).min(items.len());
                items.insert(idx, item_id.clone());
                Ok(())
            }
            HostMutationOp::Move { item_id, to_index } => {
                let Some(pos) = items.iter().position(|x| x == item_id) else {
                    return Err(ExtensionHostError::InvalidMutationTarget {
                        region: region.to_string(),
                        item_id: item_id.clone(),
                    });
                };
                let item = items.remove(pos);
                let idx = (*to_index).min(items.len());
                items.insert(idx, item);
                Ok(())
            }
            HostMutationOp::Hide { item_id } => {
                let before = items.len();
                items.retain(|x| x != item_id);
                if items.len() == before {
                    return Err(ExtensionHostError::InvalidMutationTarget {
                        region: region.to_string(),
                        item_id: item_id.clone(),
                    });
                }
                Ok(())
            }
            HostMutationOp::Replace {
                target_item_id,
                replacement_id,
            } => {
                let Some(slot) = items.iter_mut().find(|x| *x == target_item_id) else {
                    return Err(ExtensionHostError::InvalidMutationTarget {
                        region: region.to_string(),
                        item_id: target_item_id.clone(),
                    });
                };
                *slot = replacement_id.clone();
                Ok(())
            }
        }
    }

    /// Reverts all host mutations made by `extension_id` by replaying remaining mutations from baseline.
    pub fn revert_extension_mutations(&mut self, extension_id: &str) {
        self.applied_mutations
            .retain(|m| m.extension_id != extension_id);
        self.effective_regions = self.standard_regions.clone();
        let replay = self.applied_mutations.clone();
        for record in &replay {
            let items = self
                .effective_regions
                .entry(record.target_region.clone())
                .or_default();
            let _ = Self::apply_single_mutation(items, &record.target_region, &record.op);
        }
    }

    /// Guarantees full restoration of all non-protected regions to standard UI baseline.
    pub fn restore_standard_ui(&mut self) {
        self.applied_mutations.clear();
        self.effective_regions = self.standard_regions.clone();
    }

    pub fn effective_region_items(&self, region: &str) -> Vec<String> {
        self.effective_regions
            .get(region)
            .cloned()
            .unwrap_or_default()
    }

    /// Purges all active extension host state on logout/account switch (keeps standard baselines).
    pub fn purge_on_logout(&mut self) -> usize {
        let removed = self.total_contributions() + self.applied_mutations.len();
        for list in self.contributions.values_mut() {
            list.clear();
        }
        self.restore_standard_ui();
        removed
    }
}
