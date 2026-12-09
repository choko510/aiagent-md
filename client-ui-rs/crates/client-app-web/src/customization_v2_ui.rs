//! Web Rust/WASM Platform 2.0 Renderer, CSP-safe CSSOM Theme v2 Applicator,
//! Studio 2.0 UI, Extension Manager / Marketplace / Sync / Rollback UI,
//! and Safe Mode + Extension Bisect UI.
//!
//! Security & CSP invariants (CUI-T18 / R09 P1-05 & P1-07):
//! - Zero inline `style=` attributes, zero `on*=` attributes, zero `<script>`/`<iframe>`.
//! - All user/extension text strictly escaped via `client_view_model::escape_html`.
//! - Theme v2 tokens applied strictly via CSSOM `document.documentElement.style.setProperty`.
//! - Interactive controls carry `v2-touch-44` (`>= 44px` touch target) and ARIA roles.
//! - Notifications & extension surfaces render mandatory `[Extension: <displayName>]` provenance chrome.

use crate::cui_t18_guard::{CuiT18Policy, CuiT18Violation};
use client_core::{
    CompatibilityDiagnostic, CompatibilityEngine, CompositionContext, CompositionPlan,
    DiagnosticSeverity, ExtensionCandidate, SlotRenderPlan, all_reference_extension_candidates,
};
use client_theme::{
    ResolvedThemeV2, SemanticTokensV2, ThemeLayerPatchV2, resolve_theme_v2, to_cssom_properties,
};
use client_transport::{
    ExtensionInstallationDto, MarketplacePackageV2Dto, WorkspaceConfigHeadDto,
};
use client_transport::client_ui_model::{ComponentKindV2, SlotId, SurfaceV2, UiNodeV2};
use client_view_model::escape_html;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap};

// =============================================================================
// 1. CSP-Safe CSSOM Theme v2 Applicator
// =============================================================================

/// Pure-Rust diff of CSSOM custom properties (`--aiagent-*`) to apply via `setProperty` / `removeProperty`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CssomPropertyDiff {
    pub set_properties: BTreeMap<String, String>,
    pub removed_properties: Vec<String>,
}

/// Validates a single CSSOM property name/value pair before applying to `documentElement.style`.
#[must_use]
pub fn is_safe_cssom_property(name: &str, value: &str) -> bool {
    if !name.starts_with("--aiagent-") || name.len() > 96 {
        return false;
    }
    if !name
        .bytes()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return false;
    }
    let lower = value.to_ascii_lowercase();
    !(value.is_empty()
        || value.len() > 256
        || lower.contains("javascript:")
        || lower.contains("url(")
        || lower.contains("@import")
        || lower.contains("<script")
        || lower.contains("expression(")
        || value.contains(';')
        || value.contains('{')
        || value.contains('}'))
}

/// Computes a deterministic, CSP-safe CSSOM property diff from `previous` to `resolved`.
#[must_use]
pub fn compute_cssom_diff(
    previous: &BTreeMap<String, String>,
    resolved: &ResolvedThemeV2,
) -> CssomPropertyDiff {
    let next = to_cssom_properties(resolved);
    let mut set_properties = BTreeMap::new();
    let mut removed_properties = Vec::new();

    for (k, v) in &next {
        if !is_safe_cssom_property(k, v) {
            continue;
        }
        if previous.get(k) != Some(v) {
            set_properties.insert(k.clone(), v.clone());
        }
    }

    for k in previous.keys() {
        if !next.contains_key(k) {
            removed_properties.push(k.clone());
        }
    }

    CssomPropertyDiff {
        set_properties,
        removed_properties,
    }
}

