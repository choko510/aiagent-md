use std::cell::RefCell;
use std::rc::Rc;

use poc_core::{RightPanelTab, SpaceMode, V8AppState, render_safe_markdown_html};
use wasm_bindgen::JsCast;
use wasm_bindgen::prelude::*;
use web_sys::{
    CompositionEvent, Document, Element, HtmlElement, HtmlTextAreaElement, KeyboardEvent, Window,
};

thread_local! {
    static APP_STATE: RefCell<V8AppState> = RefCell::new(V8AppState::new());
}

fn now_ms() -> u64 {
    web_sys::window()
        .and_then(|w| w.performance())
        .map(|p| p.now() as u64)
        .unwrap_or(0)
}

#[wasm_bindgen(start)]
pub fn start() -> Result<(), JsValue> {
    if let Some(window) = web_sys::window()
        && let Some(doc) = window.document()
        && let Some(root) = doc.get_element_by_id("rust-v8-root")
    {
        mount_app(&window, &doc, &root)?;
    }
    Ok(())
}

#[wasm_bindgen]
pub fn poc_status_json() -> String {
    APP_STATE.with(|s| s.borrow().status_json())
}

#[wasm_bindgen]
pub fn poc_seed_10k_and_render() -> Result<String, JsValue> {
    APP_STATE.with(|s| {
        let mut st = s.borrow_mut();
        st.select_space("dev");
        st.feed.seed_synthetic_10k();
    });
    if let Some(doc) = web_sys::window().and_then(|w| w.document()) {
        render_feed_window(&doc, 0, 720)?;
    }
    Ok(poc_status_json())
}

#[wasm_bindgen]
pub fn poc_toggle_theme() -> Result<String, JsValue> {
    APP_STATE.with(|s| s.borrow_mut().toggle_theme());
    if let Some(doc) = web_sys::window().and_then(|w| w.document()) {
        apply_theme_vars(&doc)?;
    }
    Ok(poc_status_json())
}

fn apply_theme_vars(doc: &Document) -> Result<(), JsValue> {
    if let Some(el) = doc.document_element() {
        let css_vars = APP_STATE.with(|s| s.borrow().theme_css_vars());
        el.set_attribute("style", &css_vars)?;
    }
    Ok(())
}

fn mount_app(window: &Window, doc: &Document, root: &Element) -> Result<(), JsValue> {
    apply_theme_vars(doc)?;

    // Build semantic, ARIA-complete V8 shell authored directly by Rust.
    root.set_inner_html(
        r#"
<div id="v8-app" class="v8-app">
  <nav id="v8-rail" class="v8-rail" aria-label="スペース切替">
    <button id="btn-home" type="button" aria-label="ホーム（履歴フライアウト）" aria-expanded="false">Home</button>
    <button id="btn-space-dev" type="button" aria-label="開発スペース">Dev</button>
    <button id="btn-theme" type="button" aria-label="テーマ切替">Theme</button>
  </nav>
  <aside id="v8-flyout" class="v8-flyout" aria-label="最近のチャット履歴" aria-hidden="true" hidden></aside>
  <main id="v8-main" class="v8-main">
    <header class="v8-header">
      <span id="v8-title">新しいチャット</span>
      <button id="btn-seed-10k" type="button">10k検証</button>
      <button id="btn-panel" type="button" aria-label="右パネル開閉" aria-expanded="false">Panel</button>
    </header>
    <div id="v8-feed" class="v8-feed" role="log" aria-live="polite" tabindex="0"></div>
    <form id="v8-composer" class="v8-composer">
      <textarea id="v8-input" rows="2" aria-label="メッセージ入力" placeholder="メッセージを入力（Shift+Enterで改行）"></textarea>
      <button id="btn-send" type="submit">送信</button>
    </form>
  </main>
  <aside id="v8-side" class="v8-side" aria-label="ワークスペース詳細パネル" aria-hidden="true" hidden>
    <div id="v8-tabs" role="tablist" aria-label="詳細タブ"></div>
    <div id="v8-tab-body" role="tabpanel"></div>
  </aside>
</div>
"#,
    );

    bind_events(window, doc)?;
    render_all(doc)?;
    Ok(())
}

