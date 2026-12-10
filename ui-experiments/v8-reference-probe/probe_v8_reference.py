#!/usr/bin/env python3
"""Reproducible Playwright verification harness for pinned Spaces V8 reference HTML.

Verifies PC (1440x900), Mobile (390x844 & 360x800), Japanese IME composition,
copy/paste, Shift+Enter, ARIA/focus/Escape accessibility, and captures wave-0
screenshots + structured JSON trace without modifying the pinned reference HTML.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

EXPECTED_HTML_SIZE = 75146
EXPECTED_HTML_SHA256 = "5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1"
DEFAULT_HTML_PATH = Path(
    r"C:\Users\eita2\.gemini\antigravity\brain\8605c8c1-7be1-41b1-ad45-363e45e54c81\scratch\spaces-v8.html"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check(condition: bool, message: str, record: dict[str, Any] | None = None) -> None:
    if not condition:
        raise AssertionError(f"CHECK FAILED: {message} | details={record}")


def attach_error_collectors(page: Page) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {"pageerror": [], "console_error": []}
    page.on("pageerror", lambda err: errors["pageerror"].append(str(err)))
    page.on(
        "console",
        lambda msg: errors["console_error"].append(msg.text)
        if msg.type == "error"
        else None,
    )
    return errors


def measure_overflow(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => ({
            innerWidth: window.innerWidth,
            innerHeight: window.innerHeight,
            scrollWidth: document.documentElement.scrollWidth,
            scrollHeight: document.documentElement.scrollHeight,
            overflowX: document.documentElement.scrollWidth > window.innerWidth
        })"""
    )


def save_shot(page: Page, shots_dir: Path, filename: str, trace_shots: list[dict[str, Any]]) -> Path:
    out = shots_dir / filename
    page.screenshot(path=str(out), full_page=False)
    trace_shots.append(
        {
            "filename": filename,
            "path": str(out),
            "size_bytes": out.stat().st_size,
            "sha256": sha256_file(out),
            "viewport": page.viewport_size,
        }
    )
    return out


