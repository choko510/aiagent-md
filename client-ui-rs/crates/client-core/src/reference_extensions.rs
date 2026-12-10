//! Complete, valid Manifest v2 + UI IR v2 builders for all 6 Platform 2.0
//! reference extensions (`architecture.md §3`).
//!
//! All 6 extensions validate cleanly via `client_ui_model::validate_manifest_v2_str`
//! and compose simultaneously with 0 `BLOCKED` diagnostics.

use crate::compatibility::ExtensionCandidate;
use client_ui_model::{ManifestV2, sha256_hex, validate_manifest_v2_str};

pub const EXT_CONTEXT_METER_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.context-meter",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "header_meter",
      "slot": "chat.header.widgets",
      "surfaceId": "surf_context_meter",
      "priority": 100
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_context_meter",
      "revision": 1,
      "root": "root_row",
      "title": "Context Meter",
      "fallbackText": "Context window usage meter",
      "nodes": [
        {
          "id": "root_row",
          "kind": "Row",
          "children": ["usage_metric", "usage_bar", "compact_btn"],
          "props": { "gap": "sm", "align": "center" }
        },
        {
          "id": "usage_metric",
          "kind": "Metric",
          "props": { "label": "Context", "value": "62%", "unit": "tokens" }
        },
        {
          "id": "usage_bar",
          "kind": "Progress",
          "props": { "value": 62, "max": 100, "label": "Context window" }
        },
        {
          "id": "compact_btn",
          "kind": "Button",
          "props": { "label": "Compact", "actionId": "act_compact", "variant": "secondary" }
        }
      ],
      "actions": [
        {
          "id": "act_compact",
          "kind": "InvokeCapability",
          "label": "Compact Context",
          "capability": "context.compact.run",
          "requiresConfirmation": true,
          "defaults": { "strategy": "auto" }
        }
      ],
      "dataModel": {
        "contextUsedPct": 62
      }
    }
  ],
  "capabilities": ["context.usage.read", "context.compact.run"],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Context Meter" }
}"#;

pub const EXT_COST_TRACKER_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.cost-tracker",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "header_cost",
      "slot": "chat.header.widgets",
      "surfaceId": "surf_cost_tracker",
      "priority": 90
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_cost_tracker",
      "revision": 1,
      "root": "root_row",
      "title": "Cost Tracker",
      "fallbackText": "Workspace session token cost tracker",
      "nodes": [
        {
          "id": "root_row",
          "kind": "Row",
          "children": ["cost_metric", "budget_badge"],
          "props": { "gap": "xs", "align": "center" }
        },
        {
          "id": "cost_metric",
          "kind": "Metric",
          "props": { "label": "Session", "value": "$0.14", "caption": "USD" }
        },
        {
          "id": "budget_badge",
          "kind": "Badge",
          "props": { "label": "Within Budget", "tone": "success" }
        }
      ],
      "actions": [],
      "dataModel": {
        "sessionCostUsd": 0.14
      }
    }
  ],
  "capabilities": ["usage.summary.read"],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Cost Tracker" }
}"#;

pub const EXT_MESSAGE_TRANSLATOR_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.message-translator",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "msg_translate_action",
      "slot": "chat.message.actions",
      "surfaceId": "surf_translate_btn",
      "priority": 80
    },
    {
      "id": "msg_translate_footer",
      "slot": "chat.message.footer",
      "surfaceId": "surf_translate_result",
      "priority": 80
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_translate_btn",
      "revision": 1,
      "root": "translate_btn",
      "title": "Translate Message",
      "fallbackText": "Translate chat message",
      "nodes": [
        {
          "id": "translate_btn",
          "kind": "Button",
          "props": { "label": "Translate", "actionId": "act_translate", "variant": "ghost" }
        }
      ],
      "actions": [
        {
          "id": "act_translate",
          "kind": "InvokeCapability",
          "label": "Translate",
          "capability": "chat.message.translate",
          "defaults": { "targetLanguage": "en" }
        }
      ],
      "dataModel": {
        "targetLanguage": "en"
      }
    },
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_translate_result",
      "revision": 1,
      "root": "translated_callout",
      "title": "Translation",
      "fallbackText": "Translated message text",
      "nodes": [
        {
          "id": "translated_callout",
          "kind": "Callout",
          "props": { "title": "Translation", "message": "Ready to translate.", "tone": "info" }
        }
      ],
      "actions": [],
      "dataModel": {}
    }
  ],
  "capabilities": ["chat.message.translate"],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Message Translator" }
}"#;

