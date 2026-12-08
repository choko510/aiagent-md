//! Local Rust-authored DOM HTML, CSS, and Incremental DOM Patch renderer for Android WebView.
//!
//! Zero React, zero external script/CDN URLs. All dynamic text is escaped through
//! `client_view_model::escape_html` and markdown links through `sanitize_markdown_url`.
//!
//! Incremental DOM Patching (B-03):
//! - Initial mount renders the static skeleton ONCE (`render_skeleton_html`).
//! - Subsequent updates compute minimal region diffs (`MobileDomPatch` via `MobileDomPatchTracker`).
//! - `#v8-composer` and `#v8-input` are NEVER included in any patch region, preserving
//!   Japanese IME composition state, caret, selection, and draft text under 50Hz+ streaming.

use crate::{AndroidAppSession, MIN_TOUCH_TARGET_DP};
use client_core::{
    AttachmentUploadStatus, AuthStatus, MessageRole, ObserveFreshness, PrimarySection, RightPanel,
};
use client_theme::ThemeSnapshot;
use client_view_model::{
    ChannelDrawerEdge, DesignTokensProjection, MarkdownBlock, MarkdownInline, SpaceRailOrientation,
    escape_html, parse_markdown, sanitize_markdown_url,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt::Write as _;

/// Generates `:root { ... }` CSS custom properties from the active [`ThemeSnapshot`].
#[must_use]
pub fn render_theme_css(theme: &ThemeSnapshot) -> String {
    let tokens = DesignTokensProjection::from_theme(theme);
    tokens.to_css_root_block()
}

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
    /// Stable DOM element ID in `spaces_v8_mobile.html` / `render_skeleton_html`.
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

/// Single changed region serialized into `MobileDomPatch`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MobileDomPatchItem {
    pub region: MobileDomPatchRegion,
    pub element_id: String,
    pub content: String,
    pub is_text_only: bool,
}

/// Serializable minimal incremental DOM patch returned by `nativeRenderPatchJson`.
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
        self.changed_regions.iter().any(|item| item.region == region)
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

    /// Resets the tracker (e.g., on skeleton remount).
    pub fn reset(&mut self) {
        self.last_snapshot = None;
    }

    #[must_use]
    pub const fn total_patches_applied(&self) -> usize {
        self.total_patches_applied
    }
}

