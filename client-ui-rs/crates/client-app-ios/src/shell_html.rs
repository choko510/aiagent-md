//! Zero-React Rust-authored HTML/CSS shell renderer for the iOS WKWebView (`aiagent-app://`).
//!
//! Shares `client-theme` and `client-view-model` tokens and enforces all mobile UX/security
//! invariants at render time:
//! - Discord-style left vertical Space rail + left slide-over channel drawer (no top server rail)
//! - Minimum touch target >= 44pt (`44px` CSS logical pixels) on every interactive element
//! - iOS safe-area insets (`env(safe-area-inset-*)` + dynamic bridge overrides)
//! - Japanese IME composition guard (`compositionstart`/`compositionend` + 50ms Safari guard)
//! - Trusted shell bar (`z-index >= TRUSTED_SHELL_Z_INDEX`, `min-height >= TRUSTED_SHELL_MIN_HEIGHT_PX`)
//! - Strict CSP with zero external network script/style/frame loads

use crate::session::{IosSession, MIN_TOUCH_TARGET_PT};
use client_core::ObserveFreshness;
use client_view_model::{
    ChannelDrawerEdge, DEFAULT_SAFARI_IME_GUARD_MS, DesignTokensProjection, IME_PROCESS_KEY_CODE,
    SpaceRailOrientation, TRUSTED_SHELL_MIN_HEIGHT_PX, TRUSTED_SHELL_Z_INDEX, escape_html,
};

