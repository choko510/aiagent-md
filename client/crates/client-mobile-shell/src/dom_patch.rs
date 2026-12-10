//! Shared incremental DOM patch contract for Android WebView and iOS WKWebView.
//!
//! INVARIANT:
//! - Initial mount renders the static mobile skeleton ONCE.
//! - Subsequent updates compute minimal region diffs (`MobileDomPatch`) via `MobileDomPatchTracker`.
//! - `#v8-composer` and `#v8-input` are intentionally ABSENT from [`MobileDomPatchRegion`] so
//!   incremental patching can NEVER destroy composer focus, caret position, text selection,
//!   or Japanese IME composition state during streaming or background updates.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Identifies a patchable DOM region by its stable element ID.
///
/// INVARIANT: `#v8-composer` and `#v8-input` are intentionally ABSENT from this enum
/// so incremental patching can NEVER destroy composer focus or Japanese IME composition state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MobileDomPatchRegion {
    SpaceList,
    ChannelList,
    MessageList,
    StatusBar,
    ActivityPanel,
    AttachmentDrafts,
    ThemeLabel,
    ThemeTokens,
}

impl MobileDomPatchRegion {
    /// All patchable regions in deterministic order.
    pub const ALL: [Self; 8] = [
        Self::SpaceList,
        Self::ChannelList,
        Self::MessageList,
        Self::StatusBar,
        Self::ActivityPanel,
        Self::AttachmentDrafts,
        Self::ThemeLabel,
        Self::ThemeTokens,
    ];

    /// Stable DOM element ID in the shared mobile skeleton HTML.
    #[must_use]
    pub const fn element_id(self) -> &'static str {
        match self {
            Self::SpaceList => "v8-space-list",
            Self::ChannelList => "v8-channel-list",
            Self::MessageList => "v8-message-list",
            Self::StatusBar => "v8-status-bar",
            Self::ActivityPanel => "v8-activity-panel",
            Self::AttachmentDrafts => "v8-attachment-drafts",
            Self::ThemeLabel => "v8-theme-label",
            Self::ThemeTokens => "rust-theme-tokens",
        }
    }

    /// Whether the region should be updated via `textContent` instead of `innerHTML`.
    #[must_use]
    pub const fn is_text_only(self) -> bool {
        matches!(self, Self::ThemeLabel | Self::ThemeTokens)
    }
}

/// Shell-level attributes patched without rebuilding any DOM subtree.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MobileDomAttributes {
    pub drawer_open: bool,
    pub requires_reauth: bool,
    pub observe_hard_off: bool,
    pub right_panel_open: bool,
    pub theme_id: String,
    pub emergency_stop_active: bool,
    pub active_channel_id: Option<String>,
}

/// Complete snapshot of all patchable mobile DOM regions and shell attributes.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct MobileDomShellSnapshot {
    pub regions: BTreeMap<MobileDomPatchRegion, String>,
    pub attrs: MobileDomAttributes,
}

/// Single changed region serialized into [`MobileDomPatch`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MobileDomPatchItem {
    pub region: MobileDomPatchRegion,
    pub element_id: String,
    pub content: String,
    pub is_text_only: bool,
}

/// Serializable minimal incremental DOM patch consumed by Android WebView and iOS WKWebView.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MobileDomPatch {
    pub patch_seq: u64,
    pub changed_regions: Vec<MobileDomPatchItem>,
    pub attrs_changed: bool,
    pub attrs: MobileDomAttributes,
}

impl MobileDomPatch {
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.changed_regions.is_empty() && !self.attrs_changed
    }

    #[must_use]
    pub fn touches_region(&self, region: MobileDomPatchRegion) -> bool {
        self.changed_regions
            .iter()
            .any(|item| item.region == region)
    }
}

/// Tracks the last applied mobile DOM snapshot so each patch contains only real diffs.
#[derive(Debug, Clone, Default)]
pub struct MobileDomPatchTracker {
    last_snapshot: Option<MobileDomShellSnapshot>,
    patch_seq: u64,
    total_patches_applied: usize,
}

impl MobileDomPatchTracker {
    /// Computes minimal diffs against the last snapshot and commits the new snapshot.
    pub fn diff_and_commit(&mut self, next: MobileDomShellSnapshot) -> MobileDomPatch {
        let mut changed_regions = Vec::new();
        let attrs_changed = match &self.last_snapshot {
            None => {
                for (region, content) in &next.regions {
                    changed_regions.push(MobileDomPatchItem {
                        region: *region,
                        element_id: region.element_id().to_owned(),
                        content: content.clone(),
                        is_text_only: region.is_text_only(),
                    });
                }
                true
            }
            Some(prev) => {
                for (region, content) in &next.regions {
                    if prev.regions.get(region) != Some(content) {
                        changed_regions.push(MobileDomPatchItem {
                            region: *region,
                            element_id: region.element_id().to_owned(),
                            content: content.clone(),
                            is_text_only: region.is_text_only(),
                        });
                    }
                }
                prev.attrs != next.attrs
            }
        };

        let is_non_empty = !changed_regions.is_empty() || attrs_changed;
        if is_non_empty {
            self.patch_seq = self.patch_seq.saturating_add(1);
            self.total_patches_applied = self.total_patches_applied.saturating_add(1);
        }

        let patch = MobileDomPatch {
            patch_seq: self.patch_seq,
            changed_regions,
            attrs_changed,
            attrs: next.attrs.clone(),
        };
        self.last_snapshot = Some(next);
        patch
    }

    /// Resets the tracker (e.g., on skeleton remount or origin switch).
    pub fn reset(&mut self) {
        self.last_snapshot = None;
    }

    #[must_use]
    pub const fn patch_seq(&self) -> u64 {
        self.patch_seq
    }

    #[must_use]
    pub const fn total_patches_applied(&self) -> usize {
        self.total_patches_applied
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn composer_and_input_are_never_patchable_regions() {
        for region in MobileDomPatchRegion::ALL {
            let id = region.element_id();
            assert_ne!(id, "v8-composer");
            assert_ne!(id, "v8-input");
        }
    }

    #[test]
    fn tracker_emits_only_changed_regions_and_bumps_seq_on_real_diff() {
        let mut tracker = MobileDomPatchTracker::default();
        let mut snap1 = MobileDomShellSnapshot::default();
        snap1
            .regions
            .insert(MobileDomPatchRegion::MessageList, "<p>hello</p>".into());
        snap1
            .regions
            .insert(MobileDomPatchRegion::StatusBar, "<span>ok</span>".into());

        let p1 = tracker.diff_and_commit(snap1.clone());
        assert_eq!(p1.patch_seq, 1);
        assert_eq!(p1.changed_regions.len(), 2);
        assert!(p1.attrs_changed);

        // Identical snapshot produces empty patch without bumping seq.
        let p2 = tracker.diff_and_commit(snap1.clone());
        assert!(p2.is_empty());
        assert_eq!(p2.patch_seq, 1);
        assert_eq!(tracker.total_patches_applied(), 1);

        // Updating only MessageList touches only MessageList.
        let mut snap2 = snap1;
        snap2.regions.insert(
            MobileDomPatchRegion::MessageList,
            "<p>hello world</p>".into(),
        );
        let p3 = tracker.diff_and_commit(snap2);
        assert_eq!(p3.patch_seq, 2);
        assert_eq!(p3.changed_regions.len(), 1);
        assert!(p3.touches_region(MobileDomPatchRegion::MessageList));
        assert!(!p3.touches_region(MobileDomPatchRegion::StatusBar));
        assert!(!p3.attrs_changed);
    }
}