def run_pc_suite(
    browser: Browser,
    html_uri: str,
    shots_dir: Path,
    trace_shots: list[dict[str, Any]],
) -> dict[str, Any]:
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="ja-JP")
    page = ctx.new_page()
    errors = attach_error_collectors(page)
    page.goto(html_uri, wait_until="load")

    results: dict[str, Any] = {}

    # 1. Home empty state
    app_classes = page.locator("#app").get_attribute("class") or ""
    welcome_visible = page.locator(".welcome").is_visible()
    msg_count_empty = page.locator("#messages .msg").count()
    composer_box_empty = page.locator(".composerwrap").bounding_box()
    overflow_empty = measure_overflow(page)
    check("personal" in app_classes and "new-chat" in app_classes, "Home empty classes", {"classes": app_classes})
    check(welcome_visible, "Welcome heading visible on empty home")
    check(msg_count_empty == 0, "Zero messages in home empty state", {"count": msg_count_empty})
    check(not overflow_empty["overflowX"], "Zero horizontal overflow in PC home empty", overflow_empty)
    save_shot(page, shots_dir, "v8_ref_pc_home_empty.png", trace_shots)
    results["home_empty"] = {
        "app_classes": app_classes.split(),
        "welcome_visible": welcome_visible,
        "msg_count": msg_count_empty,
        "composer_box": composer_box_empty,
        "overflow": overflow_empty,
    }

    # 2. First send creates independent chat & moves composer to bottom
    page.locator("#mainInput").fill("Wave 0 の設計確認をしたい")
    page.locator("#mainInput").press("Enter")
    page.wait_for_timeout(50)

    app_classes_after_send = page.locator("#app").get_attribute("class") or ""
    msg_count_after_send = page.locator("#messages .msg").count()
    composer_box_after_send = page.locator(".composerwrap").bounding_box()
    header_title = page.locator("#header .headtitle b").inner_text()
    local_storage_state = page.evaluate("() => localStorage.getItem('aiagent-spaces-v8')")
    parsed_state = json.loads(local_storage_state) if local_storage_state else None
    check("new-chat" not in app_classes_after_send, "new-chat removed after first send", {"classes": app_classes_after_send})
    check(msg_count_after_send == 2, "User + mock AI response created", {"count": msg_count_after_send})
    check(
        composer_box_empty is not None
        and composer_box_after_send is not None
        and composer_box_after_send["y"] > composer_box_empty["y"] + 150,
        "Composer moved to bottom after first send",
        {"before": composer_box_empty, "after": composer_box_after_send},
    )
    check("Wave 0" in header_title, "Header title updated to new independent chat", {"title": header_title})
    check(
        parsed_state is not None and len(parsed_state["spaces"][0]["channels"]) == 4,
        "Independent personal chat persisted in home channels",
        {"channels_len": len(parsed_state["spaces"][0]["channels"]) if parsed_state else None},
    )
    save_shot(page, shots_dir, "v8_ref_pc_chat.png", trace_shots)
    results["first_send"] = {
        "app_classes": app_classes_after_send.split(),
        "msg_count": msg_count_after_send,
        "header_title": header_title,
        "composer_y_before": composer_box_empty["y"] if composer_box_empty else None,
        "composer_y_after": composer_box_after_send["y"] if composer_box_after_send else None,
        "home_channels_count": len(parsed_state["spaces"][0]["channels"]) if parsed_state else None,
    }

    # 3. Home icon hover 200ms overlay flyout, main chat width unchanged, search, Escape close
    main_box_before = page.locator("main.main").bounding_box()
    home_btn = page.locator('#rail [data-space="home"]')
    home_btn.hover()
    page.wait_for_timeout(280)

    fly_classes = page.locator("#homeFlyout").get_attribute("class") or ""
    fly_aria_hidden = page.locator("#homeFlyout").get_attribute("aria-hidden")
    fly_inert = page.evaluate("() => document.getElementById('homeFlyout').inert")
    main_box_during_fly = page.locator("main.main").bounding_box()
    check("open" in fly_classes, "Home flyout opens after >200ms hover", {"fly_classes": fly_classes})
    check(fly_aria_hidden == "false" and fly_inert is False, "Flyout aria-hidden=false and inert=false")
    check(
        main_box_before is not None
        and main_box_during_fly is not None
        and abs(main_box_before["width"] - main_box_during_fly["width"]) < 0.01
        and abs(main_box_before["x"] - main_box_during_fly["x"]) < 0.01,
        "Main chat width and x unchanged during overlay flyout",
        {"before": main_box_before, "during": main_box_during_fly},
    )

    page.locator("#flySearch").fill("プリウス")
    visible_fly_rows = page.evaluate(
        """() => [...document.querySelectorAll('#homeFlyout [data-flytitle]')].map(el => ({
            title: el.dataset.flytitle,
            hidden: el.hidden
        }))"""
    )
    visible_titles = [r["title"] for r in visible_fly_rows if not r["hidden"]]
    check(
        visible_titles == ["プリウスの乗り心地"],
        "Flyout search filters chat history accurately",
        {"rows": visible_fly_rows},
    )
    page.locator("#flySearch").fill("")
    page.locator("#flySearch").press("Escape")
    page.wait_for_timeout(60)
    fly_open_after_esc = "open" in (page.locator("#homeFlyout").get_attribute("class") or "")
    fly_aria_after_esc = page.locator("#homeFlyout").get_attribute("aria-hidden")
    fly_inert_after_esc = page.evaluate("() => document.getElementById('homeFlyout').inert")
    focused_after_esc = page.evaluate("() => document.activeElement?.dataset?.space || document.activeElement?.id")
    check(not fly_open_after_esc and fly_aria_after_esc == "true" and fly_inert_after_esc is True, "Escape closes flyout")
    check(focused_after_esc == "home", "Escape from inside flyout restores focus to home rail button", {"focused": focused_after_esc})
    page.mouse.move(720, 450)
    results["home_flyout"] = {
        "main_width_before": main_box_before["width"] if main_box_before else None,
        "main_width_during": main_box_during_fly["width"] if main_box_during_fly else None,
        "search_filtered_visible": visible_titles,
        "escape_closed": not fly_open_after_esc,
        "focus_restored_to": focused_after_esc,
    }

    # 4. Click Space icon -> immediate main channel + Discord channel list
    page.locator('#rail [data-space="dev"]').click()
    page.wait_for_timeout(60)
    space_classes = page.locator("#app").get_attribute("class") or ""
    channels_display = page.evaluate("() => getComputedStyle(document.getElementById('channels')).display")
    selected_channel = page.locator("#channels .chanrow.selected").get_attribute("data-channel")
    selected_aria_current = page.locator("#channels .chanrow.selected").get_attribute("aria-current")
    channel_names = page.locator("#channels .chanrow span").all_inner_texts()
    space_header_title = page.locator("#header .headtitle b").inner_text()
    check("server" in space_classes and "personal" not in space_classes, "Space mode active", {"classes": space_classes})
    check(channels_display == "flex", "Discord channel list visible", {"display": channels_display})
    check(selected_channel == "main" and selected_aria_current == "page", "Immediate main channel selected")
    check("メインチャット" in channel_names and "UI・デザイン" in channel_names, "Expected channel list rendered", {"channels": channel_names})
    save_shot(page, shots_dir, "v8_ref_pc_space.png", trace_shots)
    results["space_switch"] = {
        "app_classes": space_classes.split(),
        "channels_display": channels_display,
        "selected_channel": selected_channel,
        "channel_names": channel_names,
        "header_title": space_header_title,
    }

    # 5. Right panel open + 4 tabs (スレッド / メモ / 成果物 / 実行)
    check("closed" in space_classes, "Right panel initially closed on space switch")
    page.locator("#panelToggle").click()
    page.wait_for_timeout(60)
    panel_open_classes = page.locator("#app").get_attribute("class") or ""
    panel_expanded = page.locator("#panelToggle").get_attribute("aria-expanded")
    check("closed" not in panel_open_classes and panel_expanded == "true", "Right panel opened")

    tab_checks: dict[str, Any] = {}
    expected_snippets = {
        "threads": "関連する話題",
        "notes": "採用方針",
        "artifacts": "UI設計メモ.md",
        "runs": "GitHubへのPR作成",
    }
    for tab_id, snippet in expected_snippets.items():
        btn = page.locator(f'#side .tabs button[data-tab="{tab_id}"]')
        btn.click()
        page.wait_for_timeout(30)
        btn_cls = btn.get_attribute("class") or ""
        content = page.locator("#side .sidecontent").inner_text()
        check("active" in btn_cls and snippet in content, f"Right panel tab {tab_id} rendered", {"tab": tab_id})
        tab_checks[tab_id] = {"active": True, "matched_snippet": snippet}

    save_shot(page, shots_dir, "v8_ref_pc_panel.png", trace_shots)
    results["right_panel"] = {"expanded": panel_expanded, "tabs": tab_checks}

    # 6. Activity view + mock Approval dialog + Light/Dark theme switch
    page.locator("#activityButton").click()
    page.wait_for_timeout(60)
    activity_hidden = page.locator("#activityView").get_attribute("hidden") is not None
    check(not activity_hidden, "Activity view opened")

    page.locator('[data-activity-filter="approval"]').click()
    approval_cards = page.locator("#activityView .runrow").count()
    check(approval_cards == 1, "Approval filter shows 1 pending approval", {"count": approval_cards})
    page.locator('[data-activity-filter="all"]').click()

    page.locator('#activityView [data-run-approve="pr-create"]').click()
    page.wait_for_timeout(50)
    dialog_open = page.evaluate("() => document.getElementById('extraDialog').open")
    dialog_text = page.locator("#extraDialog").inner_text()
    check(dialog_open and "操作内容を確認" in dialog_text and "GitHubへのPR作成" in dialog_text, "Mock Approval dialog opened")
    save_shot(page, shots_dir, "v8_ref_pc_activity.png", trace_shots)

    page.locator('[data-confirm-run="pr-create:approved"]').click()
    page.wait_for_timeout(50)
    dialog_open_after = page.evaluate("() => document.getElementById('extraDialog').open")
    activity_text_after = page.locator("#activityView").inner_text()
    check(not dialog_open_after and "承認済み（モック）" in activity_text_after, "Approval demo status updated")

    page.keyboard.press("Escape")
    page.wait_for_timeout(50)
    activity_hidden_after_esc = page.locator("#activityView").get_attribute("hidden") is not None
    check(activity_hidden_after_esc, "Escape closes Activity view")

    # Light/Dark theme switch
    dark_bg = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
    page.locator("#theme").click()
    page.wait_for_timeout(50)
    is_light = page.evaluate("() => document.body.classList.contains('light')")
    light_bg = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
    check(is_light and dark_bg != light_bg, "Light theme switched", {"dark_bg": dark_bg, "light_bg": light_bg})
    save_shot(page, shots_dir, "v8_ref_pc_light.png", trace_shots)

    page.locator("#theme").click()
    page.wait_for_timeout(50)
    is_dark_restored = not page.evaluate("() => document.body.classList.contains('light')")
    check(is_dark_restored, "Dark theme restored")

    results["activity_and_theme"] = {
        "approval_filter_count": approval_cards,
        "approval_dialog_opened": dialog_open,
        "approval_status_updated": "承認済み（モック）" in activity_text_after,
        "activity_closed_by_escape": activity_hidden_after_esc,
        "dark_bg": dark_bg,
        "light_bg": light_bg,
        "dark_restored": is_dark_restored,
    }

    # 7. Accessibility tree / ARIA / focus order / Escape / keyboard navigation checks
    aria_snapshot = page.locator("body").aria_snapshot()
    cdp = ctx.new_cdp_session(page)
    cdp.send("Accessibility.enable")
    ax_tree = cdp.send("Accessibility.getFullAXTree")
    ax_nodes = ax_tree.get("nodes", [])

    aria_audit = page.evaluate(
        """() => {
            const buttons = [...document.querySelectorAll('button')].filter(
                b => b.checkVisibility({ visibilityProperty: true }) && !b.closest('[inert],[aria-hidden="true"]')
            );
            const unlabeled = buttons
                .filter(b => !b.getAttribute('aria-label') && !(b.textContent || '').trim())
                .map(b => b.id || b.className);
            const landmarks = {
                nav_rail: document.querySelector('#rail')?.getAttribute('aria-label'),
                nav_channels: document.querySelector('#channels')?.getAttribute('aria-label'),
                main: !!document.querySelector('main.main'),
                aside_side: !!document.querySelector('aside#side'),
                aside_aria_label: document.querySelector('aside#side')?.getAttribute('aria-label')
            };
            const tab_roles = [...document.querySelectorAll('#side .tabs button')].map(b => ({
                text: b.innerText.trim(),
                role: b.getAttribute('role'),
                ariaSelected: b.getAttribute('aria-selected')
            }));
            return { visible_buttons: buttons.length, unlabeled_buttons: unlabeled, landmarks, tab_roles };
        }"""
    )
    check(len(aria_audit["unlabeled_buttons"]) == 0, "All visible buttons have accessible names", aria_audit)

    # Keyboard focus order walk
    page.locator('#rail [data-space="home"]').focus()
    focus_order = []
    for _ in range(12):
        active = page.evaluate(
            """() => {
                const el = document.activeElement;
                return el ? {
                    tag: el.tagName,
                    id: el.id || null,
                    ariaLabel: el.getAttribute('aria-label'),
                    text: (el.innerText || '').trim().slice(0, 30),
                    focusVisible: el.matches(':focus-visible')
                } : null;
            }"""
        )
        focus_order.append(active)
        page.keyboard.press("Tab")

    # Search dialog Escape check
    page.locator("#searchBtn").click()
    page.wait_for_timeout(40)
    search_dialog_open = page.evaluate("() => document.getElementById('dialog').open")
    page.keyboard.press("Escape")
    page.wait_for_timeout(40)
    search_dialog_after_esc = page.evaluate("() => document.getElementById('dialog').open")
    check(search_dialog_open and not search_dialog_after_esc, "Native <dialog> opens and closes on Escape")

    results["accessibility"] = {
        "ax_tree_node_count": len(ax_nodes),
        "aria_snapshot_lines": len(aria_snapshot.splitlines()),
        "aria_snapshot_excerpt": aria_snapshot.splitlines()[:35],
        "aria_audit": aria_audit,
        "tab_focus_order_sample": focus_order,
        "dialog_escape_closed": not search_dialog_after_esc,
        "known_prototype_a11y_gaps": [
            "aside#side lacks aria-label distinguishing it as workspace panel",
            ".tabs buttons lack role='tablist'/'tab' and aria-selected",
            "#historyMenu lacks role='menu'/'menuitem'",
            "#activityView lacks role='dialog' or aria-label",
        ],
    }

    check(not errors["pageerror"] and not errors["console_error"], "Zero runtime JS/console errors in PC suite", errors)
    results["errors"] = errors
    ctx.close()
    return results


