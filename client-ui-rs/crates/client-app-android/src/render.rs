//! Local Rust-authored DOM HTML and CSS renderer for Android WebView (`WebViewAssetLoader`).
//!
//! Zero React, zero external script/CDN URLs. All dynamic text is escaped through
//! `client_view_model::escape_html` and markdown links through `sanitize_markdown_url`.

use crate::{AndroidAppSession, MIN_TOUCH_TARGET_DP};
use client_core::{AuthStatus, MessageRole, ObserveFreshness, PrimarySection, RightPanel};
use client_theme::ThemeSnapshot;
use client_view_model::{
    ChannelDrawerEdge, DesignTokensProjection, MarkdownBlock, MarkdownInline, SpaceRailOrientation,
    escape_html, parse_markdown, sanitize_markdown_url,
};
use std::fmt::Write as _;

/// Generates `:root { ... }` CSS custom properties from the active [`ThemeSnapshot`].
#[must_use]
pub fn render_theme_css(theme: &ThemeSnapshot) -> String {
    let tokens = DesignTokensProjection::from_theme(theme);
    tokens.to_css_root_block()
}

/// Renders the complete, self-contained Rust-authored DOM HTML fragment for the Android shell.
///
/// Enforces:
/// - Discord-style left vertical Space rail (`SpaceRailOrientation::LeftVertical`)
/// - Left-edge slide-over channel list drawer (`ChannelDrawerEdge::Left`)
/// - Minimum touch target `>= 48dp` (`MIN_TOUCH_TARGET_DP`) on all interactive controls
/// - Non-overridable trusted shell strip (re-auth / auth status / approvals / emergency stop)
/// - Observe hard-off & background-wiped state visibility
#[must_use]
pub fn render_shell_html(session: &AndroidAppSession) -> String {
    let layout = session.mobile_layout();
    debug_assert_eq!(layout.space_rail_orientation, SpaceRailOrientation::LeftVertical);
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
        "<div class=\"v8-mobile-shell\" data-platform=\"android\" data-rail-orientation=\"left-vertical\" data-drawer-edge=\"left\" data-drawer-state=\"{drawer_attr}\" data-min-touch-dp=\"{MIN_TOUCH_TARGET_DP}\" data-requires-reauth=\"{reauth_attr}\" data-observe-hard-off=\"{observe_hard_off}\">"
    );

    // 1. Trusted Shell Header (non-overridable, protected z-index)
    let _ = writeln!(
        html,
        "  <header class=\"trusted-shell-bar\" role=\"banner\" aria-label=\"Trusted Session Status\">"
    );
    let auth_badge = match &session.state.session.status {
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
        _ => "<span class=\"badge badge-muted\">Signed out</span>".to_owned(),
    };
    let _ = writeln!(
        html,
        "    <button type=\"button\" class=\"touch-target drawer-toggle\" data-action=\"toggle_channel_drawer\" aria-label=\"Toggle channels\" aria-expanded=\"{}\">&#9776;</button>",
        layout.channel_drawer_open
    );
    let _ = writeln!(html, "    <div class=\"trusted-status\">{auth_badge}</div>");
    let _ = writeln!(
        html,
        "    <button type=\"button\" class=\"touch-target theme-toggle\" data-action=\"cycle_theme\" aria-label=\"Switch theme\">{}</button>",
        escape_html(session.theme_preset.label())
    );
    if trusted_vm.emergency_stop.active {
        let _ = writeln!(
            html,
            "    <button type=\"button\" class=\"touch-target emergency-stop\" data-action=\"emergency_stop\" aria-label=\"Emergency Stop\">STOP</button>"
        );
    }
    let _ = writeln!(html, "  </header>");

    // 2. Main workspace row: Discord-style LEFT VERTICAL Space rail + channel drawer + main pane
    let _ = writeln!(html, "  <div class=\"v8-workspace-body\">");

    let active_space = session.active_space_id();

    // 2a. Left Vertical Space Rail (top horizontal server rail is strictly forbidden)
    let _ = writeln!(
        html,
        "    <nav class=\"space-rail-left\" data-rail-orientation=\"left-vertical\" aria-label=\"Spaces\">"
    );
    let home_selected = matches!(session.state.navigation.section, PrimarySection::Home);
    let _ = writeln!(
        html,
        "      <button type=\"button\" class=\"touch-target space-pill{}\" data-action=\"open_home\" aria-label=\"Home\" aria-current=\"{}\">H</button>",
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
            "      <button type=\"button\" class=\"touch-target space-pill{}\" data-action=\"select_space\" data-space-id=\"{}\" aria-label=\"{}\" aria-current=\"{}\">{}</button>",
            if active { " is-active" } else { "" },
            escape_html(&space.space_id),
            escape_html(&space.name),
            if active { "page" } else { "false" },
            escape_html(&initial)
        );
    }
    let _ = writeln!(html, "    </nav>");

    // 2b. Left-edge Channel List Drawer
    let drawer_class = if layout.channel_drawer_open {
        "channel-drawer is-open"
    } else {
        "channel-drawer"
    };
    let _ = writeln!(
        html,
        "    <aside class=\"{drawer_class}\" data-drawer-edge=\"left\" aria-label=\"Channel List\">"
    );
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
    let _ = writeln!(
        html,
        "      <div class=\"drawer-header\"><span>Channels</span><button type=\"button\" class=\"touch-target drawer-close\" data-action=\"close_channel_drawer\" aria-label=\"Close channels\">&times;</button></div>"
    );
    let _ = writeln!(html, "      <ul class=\"channel-list\" role=\"list\">");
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
                "        <li><button type=\"button\" class=\"touch-target channel-item{}\" data-action=\"select_channel\" data-space-id=\"{}\" data-channel-id=\"{}\"># {}</button></li>",
                if is_active { " is-active" } else { "" },
                escape_html(&ch.space_id),
                escape_html(&ch.channel_id),
                escape_html(&ch.name)
            );
        }
    }
    let _ = writeln!(html, "      </ul>");
    let _ = writeln!(html, "    </aside>");

    // 2c. Main Timeline & Composer Pane
    let _ = writeln!(html, "    <main class=\"v8-main-pane\" role=\"main\">");

    // Observe security status strip (always fails closed in production hard-off)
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
            "      <section class=\"observe-banner\" data-observe-panel=\"true\" aria-live=\"polite\">{}</section>",
            escape_html(observe_msg)
        );
    }

    // Re-auth banner inside main pane when resume requires re-authorization
    if session.requires_reauth {
        let _ = writeln!(
            html,
            "      <section class=\"reauth-notice\" role=\"alert\" data-reauth-required=\"true\">App resumed from background. Re-authorize session before reconnecting SSE/Observe streams.</section>"
        );
    }

    // Chat timeline
    let _ = writeln!(
        html,
        "      <section class=\"timeline\" aria-label=\"Messages\" role=\"log\">"
    );
    if session.state.chat.messages.is_empty() {
        let _ = writeln!(
            html,
            "        <div class=\"timeline-empty\">Select a channel or send a message to begin.</div>"
        );
    } else {
        for msg in &session.state.chat.messages {
            let role_class = match msg.role {
                MessageRole::User => "msg-user",
                MessageRole::Assistant => "msg-assistant",
                MessageRole::System => "msg-system",
            };
            let rendered_body = render_safe_markdown(&msg.content);
            let _ = writeln!(
                html,
                "        <article class=\"message {role_class}\" data-message-id=\"{}\"><div class=\"message-body\">{rendered_body}</div></article>",
                escape_html(&msg.id)
            );
        }
    }
    let _ = writeln!(html, "      </section>");

    // Composer with 48dp touch targets and IME composition preservation
    let _ = writeln!(
        html,
        "      <form class=\"composer-bar\" data-composer=\"true\" autocomplete=\"off\">"
    );
    let _ = writeln!(
        html,
        "        <button type=\"button\" class=\"touch-target attach-btn\" data-action=\"pick_attachment\" aria-label=\"Attach file\">+</button>"
    );
    let _ = writeln!(
        html,
        "        <textarea id=\"v8-composer-input\" class=\"composer-input\" rows=\"1\" placeholder=\"Message...\" aria-label=\"Message input\">{}</textarea>",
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