pub const EXT_QUICK_PROMPTS_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.quick-prompts",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "composer_quick_action",
      "slot": "composer.actions",
      "surfaceId": "surf_quick_prompts",
      "priority": 70
    },
    {
      "id": "composer_quick_shortcut",
      "slot": "composer.shortcuts",
      "surfaceId": "surf_quick_prompts",
      "priority": 70,
      "shortcut": "Alt+P",
      "command": "quickprompts.open"
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_quick_prompts",
      "revision": 1,
      "root": "root_col",
      "title": "Quick Prompts",
      "fallbackText": "Saved quick prompt templates",
      "nodes": [
        {
          "id": "root_col",
          "kind": "Column",
          "children": ["prompt_list", "btn_row"],
          "props": { "gap": "sm" }
        },
        {
          "id": "prompt_list",
          "kind": "List",
          "props": {
            "items": ["Summarize thread", "Draft status update", "Extract action items"],
            "emptyText": "No saved prompts"
          }
        },
        {
          "id": "btn_row",
          "kind": "Row",
          "children": ["insert_btn", "send_btn"],
          "props": { "gap": "xs" }
        },
        {
          "id": "insert_btn",
          "kind": "Button",
          "props": { "label": "Insert", "actionId": "act_insert", "variant": "secondary" }
        },
        {
          "id": "send_btn",
          "kind": "Button",
          "props": { "label": "Send", "actionId": "act_send", "variant": "primary" }
        }
      ],
      "actions": [
        {
          "id": "act_insert",
          "kind": "InvokeCapability",
          "label": "Insert Prompt",
          "capability": "ui.composer.insert",
          "defaults": { "text": "Summarize thread" }
        },
        {
          "id": "act_send",
          "kind": "InvokeCapability",
          "label": "Send Prompt",
          "capability": "chat.messages.send",
          "requiresConfirmation": true,
          "defaults": { "text": "Summarize thread" }
        }
      ],
      "dataModel": {}
    }
  ],
  "capabilities": [
    "ui.composer.insert",
    "chat.messages.send",
    "storage.kv.get",
    "storage.kv.set"
  ],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Quick Prompts" }
}"#;

pub const EXT_AGENT_PROGRESS_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.agent-progress",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "panel_agent_progress",
      "slot": "workspace.panels",
      "surfaceId": "surf_agent_progress",
      "priority": 60
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_agent_progress",
      "revision": 1,
      "root": "progress_card",
      "title": "Agent Progress",
      "fallbackText": "Active agent task progress panel",
      "nodes": [
        {
          "id": "progress_card",
          "kind": "Card",
          "children": ["task_bar", "task_kv"],
          "props": { "title": "Active Task", "variant": "outlined" }
        },
        {
          "id": "task_bar",
          "kind": "Progress",
          "props": { "value": 75, "max": 100, "label": "Steps completed" }
        },
        {
          "id": "task_kv",
          "kind": "KeyValue",
          "props": {
            "items": [
              { "key": "Status", "value": "Running" },
              { "key": "Step", "value": "3 / 4" }
            ],
            "layout": "stacked"
          }
        }
      ],
      "actions": [],
      "dataModel": {
        "completedSteps": 3,
        "totalSteps": 4
      }
    }
  ],
  "capabilities": ["agent.task.read"],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Agent Progress" }
}"#;