/// Applies validated Theme v2 CSSOM properties directly to `document.documentElement.style`
/// on `wasm32-unknown-unknown` using `setProperty` (zero inline `<style>` or `style=` relaxation).
#[cfg(target_arch = "wasm32")]
pub fn apply_theme_v2_cssom(
    document: &web_sys::Document,
    resolved: &ResolvedThemeV2,
) -> Result<usize, String> {
    use wasm_bindgen::{JsCast, JsValue};

    let root = document
        .document_element()
        .ok_or_else(|| "document.documentElement unavailable".to_string())?;
    let style = js_sys::Reflect::get(&root, &JsValue::from_str("style"))
        .map_err(|_| "failed to access documentElement.style".to_string())?;
    let set_prop = js_sys::Reflect::get(&style, &JsValue::from_str("setProperty"))
        .map_err(|_| "failed to access style.setProperty".to_string())?
        .dyn_into::<js_sys::Function>()
        .map_err(|_| "style.setProperty is not callable".to_string())?;

    let props = to_cssom_properties(resolved);
    let mut applied = 0usize;
    for (k, v) in &props {
        if !is_safe_cssom_property(k, v) {
            continue;
        }
        set_prop
            .call2(&style, &JsValue::from_str(k), &JsValue::from_str(v))
            .map_err(|_| format!("style.setProperty failed for {k}"))?;
        applied += 1;
    }
    Ok(applied)
}

/// Native host-testable CSSOM Theme v2 applicator updating an in-memory property map.
#[cfg(not(target_arch = "wasm32"))]
pub fn apply_theme_v2_cssom(
    previous: &mut BTreeMap<String, String>,
    resolved: &ResolvedThemeV2,
) -> CssomPropertyDiff {
    let diff = compute_cssom_diff(previous, resolved);
    for k in &diff.removed_properties {
        previous.remove(k);
    }
    for (k, v) in &diff.set_properties {
        previous.insert(k.clone(), v.clone());
    }
    diff
}

// =============================================================================
// 2. Declarative CUI-T18-Safe Web DOM Renderer (29 Components & 16 Slots)
// =============================================================================

fn prop_str<'a>(node: &'a UiNodeV2, key: &str) -> &'a str {
    node.props
        .as_ref()
        .and_then(|m| m.get(key))
        .and_then(Value::as_str)
        .unwrap_or("")
}

fn prop_f64(node: &UiNodeV2, key: &str) -> Option<f64> {
    node.props
        .as_ref()
        .and_then(|m| m.get(key))
        .and_then(Value::as_f64)
}