/// Renders the static mobile skeleton DOM ONCE at initial mount.
///
/// `#v8-composer` and `#v8-input` are created once here and NEVER rebuilt by patches.
#[must_use]
pub fn render_skeleton_html(session: &AndroidAppSession) -> String {
    let layout = session.mobile_layout();
    debug_assert_eq!(
        layout.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    debug_assert_eq!(layout.channel_drawer_edge, ChannelDrawerEdge::Left);
    debug_assert!(layout.min_touch_target_dp >= MIN_TOUCH_TARGET_DP);

    let theme_css = render_theme_css(&session.state.active_theme);
    let drawer_attr = if layout.channel_drawer_open {
        "open"
    } else {
        "closed"
    };
    let drawer_class = if layout.channel_drawer_open {
        "channel-drawer is-open"
    } else {
        "channel-drawer"
    };
    let reauth_attr = if session.requires_reauth {
        "true"
    } else {
        "false"
    };
    let observe_hard_off = if session.state.browser_observe.production_hard_off {
        "true"
    } else {
        "false"
    };

    let mut html = String::with_capacity(4096);
    let _ = writeln!(html, "<style id=\"rust-theme-tokens\">{theme_css}</style>");
    let _ = writeln!(
        html,
        "<div id=\"v8-mobile-shell\" class=\"v8-mobile-shell\" data-platform=\"android\" data-rail-orientation=\"left-vertical\" data-drawer-edge=\"left\" data-drawer-state=\"{drawer_attr}\" data-min-touch-dp=\"{MIN_TOUCH_TARGET_DP}\" data-requires-reauth=\"{reauth_attr}\" data-observe-hard-off=\"{observe_hard_off}\">"
    );
    let _ = writeln!(
        html,
        "  <header class=\"trusted-shell-bar\" role=\"banner\" aria-label=\"Trusted Session Status\">"
    );
    let _ = writeln!(
        html,
        "    <button id=\"v8-drawer-toggle\" type=\"button\" class=\"touch-target drawer-toggle\" data-action=\"toggle_channel_drawer\" aria-label=\"Toggle channels\" aria-expanded=\"{}\">&#9776;</button>",
        layout.channel_drawer_open
    );
    let _ = writeln!(
        html,
        "    <div id=\"v8-status-bar\" class=\"trusted-status\" role=\"status\" aria-live=\"polite\"></div>"
    );
    let _ = writeln!(
        html,
        "    <button id=\"v8-theme-label\" type=\"button\" class=\"touch-target theme-toggle\" data-action=\"cycle_theme\" aria-label=\"Switch theme\">{}</button>",
        escape_html(session.theme_preset.label())
    );
    let _ = writeln!(html, "  </header>");
    let _ = writeln!(
        html,
        "  <div id=\"v8-error-banner\" class=\"error-banner\" role=\"alert\" aria-live=\"assertive\" hidden></div>"
    );
    let _ = writeln!(html, "  <div class=\"v8-workspace-body\">");
    let _ = writeln!(
        html,
        "    <nav id=\"v8-space-list\" class=\"space-rail-left\" data-rail-orientation=\"left-vertical\" aria-label=\"Spaces\"></nav>"
    );
    let _ = writeln!(
        html,
        "    <aside id=\"v8-channel-drawer\" class=\"{drawer_class}\" data-drawer-edge=\"left\" aria-label=\"Channel List\">"
    );
    let _ = writeln!(
        html,
        "      <div class=\"drawer-header\"><span>Channels</span><button type=\"button\" class=\"touch-target drawer-close\" data-action=\"close_channel_drawer\" aria-label=\"Close channels\">&times;</button></div>"
    );
    let _ = writeln!(
        html,
        "      <ul id=\"v8-channel-list\" class=\"channel-list\" role=\"list\"></ul>"
    );
    let _ = writeln!(html, "    </aside>");
    let _ = writeln!(html, "    <main class=\"v8-main-pane\" role=\"main\">");
    let _ = writeln!(
        html,
        "      <section id=\"v8-activity-panel\" class=\"activity-panel\" aria-live=\"polite\"></section>"
    );
    let _ = writeln!(
        html,
        "      <section id=\"v8-feed\" class=\"timeline\" aria-label=\"Messages\" role=\"log\"><div id=\"v8-message-list\" class=\"v8-message-list\"></div></section>"
    );
    let _ = writeln!(
        html,
        "      <div id=\"v8-attachment-drafts\" class=\"attachment-drafts\" aria-label=\"Attachments\"></div>"
    );
    let _ = writeln!(
        html,
        "      <form id=\"v8-composer\" class=\"composer-bar\" data-composer=\"true\" autocomplete=\"off\">"
    );
    let _ = writeln!(
        html,
        "        <button type=\"button\" class=\"touch-target attach-btn\" data-action=\"pick_attachment\" aria-label=\"Attach file\">+</button>"
    );
    let _ = writeln!(
        html,
        "        <textarea id=\"v8-input\" class=\"composer-input\" rows=\"1\" placeholder=\"Message...\" aria-label=\"Message input\"></textarea>"
    );
    let _ = writeln!(
        html,
        "        <button type=\"submit\" class=\"touch-target send-btn\" data-action=\"submit_draft\" aria-label=\"Send message\">Send</button>"
    );
    let _ = writeln!(html, "      </form>");
    let _ = writeln!(html, "    </main>");
    let _ = writeln!(html, "  </div>");
    let _ = writeln!(html, "</div>");
    html
}

/// Captures the current patchable DOM snapshot from [`AndroidAppSession`].
#[must_use]
pub fn snapshot_from_session(session: &AndroidAppSession) -> MobileDomShellSnapshot {
    let layout = session.mobile_layout();
    let trusted_vm = session.trusted_shell_view_model();

    let mut regions = BTreeMap::new();
    regions.insert(
        MobileDomPatchRegion::ThemeTokens,
        render_theme_css(&session.state.active_theme),
    );
    regions.insert(
        MobileDomPatchRegion::ThemeLabel,
        session.theme_preset.label().to_owned(),
    );
    regions.insert(
        MobileDomPatchRegion::StatusBar,
        render_status_bar_inner(session),
    );
    regions.insert(
        MobileDomPatchRegion::SpaceList,
        render_space_list_inner(session),
    );
    regions.insert(
        MobileDomPatchRegion::ChannelList,
        render_channel_list_inner(session),
    );
    regions.insert(
        MobileDomPatchRegion::ActivityPanel,
        render_activity_panel_inner(session),
    );
    regions.insert(
        MobileDomPatchRegion::MessageList,
        render_message_list_inner(session),
    );
    regions.insert(
        MobileDomPatchRegion::AttachmentDrafts,
        render_attachment_drafts_inner(session),
    );

    let attrs = MobileDomAttributes {
        drawer_open: layout.channel_drawer_open,
        requires_reauth: session.requires_reauth,
        observe_hard_off: session.state.browser_observe.production_hard_off,
        right_panel_open: layout.right_panel_sheet_open,
        theme_id: session.state.active_theme.id.clone(),
        emergency_stop_active: trusted_vm.emergency_stop.active,
        active_channel_id: session
            .state
            .navigation
            .active_channel_id()
            .map(str::to_owned)
            .or_else(|| session.state.chat.channel_id.clone()),
    };

    MobileDomShellSnapshot { regions, attrs }
}

fn render_status_bar_inner(session: &AndroidAppSession) -> String {
    match &session.state.session.status {
        AuthStatus::Authenticated if !session.requires_reauth => {
            let principal = session
                .state
                .session
                .principal_label
                .as_deref()
                .unwrap_or("operator");
            format!(
                "<span class=\"badge badge-ok\">Authenticated: {}</span>",
                escape_html(principal)
            )
        }
        AuthStatus::NeedsReauth { reason } => format!(
            "<span class=\"badge badge-warn\" data-reauth-banner=\"true\">Re-authorization required: {}</span>",
            escape_html(reason)
        ),
        _ if session.requires_reauth => {
            "<span class=\"badge badge-warn\" data-reauth-banner=\"true\">Session re-authorization required</span>".to_owned()
        }
        AuthStatus::Authenticating => {
            "<span class=\"badge badge-muted\">Verifying session...</span>".to_owned()
        }
        _ => "<span class=\"badge badge-muted\">Signed out</span>".to_owned(),
    }
}

fn render_space_list_inner(session: &AndroidAppSession) -> String {
    let active_space = session.active_space_id();
    let home_selected = matches!(session.state.navigation.section, PrimarySection::Home);
    let mut html = String::new();
    let _ = writeln!(
        html,
        "<button type=\"button\" class=\"touch-target space-pill{}\" data-action=\"open_home\" aria-label=\"Home\" aria-current=\"{}\">H</button>",
        if home_selected { " is-active" } else { "" },
        if home_selected { "page" } else { "false" }
    );
    for space in &session.state.navigation.spaces {
        let active = active_space.as_deref() == Some(space.space_id.as_str());
        let initial = space
            .name
            .chars()
            .next()
            .unwrap_or('S')
            .to_uppercase()
            .to_string();
        let _ = writeln!(
            html,
            "<button type=\"button\" class=\"touch-target space-pill{}\" data-action=\"select_space\" data-space-id=\"{}\" aria-label=\"{}\" aria-current=\"{}\">{}</button>",
            if active { " is-active" } else { "" },
            escape_html(&space.space_id),
            escape_html(&space.name),
            if active { "page" } else { "false" },
            escape_html(&initial)
        );
    }
    html
}

fn render_channel_list_inner(session: &AndroidAppSession) -> String {
    let active_space = session.active_space_id();
    let active_space_id = active_space
        .as_deref()
        .or_else(|| {
            session
                .state
                .navigation
                .spaces
                .first()
                .map(|s| s.space_id.as_str())
        })
        .unwrap_or("dev");

    let mut html = String::new();
    if let Some(channels) = session
        .state
        .navigation
        .channels_by_space
        .get(active_space_id)
    {
        for ch in channels {
            let is_active =
                session.state.navigation.active_channel_id() == Some(ch.channel_id.as_str());
            let _ = writeln!(
                html,
                "<li><button type=\"button\" class=\"touch-target channel-item{}\" data-action=\"select_channel\" data-space-id=\"{}\" data-channel-id=\"{}\"># {}</button></li>",
                if is_active { " is-active" } else { "" },
                escape_html(&ch.space_id),
                escape_html(&ch.channel_id),
                escape_html(&ch.name)
            );
        }
    }
    html
}

fn render_activity_panel_inner(session: &AndroidAppSession) -> String {
    let mut html = String::new();
    if matches!(
        session.state.navigation.right_panel,
        RightPanel::BrowserObserve { .. }
    ) {
        let observe_msg = if session.state.browser_observe.production_hard_off {
            "Browser Observe is disabled (production hard-off)."
        } else if !session.state.browser_observe.has_frame() {
            match session.state.browser_observe.freshness {
                ObserveFreshness::Disconnected => "Observe disconnected (frame buffer wiped).",
                ObserveFreshness::PrivacyBlocked => "Observe privacy-blocked (frame wiped).",
                ObserveFreshness::Revoked => "Observe session revoked (frame wiped).",
                ObserveFreshness::Stale => "Observe stale (frame wiped).",
                ObserveFreshness::Paused => "Observe paused.",
                ObserveFreshness::Live => "Waiting for live frame...",
            }
        } else {
            "Observe live frame active (read-only)."
        };
        let _ = writeln!(
            html,
            "<div class=\"observe-banner\" data-observe-panel=\"true\"><span>{}</span><button type=\"button\" class=\"touch-target panel-close\" data-action=\"close_right_panel\" aria-label=\"Close panel\">&times;</button></div>",
            escape_html(observe_msg)
        );
    }

    if session.requires_reauth {
        let _ = writeln!(
            html,
            "<div class=\"reauth-notice\" role=\"alert\" data-reauth-required=\"true\">App resumed from background. Re-authorize session before reconnecting SSE/Observe streams.</div>"
        );
    }

    let badges = &session.state.activity.badge_counts;
    if badges.running_runs > 0 || badges.pending_approvals > 0 || badges.active_watches > 0 {
        let _ = writeln!(
            html,
            "<div class=\"activity-strip\">Runs: {} | Approvals: {} | Watches: {}</div>",
            badges.running_runs, badges.pending_approvals, badges.active_watches
        );
    }
    html
}

fn render_message_list_inner(session: &AndroidAppSession) -> String {
    let mut html = String::new();
    if session.state.chat.messages.is_empty() && session.state.chat.active_streams.is_empty() {
        let _ = writeln!(
            html,
            "<div class=\"timeline-empty\">Select a channel or send a message to begin.</div>"
        );
        return html;
    }

    for msg in &session.state.chat.messages {
        let role_class = match msg.role {
            MessageRole::User => "msg-user",
            MessageRole::Assistant => "msg-assistant",
            MessageRole::System => "msg-system",
        };
        let rendered_body = render_safe_markdown(&msg.content);
        let attach_badge = if msg.artifact_ids.is_empty() {
            String::new()
        } else {
            format!(
                "<div class=\"message-attachments\">Attachments: {}</div>",
                msg.artifact_ids.len()
            )
        };
        let _ = writeln!(
            html,
            "<article class=\"message {role_class}\" data-message-id=\"{}\"><div class=\"message-body\">{rendered_body}</div>{attach_badge}</article>",
            escape_html(&msg.id)
        );
    }

    for run in session.state.chat.active_streams.values() {
        let rendered = render_safe_markdown(&run.accumulated_text);
        let _ = writeln!(
            html,
            "<article class=\"message msg-assistant msg-streaming\" data-run-id=\"{}\"><div class=\"message-body\">{rendered}</div></article>",
            escape_html(&run.run_id)
        );
    }

    html
}

fn render_attachment_drafts_inner(session: &AndroidAppSession) -> String {
    if session.state.chat.attachments.is_empty() {
        return String::new();
    }
    let mut html = String::new();
    for att in &session.state.chat.attachments {
        let (status_label, action_attr) = match &att.status {
            AttachmentUploadStatus::Pending | AttachmentUploadStatus::Uploading => {
                ("Uploading...", "cancel_attachment_upload")
            }
            AttachmentUploadStatus::Completed => ("Ready", "remove_attachment_draft"),
            AttachmentUploadStatus::Failed { reason } => {
                let _ = writeln!(
                    html,
                    "<div class=\"attachment-chip is-failed\" data-local-id=\"{}\"><span>{} (Failed: {})</span><button type=\"button\" class=\"touch-target chip-remove\" data-action=\"remove_attachment_draft\" data-local-id=\"{}\" aria-label=\"Remove attachment\">&times;</button></div>",
                    escape_html(&att.local_id),
                    escape_html(&att.file_name),
                    escape_html(reason),
                    escape_html(&att.local_id)
                );
                continue;
            }
        };
        let _ = writeln!(
            html,
            "<div class=\"attachment-chip\" data-local-id=\"{}\"><span>{} ({})</span><button type=\"button\" class=\"touch-target chip-remove\" data-action=\"{action_attr}\" data-local-id=\"{}\" aria-label=\"Remove attachment\">&times;</button></div>",
            escape_html(&att.local_id),
            escape_html(&att.file_name),
            status_label,
            escape_html(&att.local_id)
        );
    }
    html
}

/// Renders the complete, self-contained Rust-authored DOM HTML fragment for diagnostics & host tests.
///
/// NOTE: Production WebView rendering uses `render_skeleton_html` (once) + `MobileDomPatch`
/// so `#v8-composer` / `#v8-input` are never rebuilt.
#[must_use]
pub fn render_shell_html(session: &AndroidAppSession) -> String {
    let layout = session.mobile_layout();
    debug_assert_eq!(
        layout.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    debug_assert_eq!(layout.channel_drawer_edge, ChannelDrawerEdge::Left);
    debug_assert!(layout.min_touch_target_dp >= MIN_TOUCH_TARGET_DP);

    let trusted_vm = session.trusted_shell_view_model();
    let theme_css = render_theme_css(&session.state.active_theme);

    let mut html = String::with_capacity(8192);
    let _ = writeln!(html, "<style id=\"rust-theme-tokens\">{theme_css}</style>");
    let drawer_attr = if layout.channel_drawer_open {
        "open"
    } else {
        "closed"
    };
    let reauth_attr = if session.requires_reauth {
        "true"
    } else {
        "false"
    };
    let observe_hard_off = if session.state.browser_observe.production_hard_off {
        "true"
    } else {
        "false"
    };

    let _ = writeln!(
        html,
        "<div id=\"v8-mobile-shell\" class=\"v8-mobile-shell\" data-platform=\"android\" data-rail-orientation=\"left-vertical\" data-drawer-edge=\"left\" data-drawer-state=\"{drawer_attr}\" data-min-touch-dp=\"{MIN_TOUCH_TARGET_DP}\" data-requires-reauth=\"{reauth_attr}\" data-observe-hard-off=\"{observe_hard_off}\">"
    );

    let _ = writeln!(
        html,
        "  <header class=\"trusted-shell-bar\" role=\"banner\" aria-label=\"Trusted Session Status\">"
    );
    let _ = writeln!(
        html,
        "    <button type=\"button\" class=\"touch-target drawer-toggle\" data-action=\"toggle_channel_drawer\" aria-label=\"Toggle channels\" aria-expanded=\"{}\">&#9776;</button>",
        layout.channel_drawer_open
    );
    let _ = writeln!(
        html,
        "    <div id=\"v8-status-bar\" class=\"trusted-status\">{}</div>",
        render_status_bar_inner(session)
    );
    let _ = writeln!(
        html,
        "    <button id=\"v8-theme-label\" type=\"button\" class=\"touch-target theme-toggle\" data-action=\"cycle_theme\" aria-label=\"Switch theme\">{}</button>",
        escape_html(session.theme_preset.label())
    );
    if trusted_vm.emergency_stop.active {
        let _ = writeln!(
            html,
            "    <button type=\"button\" class=\"touch-target emergency-stop\" aria-label=\"Emergency Stop\">STOP</button>"
        );
    }
    let _ = writeln!(html, "  </header>");

    let _ = writeln!(html, "  <div class=\"v8-workspace-body\">");
    let _ = writeln!(
        html,
        "    <nav id=\"v8-space-list\" class=\"space-rail-left\" data-rail-orientation=\"left-vertical\" aria-label=\"Spaces\">{}</nav>",
        render_space_list_inner(session)
    );

    let drawer_class = if layout.channel_drawer_open {
        "channel-drawer is-open"
    } else {
        "channel-drawer"
    };
    let _ = writeln!(
        html,
        "    <aside id=\"v8-channel-drawer\" class=\"{drawer_class}\" data-drawer-edge=\"left\" aria-label=\"Channel List\">"
    );
    let _ = writeln!(
        html,
        "      <div class=\"drawer-header\"><span>Channels</span><button type=\"button\" class=\"touch-target drawer-close\" data-action=\"close_channel_drawer\" aria-label=\"Close channels\">&times;</button></div>"
    );
    let _ = writeln!(
        html,
        "      <ul id=\"v8-channel-list\" class=\"channel-list\" role=\"list\">{}</ul>",
        render_channel_list_inner(session)
    );
    let _ = writeln!(html, "    </aside>");

    let _ = writeln!(html, "    <main class=\"v8-main-pane\" role=\"main\">");
    let _ = writeln!(
        html,
        "      <section id=\"v8-activity-panel\" class=\"activity-panel\" aria-live=\"polite\">{}</section>",
        render_activity_panel_inner(session)
    );
    let _ = writeln!(
        html,
        "      <section id=\"v8-feed\" class=\"timeline\" aria-label=\"Messages\" role=\"log\"><div id=\"v8-message-list\" class=\"v8-message-list\">{}</div></section>",
        render_message_list_inner(session)
    );
    let _ = writeln!(
        html,
        "      <div id=\"v8-attachment-drafts\" class=\"attachment-drafts\" aria-label=\"Attachments\">{}</div>",
        render_attachment_drafts_inner(session)
    );
    let _ = writeln!(
        html,
        "      <form id=\"v8-composer\" class=\"composer-bar\" data-composer=\"true\" autocomplete=\"off\">"
    );
    let _ = writeln!(
        html,
        "        <button type=\"button\" class=\"touch-target attach-btn\" data-action=\"pick_attachment\" aria-label=\"Attach file\">+</button>"
    );
    let _ = writeln!(
        html,
        "        <textarea id=\"v8-input\" class=\"composer-input\" rows=\"1\" placeholder=\"Message...\" aria-label=\"Message input\">{}</textarea>",
        escape_html(&session.state.chat.draft_text)
    );
    let _ = writeln!(
        html,
        "        <button type=\"submit\" class=\"touch-target send-btn\" data-action=\"submit_draft\" aria-label=\"Send message\">Send</button>"
    );
    let _ = writeln!(html, "      </form>");
    let _ = writeln!(html, "    </main>");
    let _ = writeln!(html, "  </div>");
    let _ = writeln!(html, "</div>");
    html
}

/// Renders untrusted Markdown into safe HTML using `client-view-model`'s pure-Rust parser.
#[must_use]
pub fn render_safe_markdown(input: &str) -> String {
    let blocks = parse_markdown(input);
    let mut out = String::new();
    render_blocks(&blocks, &mut out);
    out
}

fn render_blocks(blocks: &[MarkdownBlock], out: &mut String) {
    for block in blocks {
        match block {
            MarkdownBlock::Paragraph { inlines } => {
                out.push_str("<p>");
                render_inlines(inlines, out);
                out.push_str("</p>");
            }
            MarkdownBlock::Heading { level, inlines } => {
                let tag = (*level).clamp(1, 6);
                let _ = write!(out, "<h{tag}>");
                render_inlines(inlines, out);
                let _ = write!(out, "</h{tag}>");
            }
            MarkdownBlock::CodeBlock { language, code } => {
                if let Some(lang) = language {
                    let _ = write!(
                        out,
                        "<pre><code class=\"lang-{}\">{}</code></pre>",
                        escape_html(lang),
                        escape_html(code)
                    );
                } else {
                    let _ = write!(out, "<pre><code>{}</code></pre>", escape_html(code));
                }
            }
            MarkdownBlock::BulletList { items } => {
                out.push_str("<ul>");
                for item in items {
                    out.push_str("<li>");
                    render_inlines(item, out);
                    out.push_str("</li>");
                }
                out.push_str("</ul>");
            }
            MarkdownBlock::OrderedList { items, .. } => {
                out.push_str("<ol>");
                for item in items {
                    out.push_str("<li>");
                    render_inlines(item, out);
                    out.push_str("</li>");
                }
                out.push_str("</ol>");
            }
            MarkdownBlock::Blockquote { blocks: inner } => {
                out.push_str("<blockquote>");
                render_blocks(inner, out);
                out.push_str("</blockquote>");
            }
            MarkdownBlock::ThematicBreak => {
                out.push_str("<hr />");
            }
            MarkdownBlock::Table { headers, rows, .. } => {
                out.push_str("<table><thead><tr>");
                for h in headers {
                    out.push_str("<th>");
                    render_inlines(h, out);
                    out.push_str("</th>");
                }
                out.push_str("</tr></thead><tbody>");
                for row in rows {
                    out.push_str("<tr>");
                    for cell in row {
                        out.push_str("<td>");
                        render_inlines(cell, out);
                        out.push_str("</td>");
                    }
                    out.push_str("</tr>");
                }
                out.push_str("</tbody></table>");
            }
        }
    }
}

fn render_inlines(inlines: &[MarkdownInline], out: &mut String) {
    for inline in inlines {
        match inline {
            MarkdownInline::Text { text } => out.push_str(&escape_html(text)),
            MarkdownInline::Bold { children } => {
                out.push_str("<strong>");
                render_inlines(children, out);
                out.push_str("</strong>");
            }
            MarkdownInline::Italic { children } => {
                out.push_str("<em>");
                render_inlines(children, out);
                out.push_str("</em>");
            }
            MarkdownInline::Code { code } => {
                let _ = write!(out, "<code>{}</code>", escape_html(code));
            }
            MarkdownInline::Link { label, url } => {
                if let Some(safe) = sanitize_markdown_url(url) {
                    let _ = write!(
                        out,
                        "<a href=\"{}\" rel=\"noopener noreferrer\">{}</a>",
                        escape_html(&safe),
                        escape_html(label)
                    );
                } else {
                    out.push_str(&escape_html(label));
                }
            }
        }
    }
}