def run_ime_and_input_suite(browser: Browser, html_uri: str) -> dict[str, Any]:
    ctx = browser.new_context(
        viewport={"width": 1440, "height": 900},
        locale="ja-JP",
        permissions=["clipboard-read", "clipboard-write"],
    )
    page = ctx.new_page()
    errors = attach_error_collectors(page)
    page.goto(html_uri, wait_until="load")
    cdp = ctx.new_cdp_session(page)

    page.evaluate(
        """() => {
            window.__imeLog = [];
            const inp = document.getElementById('mainInput');
            for (const ev of ['compositionstart', 'compositionupdate', 'compositionend']) {
                inp.addEventListener(ev, e => window.__imeLog.push({ type: ev, data: e.data, value: inp.value }));
            }
            inp.addEventListener('keydown', e => {
                window.__imeLog.push({
                    type: 'keydown',
                    key: e.key,
                    shiftKey: e.shiftKey,
                    isComposing: e.isComposing,
                    keyCode: e.keyCode
                });
            });
            inp.addEventListener('paste', e => {
                window.__imeLog.push({ type: 'paste', text: e.clipboardData?.getData('text/plain') || null });
            });
        }"""
    )

    # 1. IME composition: start -> update "にほんご" -> Enter (must NOT send) -> commit "日本語" -> Enter (sends)
    inp = page.locator("#mainInput")
    inp.focus()
    cdp.send("Input.imeSetComposition", {"text": "にほんご", "selectionStart": 4, "selectionEnd": 4})
    page.wait_for_timeout(30)
    preedit_val = inp.input_value()

    # Dispatch OS-IME-intercepted Enter (rawKeyDown + keyUp, no char event) while composing
    cdp.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
    page.wait_for_timeout(40)
    msg_count_during_comp = page.locator("#messages .msg").count()
    check(msg_count_during_comp == 0, "Enter during IME composition must NOT send message", {"count": msg_count_during_comp})

    cdp.send("Input.insertText", {"text": "日本語"})
    page.wait_for_timeout(30)
    committed_val = inp.input_value()
    check(committed_val == "日本語", "Committed IME text matches 日本語", {"val": committed_val})

    page.keyboard.press("Enter")
    page.wait_for_timeout(50)
    msg_count_after_ime_enter = page.locator("#messages .msg").count()
    sent_text = page.locator("#messages .msg .text").first.inner_text()
    check(msg_count_after_ime_enter == 2 and sent_text == "日本語", "Enter after compositionend sends 日本語", {"sent": sent_text})

    ime_events = page.evaluate("() => window.__imeLog")
    has_comp_start = any(e["type"] == "compositionstart" for e in ime_events)
    has_comp_update = any(e["type"] == "compositionupdate" and e["data"] == "にほんご" for e in ime_events)
    has_composing_enter = any(e["type"] == "keydown" and e["key"] == "Enter" and e["isComposing"] is True for e in ime_events)
    has_comp_end = any(e["type"] == "compositionend" and e["data"] == "日本語" for e in ime_events)
    has_noncomposing_enter = any(e["type"] == "keydown" and e["key"] == "Enter" and e["isComposing"] is False for e in ime_events)
    check(
        has_comp_start and has_comp_update and has_composing_enter and has_comp_end and has_noncomposing_enter,
        "Full IME lifecycle events verified",
        {"events": ime_events},
    )

    # 2. Multi-line Shift+Enter
    inp.focus()
    page.keyboard.type("1行目")
    page.keyboard.press("Shift+Enter")
    page.keyboard.type("2行目")
    multiline_val = inp.input_value()
    msg_count_before_multiline_send = page.locator("#messages .msg").count()
    check(multiline_val == "1行目\n2行目", "Shift+Enter inserts newline without sending", {"val": multiline_val})
    check(msg_count_before_multiline_send == 2, "Shift+Enter did not send message")
    page.keyboard.press("Enter")
    page.wait_for_timeout(40)
    multiline_sent = page.locator("#messages .msg .text").nth(2).inner_text()
    check(multiline_sent == "1行目\n2行目", "Multiline message sent cleanly", {"sent": multiline_sent})

    # 3. Copy & Paste
    inp.focus()
    page.keyboard.type("コピー対象テキスト")
    page.keyboard.press("Control+A")
    page.keyboard.press("Control+C")
    page.keyboard.press("Backspace")
    page.keyboard.type("貼付: ")
    page.keyboard.press("Control+V")
    pasted_val = inp.input_value()
    check(pasted_val == "貼付: コピー対象テキスト", "Copy/paste works in composer", {"val": pasted_val})

    check(not errors["pageerror"] and not errors["console_error"], "Zero JS/console errors in IME suite", errors)
    ctx.close()
    return {
        "preedit_value": preedit_val,
        "msg_count_during_composition_enter": msg_count_during_comp,
        "committed_value": committed_val,
        "sent_ime_text": sent_text,
        "ime_events": ime_events,
        "multiline_value": multiline_val,
        "multiline_sent": multiline_sent,
        "copy_paste_value": pasted_val,
        "errors": errors,
    }