/// Renders the complete self-contained HTML5 document for `aiagent-app://shell/index.html`.
#[must_use]
pub fn render_ios_shell_html(session: &IosSession) -> String {
    let tokens = DesignTokensProjection::from_theme(&session.app.active_theme);
    let mut css_vars = String::new();
    for (k, v) in &tokens.css_custom_properties {
        css_vars.push_str(&format!("  {k}: {v};\n"));
    }
    let layout = &session.mobile_layout;
    let insets = &session.safe_area_insets;
    let active_space = session.active_space_id();
    let active_channel = session.app.navigation.active_channel_id();

    let rail_orientation = match layout.space_rail_orientation {
        SpaceRailOrientation::LeftVertical => "left-vertical",
    };
    let drawer_edge = match layout.channel_drawer_edge {
        ChannelDrawerEdge::Left => "left",
    };
    let drawer_open_attr = if layout.channel_drawer_open {
        "true"
    } else {
        "false"
    };

    let mut space_buttons_html = String::new();
    for space in &session.app.navigation.spaces {
        let is_selected = active_space.as_deref() == Some(space.space_id.as_str());
        let selected_class = if is_selected {
            "space-item active"
        } else {
            "space-item"
        };
        let aria_current = if is_selected {
            " aria-current=\"page\""
        } else {
            ""
        };
        let monogram: String = space
            .name
            .chars()
            .next()
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_else(|| "S".to_string());
        let id_esc = escape_html(&space.space_id);
        let name_esc = escape_html(&space.name);
        let mono_esc = escape_html(&monogram);
        space_buttons_html.push_str(&format!(
            "<button type=\"button\" class=\"{selected_class}\" data-space-id=\"{id_esc}\" aria-label=\"Space: {name_esc}\"{aria_current} data-action=\"select_space\">{mono_esc}</button>"
        ));
    }

    let mut channel_items_html = String::new();
    let channels_for_space = active_space
        .as_deref()
        .and_then(|sid| session.app.navigation.channels_by_space.get(sid));
    if let Some(channels) = channels_for_space {
        for ch in channels {
            let selected_class = if active_channel == Some(ch.channel_id.as_str()) {
                "channel-item active"
            } else {
                "channel-item"
            };
            let sp_esc = escape_html(&ch.space_id);
            let ch_esc = escape_html(&ch.channel_id);
            let name_esc = escape_html(&ch.name);
            channel_items_html.push_str(&format!(
                "<button type=\"button\" class=\"{selected_class}\" data-channel-id=\"{ch_esc}\" aria-label=\"Channel: {name_esc}\" data-action=\"select_channel\" data-space-id=\"{sp_esc}\"># {name_esc}</button>"
            ));
        }
    }

    let mut messages_html = String::new();
    for msg in &session.app.chat.messages {
        let role_label = match msg.role {
            client_core::MessageRole::User => "User",
            client_core::MessageRole::Assistant => "Assistant",
            client_core::MessageRole::System => "System",
        };
        let content_esc = escape_html(&msg.content);
        messages_html.push_str(&format!(
            "<article class=\"message-card\" aria-label=\"{role_label} message\"><div class=\"message-role\">{role_label}</div><div class=\"message-body\">{content_esc}</div></article>"
        ));
    }
    if messages_html.is_empty() {
        messages_html.push_str(
            "<div class=\"empty-timeline\" role=\"status\">Select a channel or start a conversation.</div>",
        );
    }

    let observe_status = if session.app.browser_observe.production_hard_off {
        "HARD_OFF"
    } else {
        match session.app.browser_observe.freshness {
            ObserveFreshness::Live => "LIVE",
            ObserveFreshness::Stale => "STALE",
            ObserveFreshness::PrivacyBlocked => "PRIVACY_BLOCKED",
            ObserveFreshness::Revoked => "REVOKED",
            ObserveFreshness::Paused => "PAUSED",
            ObserveFreshness::Disconnected => "DISCONNECTED",
        }
    };

    let reauth_banner_html = if session.reauth_required {
        "<div class=\"reauth-banner\" role=\"alert\" data-reauth-required=\"true\"><span>Session paused in background. Re-authorization required before reconnecting streams.</span><button type=\"button\" class=\"touch-btn\" aria-label=\"Re-authorize session\" data-action=\"request_native_reauth\">Re-authorize</button></div>"
    } else {
        ""
    };

    let draft_esc = escape_html(&session.app.chat.draft_text);
    let base_url_esc = escape_html(&session.base_url);
    let touch_px = MIN_TOUCH_TARGET_PT;

    format!(
        r##"<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none';" />
<title>AiAgent Spaces (iOS Rust Core)</title>
<style>
:root {{
{css_vars}
  --ios-safe-top: max(env(safe-area-inset-top, 0px), {safe_top}px);
  --ios-safe-bottom: max(env(safe-area-inset-bottom, 0px), {safe_bottom}px);
  --ios-safe-left: max(env(safe-area-inset-left, 0px), {safe_left}px);
  --ios-safe-right: max(env(safe-area-inset-right, 0px), {safe_right}px);
  --min-touch-target: {touch_px}px;
}}
* {{ box-sizing: border-box; }}
html, body {{
  margin: 0;
  padding: 0;
  height: 100%;
  background: var(--aiagent-color-background, #141416);
  color: var(--aiagent-color-text, #f5f5f7);
  font-family: -apple-system, BlinkMacSystemFont, 'Hiragino Sans', sans-serif;
  -webkit-text-size-adjust: 100%;
}}
.app-root {{
  display: flex;
  flex-direction: column;
  height: 100vh;
  padding-top: var(--ios-safe-top);
  padding-bottom: var(--ios-safe-bottom);
  padding-left: var(--ios-safe-left);
  padding-right: var(--ios-safe-right);
}}
.trusted-shell-header {{
  position: relative;
  z-index: {trusted_z};
  min-height: {trusted_min_h}px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 12px;
  background: var(--aiagent-color-elevated, #1c1c20);
  border-bottom: 1px solid var(--aiagent-color-border, #2e2e36);
}}
.shell-body {{
  flex: 1;
  display: flex;
  flex-direction: row;
  min-height: 0;
  position: relative;
}}
.space-rail {{
  width: 64px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 8px 6px;
  background: var(--aiagent-color-rail, #101014);
  border-right: 1px solid var(--aiagent-color-border, #2e2e36);
  overflow-y: auto;
}}
.channel-drawer {{
  width: 240px;
  flex-shrink: 0;
  display: none;
  flex-direction: column;
  gap: 6px;
  padding: 10px 8px;
  background: var(--aiagent-color-surface, #18181c);
  border-right: 1px solid var(--aiagent-color-border, #2e2e36);
  overflow-y: auto;
}}
.channel-drawer[data-open="true"] {{
  display: flex;
}}
.main-pane {{
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}}
.timeline {{
  flex: 1;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.composer {{
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-top: 1px solid var(--aiagent-color-border, #2e2e36);
  background: var(--aiagent-color-surface, #18181c);
}}
.composer-input {{
  flex: 1;
  min-height: var(--min-touch-target);
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--aiagent-color-border, #3a3a44);
  background: var(--aiagent-color-elevated, #202026);
  color: inherit;
  font-size: 16px;
}}
.touch-btn, .space-item, .channel-item {{
  min-width: {touch_px}px;
  min-height: {touch_px}px;
  border-radius: 10px;
  border: 1px solid transparent;
  background: var(--aiagent-color-elevated, #222228);
  color: inherit;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 12px;
  font-size: 14px;
}}
.channel-item {{
  width: 100%;
  justify-content: flex-start;
}}
.space-item.active, .channel-item.active {{
  background: var(--aiagent-color-selected, #334155);
  border-color: var(--aiagent-color-accent, #60a5fa);
}}
.reauth-banner {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  background: #7c2d12;
  color: #ffffff;
}}
.observe-badge {{
  font-size: 12px;
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--aiagent-color-surface, #24242b);
}}
.message-card {{
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--aiagent-color-surface, #1d1d22);
}}
.message-role {{
  font-size: 12px;
  opacity: 0.75;
  margin-bottom: 4px;
}}
</style>
</head>
<body data-origin="{base_url_esc}" data-min-touch-target-pt="{touch_px}">
<div class="app-root" data-space-rail-orientation="{rail_orientation}" data-channel-drawer-edge="{drawer_edge}">
  <header class="trusted-shell-header" role="banner" aria-label="Trusted Shell Header">
    <button type="button" class="touch-btn" aria-label="Toggle channel drawer" data-action="toggle_channel_drawer">Channels</button>
    <span class="observe-badge" data-observe-status="{observe_status}" aria-label="Browser observation status">Observe: {observe_status}</span>
    <button type="button" class="touch-btn" aria-label="Attach file" data-action="open_document_picker">Attach</button>
  </header>
  {reauth_banner_html}
  <div class="shell-body">
    <nav class="space-rail" data-space-rail-orientation="{rail_orientation}" aria-label="Spaces">
      <button type="button" class="space-item" aria-label="Home" data-action="open_home">H</button>
      {space_buttons_html}
    </nav>
    <aside class="channel-drawer" data-channel-drawer-edge="{drawer_edge}" data-open="{drawer_open_attr}" aria-label="Channel List">
      {channel_items_html}
    </aside>
    <main class="main-pane" role="main" aria-label="Conversation">
      <section class="timeline" aria-label="Messages">
        {messages_html}
      </section>
      <form class="composer" onsubmit="return aiagentSubmitComposer(event)">
        <textarea id="composer-input" class="composer-input" rows="1" aria-label="Message input" placeholder="メッセージを入力…">{draft_esc}</textarea>
        <button type="submit" class="touch-btn" aria-label="Send message">Send</button>
      </form>
    </main>
  </div>
</div>
<script>
(function() {{
  let isComposing = false;
  let lastCompositionEndMs = 0;
  const SAFARI_IME_GUARD_MS = {ime_guard_ms};
  const IME_PROCESS_KEY = {ime_process_key};

  window.aiagentDispatch = function(payload) {{
    if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.aiagentBridge) {{
      window.webkit.messageHandlers.aiagentBridge.postMessage(JSON.stringify(payload));
    }}
  }};

  const input = document.getElementById('composer-input');
  if (input) {{
    input.addEventListener('compositionstart', function() {{
      isComposing = true;
      window.aiagentDispatch({{ type: 'ime_composition_start' }});
    }});
    input.addEventListener('compositionend', function() {{
      isComposing = false;
      lastCompositionEndMs = Date.now();
      window.aiagentDispatch({{ type: 'ime_composition_end', now_ms: lastCompositionEndMs }});
    }});
    input.addEventListener('input', function(e) {{
      window.aiagentDispatch({{ type: 'update_draft', text: e.target.value }});
    }});
    input.addEventListener('keydown', function(e) {{
      if (e.key === 'Enter' && !e.shiftKey) {{
        const withinGuard = (Date.now() - lastCompositionEndMs) < SAFARI_IME_GUARD_MS;
        if (isComposing || e.isComposing || e.keyCode === IME_PROCESS_KEY || withinGuard) {{
          return;
        }}
        e.preventDefault();
        window.aiagentSubmitComposer(e);
      }}
    }});
  }}

  window.aiagentSubmitComposer = function(e) {{
    if (e && e.preventDefault) e.preventDefault();
    const el = document.getElementById('composer-input');
    const text = el ? el.value : '';
    window.aiagentDispatch({{
      type: 'submit_draft',
      logical_op_id: 'ios-' + Date.now(),
      now_ms: Date.now(),
      text: text
    }});
    return false;
  }};
}})();
document.addEventListener('click', function(ev) {{
  var btn = ev.target && ev.target.closest ? ev.target.closest('[data-action]') : null;
  if (!btn) return;
  var act = btn.getAttribute('data-action');
  if (act === 'select_space') {{
    aiagentDispatch({{ type: 'select_space', space_id: btn.getAttribute('data-space-id') || '' }});
  }} else if (act === 'select_channel') {{
    aiagentDispatch({{ type: 'select_channel', space_id: btn.getAttribute('data-space-id') || '', channel_id: btn.getAttribute('data-channel-id') || '' }});
  }} else if (act) {{
    aiagentDispatch({{ type: act }});
  }}
}});
</script>
</body>
</html>"##,
        css_vars = css_vars,
        safe_top = insets.top_pt,
        safe_bottom = insets.bottom_pt,
        safe_left = insets.left_pt,
        safe_right = insets.right_pt,
        touch_px = touch_px,
        trusted_z = TRUSTED_SHELL_Z_INDEX,
        trusted_min_h = TRUSTED_SHELL_MIN_HEIGHT_PX,
        base_url_esc = base_url_esc,
        rail_orientation = rail_orientation,
        drawer_edge = drawer_edge,
        observe_status = observe_status,
        reauth_banner_html = reauth_banner_html,
        space_buttons_html = space_buttons_html,
        drawer_open_attr = drawer_open_attr,
        channel_items_html = channel_items_html,
        messages_html = messages_html,
        draft_esc = draft_esc,
        ime_guard_ms = DEFAULT_SAFARI_IME_GUARD_MS,
        ime_process_key = IME_PROCESS_KEY_CODE,
    )
}