fn render_node_html(
    node_id: &str,
    by_id: &HashMap<&str, &UiNodeV2>,
    ext_id: &str,
    depth: usize,
    out: &mut String,
) {
    if depth > 24 {
        return;
    }
    let Some(node) = by_id.get(node_id).copied() else {
        return;
    };

    let safe_ext = escape_html(ext_id);
    let safe_id = escape_html(&node.id);

    match node.kind {
        ComponentKindV2::Row => {
            out.push_str(&format!(
                r#"<div class="v2-row" data-node-id="{safe_id}" role="group">"#
            ));
            if let Some(children) = &node.children {
                for ch in children {
                    render_node_html(ch, by_id, ext_id, depth + 1, out);
                }
            }
            out.push_str("</div>");
        }
        ComponentKindV2::Column => {
            out.push_str(&format!(
                r#"<div class="v2-col" data-node-id="{safe_id}" role="group">"#
            ));
            if let Some(children) = &node.children {
                for ch in children {
                    render_node_html(ch, by_id, ext_id, depth + 1, out);
                }
            }
            out.push_str("</div>");
        }
        ComponentKindV2::Grid => {
            out.push_str(&format!(
                r#"<div class="v2-grid" data-node-id="{safe_id}" role="group">"#
            ));
            if let Some(children) = &node.children {
                for ch in children {
                    render_node_html(ch, by_id, ext_id, depth + 1, out);
                }
            }
            out.push_str("</div>");
        }
        ComponentKindV2::Card => {
            let title = escape_html(prop_str(node, "title"));
            out.push_str(&format!(
                r#"<article class="v2-card" data-node-id="{safe_id}">"#
            ));
            if !title.is_empty() {
                out.push_str(&format!(r#"<h4 class="v2-card-title">{title}</h4>"#));
            }
            if let Some(children) = &node.children {
                for ch in children {
                    render_node_html(ch, by_id, ext_id, depth + 1, out);
                }
            }
            out.push_str("</article>");
        }
        ComponentKindV2::Text | ComponentKindV2::RichText => {
            let txt = if node.kind == ComponentKindV2::RichText {
                prop_str(node, "markdown")
            } else {
                prop_str(node, "text")
            };
            let safe_txt = escape_html(txt);
            out.push_str(&format!(
                r#"<p class="v2-text" data-node-id="{safe_id}">{safe_txt}</p>"#
            ));
        }
        ComponentKindV2::Metric => {
            let label = escape_html(prop_str(node, "label"));
            let val = escape_html(prop_str(node, "value"));
            let unit = escape_html(prop_str(node, "unit"));
            out.push_str(&format!(
                r#"<div class="v2-metric" data-node-id="{safe_id}"><span class="v2-metric-label">{label}</span><strong class="v2-metric-value">{val}</strong>"#
            ));
            if !unit.is_empty() {
                out.push_str(&format!(r#"<span class="v2-metric-unit">{unit}</span>"#));
            }
            out.push_str("</div>");
        }
        ComponentKindV2::Badge => {
            let label = escape_html(prop_str(node, "label"));
            let tone = escape_html(prop_str(node, "tone"));
            out.push_str(&format!(
                r#"<span class="v2-badge v2-tone-{tone}" data-node-id="{safe_id}">{label}</span>"#
            ));
        }
        ComponentKindV2::Progress => {
            let val = prop_f64(node, "value").unwrap_or(0.0);
            let max = prop_f64(node, "max").unwrap_or(100.0).max(1.0);
            let label = escape_html(prop_str(node, "label"));
            out.push_str(&format!(
                r#"<progress class="v2-progress" data-node-id="{safe_id}" value="{val}" max="{max}" aria-label="{label}"></progress>"#
            ));
        }
        ComponentKindV2::Button => {
            let label = escape_html(prop_str(node, "label"));
            let action_id = escape_html(prop_str(node, "actionId"));
            out.push_str(&format!(
                r#"<button type="button" class="v2-btn v2-touch-44" data-node-id="{safe_id}" data-v2-ext="{safe_ext}" data-v2-action="{action_id}" aria-label="{label}">{label}</button>"#
            ));
        }
        ComponentKindV2::Callout => {
            let title = escape_html(prop_str(node, "title"));
            let msg = escape_html(prop_str(node, "message"));
            let tone = escape_html(prop_str(node, "tone"));
            out.push_str(&format!(
                r#"<aside class="v2-callout v2-tone-{tone}" role="note" data-node-id="{safe_id}"><strong>{title}</strong><p>{msg}</p></aside>"#
            ));
        }
        ComponentKindV2::KeyValue => {
            out.push_str(&format!(r#"<dl class="v2-kv" data-node-id="{safe_id}">"#));
            if let Some(items) = node
                .props
                .as_ref()
                .and_then(|m| m.get("items"))
                .and_then(Value::as_array)
            {
                for item in items {
                    let k = escape_html(item.get("key").and_then(Value::as_str).unwrap_or(""));
                    let v = escape_html(item.get("value").and_then(Value::as_str).unwrap_or(""));
                    out.push_str(&format!(r#"<dt>{k}</dt><dd>{v}</dd>"#));
                }
            }
            out.push_str("</dl>");
        }
        ComponentKindV2::List => {
            out.push_str(&format!(r#"<ul class="v2-list" data-node-id="{safe_id}">"#));
            if let Some(items) = node
                .props
                .as_ref()
                .and_then(|m| m.get("items"))
                .and_then(Value::as_array)
            {
                for item in items {
                    let text = item
                        .as_str()
                        .map(escape_html)
                        .unwrap_or_else(|| escape_html(&item.to_string()));
                    out.push_str(&format!(r#"<li class="v2-list-item v2-touch-44">{text}</li>"#));
                }
            }
            out.push_str("</ul>");
        }
        ComponentKindV2::Divider => {
            out.push_str(&format!(
                r#"<hr class="v2-divider" data-node-id="{safe_id}" />"#
            ));
        }
        ComponentKindV2::CodeBlock => {
            let code = escape_html(prop_str(node, "code"));
            out.push_str(&format!(
                r#"<pre class="v2-codeblock" data-node-id="{safe_id}"><code>{code}</code></pre>"#
            ));
        }
        ComponentKindV2::Error => {
            let title = escape_html(prop_str(node, "title"));
            let msg = escape_html(prop_str(node, "message"));
            out.push_str(&format!(
                r#"<div class="v2-error" role="alert" data-node-id="{safe_id}"><strong>{title}</strong><span>{msg}</span></div>"#
            ));
        }
        ComponentKindV2::Toggle
        | ComponentKindV2::Select
        | ComponentKindV2::TextInput
        | ComponentKindV2::NumberInput
        | ComponentKindV2::DateTimeInput
        | ComponentKindV2::Slider
        | ComponentKindV2::ChoiceGroup => {
            let label = escape_html(prop_str(node, "label"));
            let kind_str = escape_html(node.kind.as_str());
            out.push_str(&format!(
                r#"<div class="v2-input v2-touch-44" data-node-id="{safe_id}" data-kind="{kind_str}" role="group" aria-label="{label}"><span>{label}</span></div>"#
            ));
        }
        ComponentKindV2::Form
        | ComponentKindV2::Tabs
        | ComponentKindV2::Accordion
        | ComponentKindV2::Table
        | ComponentKindV2::Chart
        | ComponentKindV2::Image => {
            let kind_str = escape_html(node.kind.as_str());
            let title = escape_html(prop_str(node, "title"));
            out.push_str(&format!(
                r#"<div class="v2-widget" data-node-id="{safe_id}" data-kind="{kind_str}">"#
            ));
            if !title.is_empty() {
                out.push_str(&format!(r#"<span class="v2-widget-title">{title}</span>"#));
            }
            if let Some(children) = &node.children {
                for ch in children {
                    render_node_html(ch, by_id, ext_id, depth + 1, out);
                }
            }
            out.push_str("</div>");
        }
    }
}

/// Renders a validated UI IR v2 surface into CUI-T18-safe HTML with mandatory
/// `[Extension: <displayName>]` provenance chrome.
#[must_use]
pub fn render_surface_v2_html(
    surface: &SurfaceV2,
    extension_id: &str,
    provenance_display_name: &str,
) -> String {
    let mut by_id: HashMap<&str, &UiNodeV2> = HashMap::with_capacity(surface.nodes.len());
    for n in &surface.nodes {
        by_id.insert(n.id.as_str(), n);
    }

    let safe_ext = escape_html(extension_id);
    let safe_surf = escape_html(&surface.surface_id);
    let safe_prov = escape_html(provenance_display_name);

    let mut html = format!(
        r#"<div class="v2-surface" data-v2-ext="{safe_ext}" data-v2-surface="{safe_surf}" role="region" aria-label="{safe_prov}"><span class="v2-provenance-badge">[Extension: {safe_prov}]</span>"#
    );
    render_node_html(&surface.root, &by_id, extension_id, 0, &mut html);
    html.push_str("</div>");
    html
}

/// Renders all 16 stable slots for a composed `CompositionPlan` and its active candidates.
#[must_use]
pub fn render_all_16_slots_html(
    plan: &CompositionPlan,
    candidates: &[ExtensionCandidate],
) -> String {
    let mut surfaces_by_key: HashMap<(&str, &str), &SurfaceV2> = HashMap::new();
    for cand in candidates {
        for surf in &cand.manifest.surfaces {
            surfaces_by_key.insert(
                (cand.manifest.extension_id.as_str(), surf.surface_id.as_str()),
                surf,
            );
        }
    }

    let mut out = String::from(r#"<div class="v2-slots-container" data-v2-slots="16">"#);
    for slot in SlotId::ALL {
        let Some(slot_plan) = plan.slot_plans.get(&slot) else {
            continue;
        };
        render_single_slot_html(slot_plan, &surfaces_by_key, &mut out);
    }
    out.push_str("</div>");
    out
}

fn render_single_slot_html(
    slot_plan: &SlotRenderPlan,
    surfaces_by_key: &HashMap<(&str, &str), &SurfaceV2>,
    out: &mut String,
) {
    let slot_name = escape_html(slot_plan.slot.as_str());
    let std_flag = if slot_plan.using_standard_ui {
        "true"
    } else {
        "false"
    };
    out.push_str(&format!(
        r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="{std_flag}" role="region" aria-label="Slot {slot_name}">"#
    ));

    for contrib in &slot_plan.visible {
        if let Some(surf_id) = &contrib.surface_id
            && let Some(surf) =
                surfaces_by_key.get(&(contrib.extension_id.as_str(), surf_id.as_str()))
        {
            out.push_str(&render_surface_v2_html(
                surf,
                &contrib.extension_id,
                &contrib.provenance_display_name,
            ));
        } else {
            let ext = escape_html(&contrib.extension_id);
            let prov = escape_html(&contrib.provenance_display_name);
            out.push_str(&format!(
                r#"<div class="v2-contrib-placeholder" data-v2-ext="{ext}">[Extension: {prov}]</div>"#
            ));
        }
    }

    if !slot_plan.overflow.is_empty() {
        out.push_str(&format!(
            r#"<details class="v2-slot-overflow"><summary class="v2-touch-44">More ({})</summary><ul>"#,
            slot_plan.overflow.len()
        ));
        for ov in &slot_plan.overflow {
            let ext = escape_html(&ov.extension_id);
            let prov = escape_html(&ov.provenance_display_name);
            out.push_str(&format!(
                r#"<li class="v2-overflow-item v2-touch-44" data-v2-ext="{ext}">[Extension: {prov}]</li>"#
            ));
        }
        out.push_str("</ul></details>");
    }

    out.push_str("</section>");
}

// =============================================================================
// 3. Studio 2.0, Extension Manager, Marketplace, Sync, Rollback & Safe Mode/Bisect UI
// =============================================================================

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StudioV2WebState {
    pub prompt: String,
    pub base_release_id: Option<String>,
    pub expected_base_artifact_sha256: Option<String>,
    pub candidate_extension_id: Option<String>,
    pub candidate_artifact_sha256: Option<String>,
    pub diff_lines: Vec<String>,
    pub diagnostics: Vec<CompatibilityDiagnostic>,
    pub preview_html: String,
}

#[must_use]
pub fn render_studio_v2_html(state: &StudioV2WebState) -> String {
    let prompt = escape_html(&state.prompt);
    let has_blocked = state
        .diagnostics
        .iter()
        .any(|d| d.severity == DiagnosticSeverity::Blocked);
    let sha = escape_html(
        state
            .candidate_artifact_sha256
            .as_deref()
            .unwrap_or("unverified"),
    );

    let mut html = format!(
        r#"<section class="v2-studio" role="region" aria-label="Customization Studio 2.0"><h3>Customization Studio 2.0</h3><div class="v2-studio-prompt" data-prompt="{prompt}"><button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="generate">Generate Draft</button>"#
    );
    if let Some(base_id) = &state.base_release_id {
        let safe_base = escape_html(base_id);
        let safe_base_sha = escape_html(
            state
                .expected_base_artifact_sha256
                .as_deref()
                .unwrap_or(""),
        );
        html.push_str(&format!(
            r#"<button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="patch" data-base-release="{safe_base}" data-base-sha="{safe_base_sha}">CAS Patch</button>"#
        ));
    }
    html.push_str("</div>");

    if !state.diff_lines.is_empty() {
        html.push_str(r#"<div class="v2-studio-diff" role="region" aria-label="Manifest Diff"><ul>"#);
        for line in &state.diff_lines {
            let safe = escape_html(line);
            html.push_str(&format!(r#"<li><code>{safe}</code></li>"#));
        }
        html.push_str("</ul></div>");
    }

    if !state.diagnostics.is_empty() {
        html.push_str(r#"<ul class="v2-studio-diagnostics" role="list">"#);
        for diag in &state.diagnostics {
            let sev = escape_html(&format!("{:?}", diag.severity));
            let code = escape_html(&diag.code);
            let msg = escape_html(&diag.message);
            html.push_str(&format!(
                r#"<li class="v2-diag" data-severity="{sev}"><strong>{sev}</strong> [{code}] {msg}</li>"#
            ));
        }
        html.push_str("</ul>");
    }

    if !state.preview_html.is_empty() {
        html.push_str(r#"<div class="v2-studio-preview">"#);
        html.push_str(&state.preview_html);
        html.push_str("</div>");
    }

    let disabled_attr = if has_blocked { " disabled" } else { "" };
    html.push_str(&format!(
        r#"<div class="v2-studio-actions"><button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="approve" data-v2-approve-sha="{sha}"{disabled_attr}>Approve Digest</button></div></section>"#
    ));
    html
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionManagerWebState {
    pub head: Option<WorkspaceConfigHeadDto>,
    pub installations: Vec<ExtensionInstallationDto>,
    pub marketplace_packages: Vec<MarketplacePackageV2Dto>,
    pub applied_snapshot_sha256: Option<String>,
}

#[must_use]
pub fn render_extension_manager_html(state: &ExtensionManagerWebState) -> String {
    let rev = state.head.as_ref().map_or(0, |h| h.config_revision);
    let epoch = state.head.as_ref().map_or(0, |h| h.revocation_epoch);
    let snap = escape_html(state.applied_snapshot_sha256.as_deref().unwrap_or("none"));

    let mut html = format!(
        r#"<section class="v2-ext-manager" role="region" aria-label="Extension Manager"><h3>Extension Manager</h3><div class="v2-sync-bar" data-config-revision="{rev}" data-revocation-epoch="{epoch}" data-snapshot-sha="{snap}"><span>Revision {rev} · Epoch {epoch}</span><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="sync">Sync Now</button><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="promote-lkg">Promote LKG</button><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="rollback">Rollback</button></div>"#
    );

    html.push_str(r#"<ul class="v2-installed-list" role="list">"#);
    for inst in &state.installations {
        let ext = escape_html(&inst.extension_id);
        let kind = escape_html(&inst.package_kind);
        let status = if inst.quarantined {
            "quarantined"
        } else if inst.enabled {
            "enabled"
        } else {
            "disabled"
        };
        html.push_str(&format!(
            r#"<li class="v2-installed-item" data-v2-ext="{ext}" data-status="{status}"><span>{ext} ({kind})</span><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="toggle" data-v2-ext="{ext}">Toggle</button><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="revoke" data-v2-ext="{ext}">Revoke</button></li>"#
        ));
    }
    html.push_str("</ul>");

    html.push_str(r#"<div class="v2-marketplace" role="region" aria-label="Marketplace"><h4>Marketplace</h4><ul role="list">"#);
    for pkg in &state.marketplace_packages {
        let ext = escape_html(&pkg.extension_id);
        let ver = escape_html(&pkg.version);
        let vis = escape_html(&pkg.visibility);
        let pub_name = escape_html(&pkg.publisher);
        html.push_str(&format!(
            r#"<li class="v2-marketplace-pkg" data-v2-ext="{ext}" data-visibility="{vis}"><span>{ext} v{ver} by {pub_name}</span><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="install-pkg" data-pkg-id="{}">Install</button></li>"#,
            escape_html(&pkg.id)
        ));
    }
    html.push_str("</ul></div></section>");
    html
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SafeModeBisectWebState {
    pub safe_mode_active: bool,
    pub consecutive_failures: u32,
    pub reason: Option<String>,
    pub bisect_active: bool,
    pub bisect_testing_extensions: Vec<String>,
    pub bisect_culprit: Option<String>,
}

#[must_use]
pub fn render_safe_mode_bisect_html(state: &SafeModeBisectWebState) -> String {
    let reason = escape_html(
        state
            .reason
            .as_deref()
            .unwrap_or("Protected standard UI recovery active"),
    );
    let mut html = format!(
        r#"<section class="v2-safe-mode" data-protected-shell="true" role="alert" aria-label="Safe Mode and Extension Bisect"><h3>Safe Mode &amp; Extension Bisect</h3><p data-failures="{}">{reason}</p><div class="v2-safe-actions"><button type="button" class="v2-btn v2-touch-44" data-v2-safe-action="restore-standard">Restore Standard UI</button><button type="button" class="v2-btn v2-touch-44" data-v2-safe-action="rollback-lkg">Rollback to LKG</button></div>"#,
        state.consecutive_failures
    );

    if state.bisect_active {
        html.push_str(r#"<div class="v2-bisect-panel" role="region" aria-label="Extension Bisect"><h4>Extension Bisect Active</h4><ul role="list">"#);
        for ext in &state.bisect_testing_extensions {
            html.push_str(&format!(r#"<li>{}</li>"#, escape_html(ext)));
        }
        html.push_str(
            r#"</ul><div class="v2-bisect-controls"><button type="button" class="v2-btn v2-touch-44" data-v2-bisect-action="good">Mark Good</button><button type="button" class="v2-btn v2-touch-44" data-v2-bisect-action="bad">Mark Bad</button><button type="button" class="v2-btn v2-touch-44" data-v2-bisect-action="abort">Abort Bisect</button></div></div>"#,
        );
    }

    if let Some(culprit) = &state.bisect_culprit {
        let safe = escape_html(culprit);
        html.push_str(&format!(
            r#"<div class="v2-bisect-culprit" data-culprit="{safe}">Culprit isolated: <strong>{safe}</strong></div>"#
        ));
    }

    html.push_str("</section>");
    html
}

// =============================================================================
// 4. Unified Web Platform 2.0 Runtime (Wired into WebAppController)
// =============================================================================

#[derive(Debug, Clone)]
pub struct WebCustomizationV2Runtime {
    pub candidates: Vec<ExtensionCandidate>,
    pub composition_plan: CompositionPlan,
    pub resolved_theme_v2: ResolvedThemeV2,
    pub applied_cssom: BTreeMap<String, String>,
    pub studio: StudioV2WebState,
    pub manager: ExtensionManagerWebState,
    pub safe_mode: SafeModeBisectWebState,
}

impl Default for WebCustomizationV2Runtime {
    fn default() -> Self {
        Self::new_empty()
    }
}

impl WebCustomizationV2Runtime {
    /// Clean production startup with zero seed extensions (all 16 slots default to standard UI).
    #[must_use]
    pub fn new_empty() -> Self {
        let ctx = CompositionContext {
            platform: "web".to_string(),
            ..Default::default()
        };
        let plan = CompatibilityEngine::compose(&[], &ctx);
        let (resolved_theme_v2, _) =
            resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
        Self {
            candidates: Vec::new(),
            composition_plan: plan,
            resolved_theme_v2,
            applied_cssom: BTreeMap::new(),
            studio: StudioV2WebState::default(),
            manager: ExtensionManagerWebState::default(),
            safe_mode: SafeModeBisectWebState::default(),
        }
    }

    /// Loads and composes all 6 reference extensions on the `web` platform (verified against CUI-T18).
    pub fn load_reference_extensions(
        &mut self,
        cui_t18: &CuiT18Policy,
    ) -> Result<&CompositionPlan, CuiT18Violation> {
        let cands = all_reference_extension_candidates();
        for cand in &cands {
            cui_t18.verify_declarative_manifest_v2(&cand.manifest)?;
        }
        let ctx = CompositionContext {
            platform: "web".to_string(),
            ..Default::default()
        };
        self.composition_plan = CompatibilityEngine::compose(&cands, &ctx);
        self.candidates = cands;
        Ok(&self.composition_plan)
    }

    /// Re-resolves Theme v2 with an optional active theme patch and device overrides.
    pub fn update_theme_v2(
        &mut self,
        active_theme: Option<&ThemeLayerPatchV2>,
        device_overrides: Option<&ThemeLayerPatchV2>,
        system_prefers_dark: bool,
    ) -> &ResolvedThemeV2 {
        let (resolved, _) = resolve_theme_v2(
            &SemanticTokensV2::builtin_dark(),
            active_theme,
            device_overrides,
            None,
            system_prefers_dark,
        );
        self.resolved_theme_v2 = resolved;
        &self.resolved_theme_v2
    }

    /// Renders all 16 Web DOM slots for the active Platform 2.0 composition.
    #[must_use]
    pub fn render_slots_html(&self) -> String {
        render_all_16_slots_html(&self.composition_plan, &self.candidates)
    }
}