pub const EXT_CUSTOM_HOME_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.custom-home",
  "publisher": "aiagent-reference",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "home_exclusive_layout",
      "slot": "home.layout",
      "surfaceId": "surf_custom_home",
      "priority": 50
    },
    {
      "id": "home_summary_widget",
      "slot": "home.widgets",
      "surfaceId": "surf_home_widget",
      "priority": 50
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_custom_home",
      "revision": 1,
      "root": "home_grid",
      "title": "Custom Home",
      "fallbackText": "Workspace home overview layout",
      "nodes": [
        {
          "id": "home_grid",
          "kind": "Grid",
          "children": ["welcome_card", "open_chat_btn"],
          "props": { "columns": 2, "gap": "md" }
        },
        {
          "id": "welcome_card",
          "kind": "Card",
          "children": ["welcome_text"],
          "props": { "title": "Workspace Overview", "variant": "elevated" }
        },
        {
          "id": "welcome_text",
          "kind": "Text",
          "props": { "text": "Your active workspace summary and shortcuts.", "variant": "body" }
        },
        {
          "id": "open_chat_btn",
          "kind": "Button",
          "props": { "label": "Open Chat", "actionId": "act_nav_chat", "variant": "primary" }
        }
      ],
      "actions": [
        {
          "id": "act_nav_chat",
          "kind": "Navigate",
          "label": "Open Chat",
          "target": "/chat",
          "capability": "ui.navigation.open"
        }
      ],
      "dataModel": {}
    },
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_home_widget",
      "revision": 1,
      "root": "home_metric",
      "title": "Home Metric",
      "fallbackText": "Workspace summary metric",
      "nodes": [
        {
          "id": "home_metric",
          "kind": "Metric",
          "props": { "label": "Active Runs", "value": "2" }
        }
      ],
      "actions": [],
      "dataModel": {}
    }
  ],
  "capabilities": ["usage.summary.read", "context.usage.read", "ui.navigation.open"],
  "fallback": { "mode": "standard_ui" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Custom Home" }
}"#;

pub const ALL_REFERENCE_EXTENSION_JSONS: &[(&str, &str)] = &[
    ("ext.context-meter", EXT_CONTEXT_METER_JSON),
    ("ext.cost-tracker", EXT_COST_TRACKER_JSON),
    ("ext.message-translator", EXT_MESSAGE_TRANSLATOR_JSON),
    ("ext.quick-prompts", EXT_QUICK_PROMPTS_JSON),
    ("ext.agent-progress", EXT_AGENT_PROGRESS_JSON),
    ("ext.custom-home", EXT_CUSTOM_HOME_JSON),
];

fn parse_reference_manifest(raw: &str) -> ManifestV2 {
    let res = validate_manifest_v2_str(raw);
    assert!(
        res.valid,
        "built-in reference extension failed validation: {:?} ({:?})",
        res.reject_code, res.message
    );
    res.value.expect("validated reference manifest")
}

pub fn context_meter_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_CONTEXT_METER_JSON)
}

pub fn cost_tracker_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_COST_TRACKER_JSON)
}

pub fn message_translator_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_MESSAGE_TRANSLATOR_JSON)
}

pub fn quick_prompts_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_QUICK_PROMPTS_JSON)
}

pub fn agent_progress_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_AGENT_PROGRESS_JSON)
}

pub fn custom_home_manifest() -> ManifestV2 {
    parse_reference_manifest(EXT_CUSTOM_HOME_JSON)
}

/// Returns all 6 validated Platform 2.0 reference extension manifests.
pub fn all_reference_extensions() -> Vec<ManifestV2> {
    ALL_REFERENCE_EXTENSION_JSONS
        .iter()
        .map(|(_, json)| parse_reference_manifest(json))
        .collect()
}

/// Returns all 6 reference extensions as enabled `ExtensionCandidate` entries ready for
/// `CompatibilityEngine::compose`.
pub fn all_reference_extension_candidates() -> Vec<ExtensionCandidate> {
    ALL_REFERENCE_EXTENSION_JSONS
        .iter()
        .enumerate()
        .map(|(idx, (id, json))| {
            let manifest = parse_reference_manifest(json);
            let sha = sha256_hex(json.as_bytes());
            ExtensionCandidate::from_manifest(
                format!("rel-ref-{}-{id}", idx + 1),
                sha,
                manifest,
                true,
            )
        })
        .collect()
}