def run_mobile_suite(
    browser: Browser,
    html_uri: str,
    width: int,
    height: int,
    shots_dir: Path,
    trace_shots: list[dict[str, Any]],
    capture_drawer: bool,
    main_shot_name: str,
) -> dict[str, Any]:
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        has_touch=True,
        is_mobile=True,
        locale="ja-JP",
    )
    page = ctx.new_page()
    errors = attach_error_collectors(page)
    page.goto(html_uri, wait_until="load")

    # Home view on mobile: no top horizontal server bar, zero horizontal overflow
    rail_display_closed = page.evaluate("() => getComputedStyle(document.getElementById('rail')).display")
    overflow_home = measure_overflow(page)
    check(rail_display_closed == "none", f"No top horizontal server bar on {width}x{height} mobile", {"display": rail_display_closed})
    check(not overflow_home["overflowX"], f"Zero horizontal overflow on {width}x{height} home", overflow_home)

    # Open mobile navigation drawer
    page.locator("#channelToggle").click()
    page.wait_for_timeout(60)
    drawer_classes = page.locator("#app").get_attribute("class") or ""
    rail_box = page.locator("#rail").bounding_box()
    channels_box = page.locator("#channels").bounding_box()
    overflow_drawer = measure_overflow(page)
    check("channel-open" in drawer_classes, "Mobile drawer opened")
    check(rail_box is not None and channels_box is not None, "Rail and channels visible inside mobile drawer")
    check(rail_box["y"] == 0 and rail_box["height"] >= height - 10, "Mobile rail is vertical left drawer, not top bar", {"rail_box": rail_box})
    check(not overflow_drawer["overflowX"], f"Zero horizontal overflow on {width}x{height} drawer", overflow_drawer)

    # Switch to Space dev while drawer stays open for channel selection
    page.locator('#rail [data-space="dev"]').click()
    page.wait_for_timeout(60)
    drawer_still_open = "channel-open" in (page.locator("#app").get_attribute("class") or "")
    check(drawer_still_open, "Mobile drawer stays open after space pick so user can pick channel")
    if capture_drawer:
        save_shot(page, shots_dir, "v8_ref_mobile_390_drawer.png", trace_shots)

    # Back button closes drawer, re-open and select main channel
    page.locator("#closeNav").click()
    page.wait_for_timeout(50)
    drawer_after_back = "channel-open" in (page.locator("#app").get_attribute("class") or "")
    check(not drawer_after_back, "Back button (#closeNav) closes mobile drawer")

    # Test Escape closes drawer
    page.locator("#channelToggle").click()
    page.wait_for_timeout(40)
    page.keyboard.press("Escape")
    page.wait_for_timeout(40)
    drawer_after_esc = "channel-open" in (page.locator("#app").get_attribute("class") or "")
    check(not drawer_after_esc, "Escape closes mobile drawer")

    # Select main channel via drawer
    page.locator("#channelToggle").click()
    page.wait_for_timeout(40)
    page.locator('#channels [data-channel="main"]').click()
    page.wait_for_timeout(50)
    overflow_space = measure_overflow(page)
    rail_display_space = page.evaluate("() => getComputedStyle(document.getElementById('rail')).display")
    check(rail_display_space == "none", "Rail hidden again after mobile channel selection")
    check(not overflow_space["overflowX"], f"Zero horizontal overflow on {width}x{height} space", overflow_space)
    save_shot(page, shots_dir, main_shot_name, trace_shots)

    # Right panel slide-over on mobile
    page.locator("#panelToggle").click()
    page.wait_for_timeout(50)
    side_box = page.locator("#side").bounding_box()
    side_position = page.evaluate("() => getComputedStyle(document.getElementById('side')).position")
    overflow_panel = measure_overflow(page)
    check(
        side_position == "fixed" and side_box is not None and abs(side_box["width"] - width) <= 1,
        f"Right panel slides over full width on {width}x{height}",
        {"position": side_position, "side_box": side_box},
    )
    check(not overflow_panel["overflowX"], f"Zero horizontal overflow on {width}x{height} right panel", overflow_panel)
    page.locator("#closePanel").click()
    page.wait_for_timeout(40)

    check(not errors["pageerror"] and not errors["console_error"], f"Zero JS/console errors on {width}x{height}", errors)
    ctx.close()
    return {
        "viewport": f"{width}x{height}",
        "rail_display_when_closed": rail_display_closed,
        "drawer_rail_box": rail_box,
        "drawer_channels_box": channels_box,
        "back_button_closed_drawer": not drawer_after_back,
        "escape_closed_drawer": not drawer_after_esc,
        "side_slide_over": {"position": side_position, "box": side_box},
        "overflow_checks": {
            "home": overflow_home,
            "drawer": overflow_drawer,
            "space": overflow_space,
            "panel": overflow_panel,
        },
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify spaces-v8.html in headless Chromium.")
    parser.add_argument("--html-path", type=Path, default=DEFAULT_HTML_PATH)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "docs" / "08-interfaces" / "ui-implementation-progress" / "evidence" / "wave0",
    )
    args = parser.parse_args()

    html_path: Path = args.html_path.resolve()
    check(html_path.is_file(), "Reference HTML exists", {"path": str(html_path)})
    html_size = html_path.stat().st_size
    html_sha = sha256_file(html_path)
    check(html_size == EXPECTED_HTML_SIZE, "Reference HTML exact byte size", {"actual": html_size, "expected": EXPECTED_HTML_SIZE})
    check(html_sha == EXPECTED_HTML_SHA256, "Reference HTML exact SHA-256", {"actual": html_sha, "expected": EXPECTED_HTML_SHA256})

    out_dir: Path = args.out_dir.resolve()
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "v8_reference_trace.json"

    html_uri = html_path.as_uri()
    trace_shots: list[dict[str, Any]] = []
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        browser_version = browser.version
        pc_res = run_pc_suite(browser, html_uri, shots_dir, trace_shots)
        ime_res = run_ime_and_input_suite(browser, html_uri)
        mob390_res = run_mobile_suite(browser, html_uri, 390, 844, shots_dir, trace_shots, True, "v8_ref_mobile_390.png")
        mob360_res = run_mobile_suite(browser, html_uri, 360, 800, shots_dir, trace_shots, False, "v8_ref_mobile_360.png")
        browser.close()

    trace = {
        "meta": {
            "timestamp_utc": started_at,
            "browser": f"chromium {browser_version}",
            "platform": sys.platform,
            "python_version": sys.version.split()[0],
            "reference_html": {
                "path": str(html_path),
                "size_bytes": html_size,
                "sha256": html_sha,
                "verified_unchanged": True,
            },
        },
        "pc_1440x900": pc_res,
        "ime_and_input": ime_res,
        "mobile_390x844": mob390_res,
        "mobile_360x800": mob360_res,
        "screenshots": trace_shots,
        "summary": {
            "status": "PASS",
            "screenshots_captured": len(trace_shots),
            "js_errors": 0,
        },
    }
    trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: verified {html_path.name} ({html_sha[:12]}...), captured {len(trace_shots)} screenshots, wrote {trace_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