fn bind_events(_window: &Window, doc: &Document) -> Result<(), JsValue> {
    let doc_rc = Rc::new(doc.clone());

    // Home tap / click toggles flyout
    if let Some(btn) = doc.get_element_by_id("btn-home") {
        let d = Rc::clone(&doc_rc);
        let cb = Closure::<dyn FnMut()>::new(move || {
            APP_STATE.with(|s| s.borrow_mut().toggle_home_flyout_tap());
            let _ = render_all(&d);
        });
        btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Space switch
    if let Some(btn) = doc.get_element_by_id("btn-space-dev") {
        let d = Rc::clone(&doc_rc);
        let cb = Closure::<dyn FnMut()>::new(move || {
            APP_STATE.with(|s| s.borrow_mut().select_space("dev"));
            let _ = render_all(&d);
        });
        btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Theme toggle
    if let Some(btn) = doc.get_element_by_id("btn-theme") {
        let d = Rc::clone(&doc_rc);
        let cb = Closure::<dyn FnMut()>::new(move || {
            APP_STATE.with(|s| s.borrow_mut().toggle_theme());
            let _ = apply_theme_vars(&d);
        });
        btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Right panel toggle
    if let Some(btn) = doc.get_element_by_id("btn-panel") {
        let d = Rc::clone(&doc_rc);
        let cb = Closure::<dyn FnMut()>::new(move || {
            APP_STATE.with(|s| s.borrow_mut().toggle_right_panel());
            let _ = render_all(&d);
        });
        btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Seed 10k virtual scroll test
    if let Some(btn) = doc.get_element_by_id("btn-seed-10k") {
        let d = Rc::clone(&doc_rc);
        let cb = Closure::<dyn FnMut()>::new(move || {
            APP_STATE.with(|s| {
                let mut st = s.borrow_mut();
                st.select_space("dev");
                st.feed.seed_synthetic_10k();
            });
            let _ = render_all(&d);
        });
        btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Virtual scroll handler
    if let Some(feed) = doc.get_element_by_id("v8-feed") {
        let d = Rc::clone(&doc_rc);
        let feed_clone = feed.clone();
        let cb = Closure::<dyn FnMut()>::new(move || {
            let top = feed_clone.scroll_top().max(0) as u64;
            let vh = feed_clone.client_height().max(320) as u64;
            let _ = render_feed_window(&d, top, vh);
        });
        feed.add_event_listener_with_callback("scroll", cb.as_ref().unchecked_ref())?;
        cb.forget();
    }

    // Native DOM IME compositionstart / compositionupdate / compositionend / keydown guard
    if let Some(el) = doc.get_element_by_id("v8-input")
        && let Ok(textarea) = el.dyn_into::<HtmlTextAreaElement>()
    {
        let on_start = Closure::<dyn FnMut(CompositionEvent)>::new(move |_ev| {
            APP_STATE.with(|s| s.borrow_mut().composer.on_composition_start());
        });
        textarea
            .add_event_listener_with_callback("compositionstart", on_start.as_ref().unchecked_ref())?;
        on_start.forget();

        let on_update = Closure::<dyn FnMut(CompositionEvent)>::new(move |ev: CompositionEvent| {
            let data = ev.data().unwrap_or_default();
            APP_STATE.with(|s| s.borrow_mut().composer.on_composition_update(data));
        });
        textarea.add_event_listener_with_callback(
            "compositionupdate",
            on_update.as_ref().unchecked_ref(),
        )?;
        on_update.forget();

        let on_end = Closure::<dyn FnMut(CompositionEvent)>::new(move |ev: CompositionEvent| {
            let data = ev.data().unwrap_or_default();
            let t = now_ms();
            APP_STATE.with(|s| s.borrow_mut().composer.on_composition_end(data, t));
        });
        textarea
            .add_event_listener_with_callback("compositionend", on_end.as_ref().unchecked_ref())?;
        on_end.forget();

        let d = Rc::clone(&doc_rc);
        let ta_clone = textarea.clone();
        let on_keydown = Closure::<dyn FnMut(KeyboardEvent)>::new(move |ev: KeyboardEvent| {
            if ev.key() == "Escape" {
                APP_STATE.with(|s| s.borrow_mut().on_escape());
                let _ = render_all(&d);
                return;
            }
            if ev.key() == "Enter" {
                let t = now_ms();
                let should_submit = APP_STATE.with(|s| {
                    let mut st = s.borrow_mut();
                    st.composer.set_draft(ta_clone.value());
                    st.composer.should_submit_on_enter(
                        ev.is_composing(),
                        ev.key_code(),
                        ev.shift_key(),
                        t,
                    )
                });
                if should_submit {
                    ev.prevent_default();
                    APP_STATE.with(|s| {
                        let _ = s.borrow_mut().submit_composer();
                    });
                    ta_clone.set_value("");
                    let _ = render_all(&d);
                }
            }
        });
        textarea
            .add_event_listener_with_callback("keydown", on_keydown.as_ref().unchecked_ref())?;
        on_keydown.forget();
    }

    Ok(())
}

fn render_all(doc: &Document) -> Result<(), JsValue> {
    APP_STATE.with(|s| -> Result<(), JsValue> {
        let st = s.borrow();

        if let Some(title) = doc.get_element_by_id("v8-title") {
            let label = match &st.mode {
                SpaceMode::Home if st.new_chat => "新しいチャット".to_string(),
                SpaceMode::Home => st
                    .home_chats
                    .first()
                    .cloned()
                    .unwrap_or_else(|| "ホーム".to_string()),
                SpaceMode::Space(id) => format!("#{id} / {}", st.active_channel_id),
            };
            title.set_text_content(Some(&label));
        }

        if let Some(flyout) = doc.get_element_by_id("v8-flyout")
            && let Ok(el) = flyout.dyn_into::<HtmlElement>()
        {
            el.set_hidden(!st.home_flyout_open);
            el.set_attribute("aria-hidden", if st.home_flyout_open { "false" } else { "true" })?;
            let items: String = st
                .filtered_home_chats()
                .iter()
                .map(|c| format!("<div class=\"flyout-item\">{c}</div>"))
                .collect();
            el.set_inner_html(&items);
        }

        if let Some(side) = doc.get_element_by_id("v8-side")
            && let Ok(el) = side.dyn_into::<HtmlElement>()
        {
            el.set_hidden(!st.right_panel_open);
            el.set_attribute("aria-hidden", if st.right_panel_open { "false" } else { "true" })?;
        }
        if let Some(tabs) = doc.get_element_by_id("v8-tabs") {
            let tabs_html: String = RightPanelTab::ALL
                .iter()
                .map(|tab| {
                    let selected = *tab == st.right_panel_tab;
                    format!(
                        "<button role=\"tab\" aria-selected=\"{selected}\" data-tab=\"{}\">{}</button>",
                        tab.id(),
                        tab.label_ja()
                    )
                })
                .collect();
            tabs.set_inner_html(&tabs_html);
        }

        Ok(())
    })?;

    render_feed_window(doc, 0, 720)
}

fn render_feed_window(doc: &Document, scroll_top: u64, viewport_height: u64) -> Result<(), JsValue> {
    let Some(feed) = doc.get_element_by_id("v8-feed") else {
        return Ok(());
    };
    let html = APP_STATE.with(|s| {
        let st = s.borrow();
        let w = st.feed.visible_range(scroll_top, viewport_height, 3);
        let mut buf = String::with_capacity(4096);
        buf.push_str(&format!(
            "<div class=\"spacer-top\" style=\"height:{}px\"></div>",
            w.top_spacer_px
        ));
        for msg in &st.feed.messages()[w.start_index..w.end_index] {
            buf.push_str("<article class=\"v8-msg\">");
            buf.push_str(&format!("<div class=\"v8-author\">{}</div>", msg.author));
            buf.push_str("<div class=\"v8-md\">");
            buf.push_str(&render_safe_markdown_html(&msg.markdown));
            buf.push_str("</div></article>");
        }
        buf.push_str(&format!(
            "<div class=\"spacer-bottom\" style=\"height:{}px\"></div>",
            w.bottom_spacer_px
        ));
        buf
    });
    feed.set_inner_html(&html);
    Ok(())
}
