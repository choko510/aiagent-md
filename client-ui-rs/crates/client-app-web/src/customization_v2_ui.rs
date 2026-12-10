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
    CapabilityExecutionTarget, CompatibilityDiagnostic, CompatibilityEngine, CompositionContext,
    CompositionPlan, DiagnosticSeverity, ExtensionCandidate, LocalUiActionEffect, SlotRenderPlan,
    all_reference_extension_candidates, apply_capability_result_to_bindings,
    resolve_capability_execution_target,
};
use client_theme::{
    DEFAULT_GLOBAL_CASCADE_QUARANTINE_THRESHOLD, ExtensionQuota, ExtensionUsageSample,
    ExtensionWatchdog, GlobalWatchdogBudget, ResolvedThemeV2, SemanticTokensV2,
    TelemetryContextFlags, TelemetrySampleOutcome, ThemeLayerPatchV2, WatchdogTelemetrySampler,
    resolve_theme_v2, to_cssom_properties,
};
use client_transport::client_ui_model::{
    ActionExecutionContext as UiActionExecutionContext, MessageExtensionScopeKey, SlotId,
    SurfaceV2, UiActionV2,
};
use client_transport::{
    CapabilityConfirmChallenge, ExtensionInstallationDto, MarketplacePackageV2Dto,
    WorkspaceConfigHeadDto, parse_confirmation_challenge_from_error,
};
use client_view_model::escape_html;
use client_view_model::html_surface::{
    HtmlRenderContext, render_surface_v2_html as render_shared_surface_v2_html,
};
use serde::{Deserialize, Serialize};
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
// 2. Declarative CUI-T18-Safe Web DOM Renderer (Delegated to Shared `client_view_model::html_surface`)
// =============================================================================

/// Renders a validated `SurfaceV2` into CUI-T18-safe Web DOM HTML by delegating directly
/// to the shared `client_view_model::html_surface::render_surface_v2_html` renderer,
/// wrapped with `[Extension: <displayName>]` provenance chrome.
#[must_use]
pub fn render_surface_v2_html(
    surface: &SurfaceV2,
    extension_id: &str,
    provenance_display_name: &str,
) -> String {
    render_surface_v2_html_for_slot(surface, extension_id, provenance_display_name, None)
}

/// Renders a validated `SurfaceV2` for a specific `SlotId` using the shared HTML surface renderer.
#[must_use]
pub fn render_surface_v2_html_for_slot(
    surface: &SurfaceV2,
    extension_id: &str,
    provenance_display_name: &str,
    slot: Option<SlotId>,
) -> String {
    let safe_ext = escape_html(extension_id);
    let safe_surf = escape_html(&surface.surface_id);
    let safe_prov = escape_html(provenance_display_name);
    let ctx = HtmlRenderContext::new(extension_id, provenance_display_name, slot);
    let inner = render_shared_surface_v2_html(surface, &ctx);

    format!(
        r#"<div class="v2-surface" data-v2-ext="{safe_ext}" data-v2-surface="{safe_surf}" role="region" aria-label="{safe_prov}"><span class="v2-provenance-badge">[Extension: {safe_prov}]</span>{inner}</div>"#
    )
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
                (
                    cand.manifest.extension_id.as_str(),
                    surf.surface_id.as_str(),
                ),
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

/// Renders a single stable slot for placement at its real product UI anchor (R10-05).
#[must_use]
pub fn render_slot_html(
    slot: SlotId,
    plan: &CompositionPlan,
    candidates: &[ExtensionCandidate],
) -> String {
    let mut surfaces_by_key: HashMap<(&str, &str), &SurfaceV2> = HashMap::new();
    for cand in candidates {
        for surf in &cand.manifest.surfaces {
            surfaces_by_key.insert(
                (
                    cand.manifest.extension_id.as_str(),
                    surf.surface_id.as_str(),
                ),
                surf,
            );
        }
    }
    let mut out = String::new();
    if let Some(slot_plan) = plan.slot_plans.get(&slot) {
        render_single_slot_html(slot_plan, &surfaces_by_key, &mut out);
    } else {
        let slot_name = escape_html(slot.as_str());
        out.push_str(&format!(
            r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="true" role="region" aria-label="Slot {slot_name}"></section>"#
        ));
    }
    out
}

/// Supported non-protected host mutation operations for Web slots (R10-05).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WebHostMutationOp {
    Append,
    Insert,
    Move,
    Hide,
    Replace,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WebHostMutation {
    pub extension_id: String,
    pub target_id: String,
    pub op: WebHostMutationOp,
    pub payload_label: Option<String>,
}

/// Pending server-issued capability confirmation challenge awaiting explicit Trusted Shell approval (R11-01).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PendingCapabilityConfirmation {
    pub challenge: CapabilityConfirmChallenge,
    pub payload: serde_json::Value,
    pub session_epoch: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message_scope: Option<MessageExtensionScopeKey>,
    #[serde(default)]
    pub in_flight: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Parses an HTTP 409 `USER_CONFIRMATION_REQUIRED` challenge body, supporting both the canonical
/// `client_transport::parse_confirmation_challenge_from_error` shape and FastAPI's
/// `{"detail": {"error": "USER_CONFIRMATION_REQUIRED", "confirmationChallenge": ...}}` shape.
#[must_use]
pub fn parse_confirmation_challenge(status: u16, body: &str) -> Option<CapabilityConfirmChallenge> {
    if let Some(ch) = parse_confirmation_challenge_from_error(status, body) {
        return Some(ch);
    }
    if status != 409 {
        return None;
    }
    let parsed: serde_json::Value = serde_json::from_str(body).ok()?;
    let detail = parsed.get("detail").filter(|v| v.is_object())?;
    let err_code = detail
        .get("error")
        .or_else(|| detail.get("code"))
        .and_then(serde_json::Value::as_str)?;
    if err_code != "USER_CONFIRMATION_REQUIRED" {
        return None;
    }
    let ch_val = detail.get("confirmationChallenge")?;
    serde_json::from_value::<CapabilityConfirmChallenge>(ch_val.clone()).ok()
}

/// Renders the immutable Trusted Shell confirmation modal content (R11-01, strict CSP).
#[must_use]
pub fn render_trusted_confirm_modal_html(
    pending: Option<&PendingCapabilityConfirmation>,
) -> String {
    let Some(p) = pending else {
        return String::new();
    };
    let ch = &p.challenge;
    let ext = escape_html(&ch.extension_id);
    let cap = escape_html(&ch.capability_id);
    let summary = escape_html(if ch.summary.is_empty() {
        "Confirm capability execution"
    } else {
        ch.summary.as_str()
    });
    let payload_sha = escape_html(&ch.payload_sha256);
    let artifact_sha = escape_html(&ch.artifact_sha256);
    let challenge_id = escape_html(&ch.challenge_id);
    let expires_at = escape_html(&ch.expires_at);
    let disabled_attr = if p.in_flight { " disabled" } else { "" };
    let err_html = p.error.as_deref().map_or_else(String::new, |e| {
        format!(
            r#"<p class="v2-confirm-error" role="alert">{}</p>"#,
            escape_html(e)
        )
    });
    format!(
        r#"<div class="v2-confirm-dialog" role="dialog" aria-modal="true" aria-label="Trusted Capability Confirmation" data-protected-shell="true" data-challenge-id="{challenge_id}" data-v2-ext="{ext}" data-v2-capability="{cap}">
  <h4 class="v2-confirm-title">Confirm Extension Action</h4>
  <p class="v2-confirm-summary">{summary}</p>
  <dl class="v2-confirm-meta">
    <dt>Extension</dt><dd data-confirm-field="extensionId">{ext}</dd>
    <dt>Capability</dt><dd data-confirm-field="capabilityId">{cap}</dd>
    <dt>Payload SHA-256</dt><dd data-confirm-field="payloadSha256"><code>{payload_sha}</code></dd>
    <dt>Artifact SHA-256</dt><dd data-confirm-field="artifactSha256"><code>{artifact_sha}</code></dd>
    <dt>Expires</dt><dd data-confirm-field="expiresAt">{expires_at}</dd>
  </dl>
  {err_html}
  <div class="v2-confirm-actions">
    <button type="button" class="v2-btn v2-btn-primary v2-touch-44" data-v2-confirm-approve="true" data-challenge-id="{challenge_id}"{disabled_attr}>Confirm &amp; Execute</button>
    <button type="button" class="v2-btn v2-touch-44" data-v2-confirm-cancel="true" data-challenge-id="{challenge_id}"{disabled_attr}>Cancel</button>
  </div>
</div>"#
    )
}

/// Returns monotonic timestamp in milliseconds (`performance.now()` on wasm32, `0.0` on native tests).
#[must_use]
pub fn monotonic_now_ms() -> f64 {
    #[cfg(target_arch = "wasm32")]
    {
        web_sys::window()
            .and_then(|w| w.performance())
            .map(|p| p.now())
            .unwrap_or(0.0)
    }
    #[cfg(not(target_arch = "wasm32"))]
    {
        0.0
    }
}

/// Projects live per-extension and per-message capability bindings into a cloned `SurfaceV2`
/// so declarative reference surfaces render live PG15 data immediately without mutating
/// the manifest template or violating strict CSP.
#[must_use]
pub fn project_surface_with_bindings(
    surface: &SurfaceV2,
    ext_bindings: Option<&BTreeMap<String, serde_json::Value>>,
    msg_bindings: Option<&BTreeMap<String, serde_json::Value>>,
) -> SurfaceV2 {
    if ext_bindings.is_none() && msg_bindings.is_none() {
        return surface.clone();
    }
    let mut cloned = surface.clone();
    let dm = cloned.data_model.get_or_insert_with(serde_json::Map::new);
    if let Some(eb) = ext_bindings {
        for (k, v) in eb {
            dm.insert(k.clone(), v.clone());
        }
    }
    if let Some(mb) = msg_bindings {
        for (k, v) in mb {
            dm.insert(k.clone(), v.clone());
        }
    }

    let ctx_pct = dm.get("contextUsedPct").and_then(serde_json::Value::as_f64);
    let used_tokens = dm.get("usedTokens").and_then(serde_json::Value::as_u64);
    let max_tokens = dm.get("maxTokens").and_then(serde_json::Value::as_u64);
    let compacted = dm.get("compacted").and_then(serde_json::Value::as_bool);
    let compact_summary = dm
        .get("summary")
        .and_then(serde_json::Value::as_str)
        .map(str::to_owned);
    let session_cost = dm.get("sessionCostUsd").and_then(serde_json::Value::as_f64);
    let total_tokens = dm.get("totalTokens").and_then(serde_json::Value::as_u64);
    let currency = dm
        .get("currency")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("USD")
        .to_owned();
    let translated_text = dm
        .get("translatedText")
        .and_then(serde_json::Value::as_str)
        .map(str::to_owned);
    let target_lang = dm
        .get("targetLanguage")
        .and_then(serde_json::Value::as_str)
        .map(str::to_owned);
    let task_count = dm.get("taskCount").and_then(serde_json::Value::as_u64);
    let tasks_arr = dm
        .get("tasks")
        .and_then(serde_json::Value::as_array)
        .cloned();

    for node in &mut cloned.nodes {
        let props = node.props.get_or_insert_with(serde_json::Map::new);
        match node.id.as_str() {
            "usage_metric" => {
                if let Some(pct) = ctx_pct {
                    props.insert("value".to_string(), serde_json::json!(format!("{pct:.1}%")));
                }
                if let (Some(u), Some(m)) = (used_tokens, max_tokens) {
                    props.insert(
                        "unit".to_string(),
                        serde_json::json!(format!("{u}/{m} tokens")),
                    );
                }
                if compacted == Some(true) {
                    let cap = compact_summary
                        .clone()
                        .unwrap_or_else(|| "Compacted".to_string());
                    props.insert("caption".to_string(), serde_json::json!(cap));
                }
            }
            "usage_bar" => {
                if let Some(pct) = ctx_pct {
                    props.insert(
                        "value".to_string(),
                        serde_json::json!(pct.clamp(0.0, 100.0)),
                    );
                }
            }
            "cost_metric" => {
                if let Some(cost) = session_cost {
                    props.insert(
                        "value".to_string(),
                        serde_json::json!(format!("${cost:.4}")),
                    );
                }
                if let Some(tok) = total_tokens {
                    let summary = format!("{currency} ({tok} tokens)");
                    props.insert("caption".to_string(), serde_json::json!(summary.clone()));
                    props.insert("delta".to_string(), serde_json::json!(summary));
                }
            }
            "translated_callout" => {
                if let Some(ref txt) = translated_text {
                    props.insert("message".to_string(), serde_json::json!(txt));
                    if let Some(ref lang) = target_lang {
                        props.insert(
                            "title".to_string(),
                            serde_json::json!(format!("Translation ({lang})")),
                        );
                    }
                }
            }
            "task_kv" => {
                if let Some(count) = task_count {
                    let mut items = vec![serde_json::json!({
                        "key": "Tasks",
                        "value": count.to_string()
                    })];
                    if let Some(ref arr) = tasks_arr {
                        for t in arr.iter().take(3) {
                            let tid = t
                                .get("taskId")
                                .or_else(|| t.get("id"))
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or("task");
                            let status = t
                                .get("status")
                                .or_else(|| t.get("statusCode"))
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or("active");
                            items.push(serde_json::json!({
                                "key": tid,
                                "value": status
                            }));
                        }
                    }
                    props.insert("items".to_string(), serde_json::Value::Array(items));
                }
            }
            "task_bar" => {
                if let Some(count) = task_count {
                    let val = if count > 0 { 100 } else { 0 };
                    props.insert("value".to_string(), serde_json::json!(val));
                }
            }
            _ => {}
        }
    }
    cloned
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
            out.push_str(&render_surface_v2_html_for_slot(
                surf,
                &contrib.extension_id,
                &contrib.provenance_display_name,
                Some(slot_plan.slot),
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
    pub candidate_release_id: Option<String>,
    pub candidate_extension_id: Option<String>,
    pub candidate_artifact_sha256: Option<String>,
    #[serde(default)]
    pub candidate_requested_capabilities: Vec<String>,
    pub approved_release_id: Option<String>,
    pub pending_operation: Option<String>,
    pub last_status: Option<String>,
    pub last_error: Option<String>,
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
    let rel_id = escape_html(state.candidate_release_id.as_deref().unwrap_or(""));
    let pending_attr = if state.pending_operation.is_some() {
        "true"
    } else {
        "false"
    };
    let busy_disabled = if state.pending_operation.is_some() {
        " disabled"
    } else {
        ""
    };

    let mut html = format!(
        r#"<section class="v2-studio" role="region" aria-label="Customization Studio 2.0" data-pending="{pending_attr}" data-candidate-release-id="{rel_id}" data-candidate-sha="{sha}"><h3>Customization Studio 2.0</h3><div class="v2-studio-prompt" data-prompt="{prompt}"><input id="v2-studio-prompt-input" type="text" class="v2-studio-input" value="{prompt}" placeholder="Describe your UI extension or theme..." aria-label="Studio 2.0 prompt" /><button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="generate"{busy_disabled}>Generate Draft</button>"#
    );
    if let Some(base_id) = &state.base_release_id {
        let safe_base = escape_html(base_id);
        let safe_base_sha =
            escape_html(state.expected_base_artifact_sha256.as_deref().unwrap_or(""));
        html.push_str(&format!(
            r#"<button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="patch" data-base-release="{safe_base}" data-base-sha="{safe_base_sha}"{busy_disabled}>CAS Patch</button>"#
        ));
    }
    html.push_str("</div>");

    if let Some(pending) = &state.pending_operation {
        html.push_str(&format!(
            r#"<div class="v2-studio-status v2-pending" data-v2-pending="true" role="status" aria-live="polite">Pending: {}...</div>"#,
            escape_html(pending)
        ));
    } else if let Some(status) = &state.last_status {
        html.push_str(&format!(
            r#"<div class="v2-studio-status" data-v2-pending="false" role="status" aria-live="polite">{}</div>"#,
            escape_html(status)
        ));
    }
    if let Some(err) = &state.last_error {
        html.push_str(&format!(
            r#"<div class="v2-studio-error" role="alert">{}</div>"#,
            escape_html(err)
        ));
    }

    if !state.diff_lines.is_empty() {
        html.push_str(
            r#"<div class="v2-studio-diff" role="region" aria-label="Manifest Diff"><ul>"#,
        );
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
        let policy = CuiT18Policy::default();
        match policy.audit_strict_csp_html(&state.preview_html) {
            Ok(()) => {
                html.push_str(r#"<div class="v2-studio-preview">"#);
                html.push_str(&state.preview_html);
                html.push_str("</div>");
            }
            Err(violation) => {
                let safe_reason = escape_html(&format!("{violation}"));
                html.push_str(&format!(
                    r#"<div class="v2-studio-preview v2-preview-blocked" role="alert">Preview blocked by CUI-T18 strict CSP policy: {safe_reason}</div>"#
                ));
            }
        }
    }

    let disabled_attr = if has_blocked || state.pending_operation.is_some() {
        " disabled"
    } else {
        ""
    };
    let activate_disabled =
        if has_blocked || state.pending_operation.is_some() || state.candidate_release_id.is_none()
        {
            " disabled"
        } else {
            ""
        };
    if !state.candidate_requested_capabilities.is_empty() {
        let caps_joined = escape_html(&state.candidate_requested_capabilities.join(", "));
        html.push_str(&format!(
            r#"<div class="v2-studio-caps" data-v2-requested-caps="{caps_joined}">Requested capabilities: <code>{caps_joined}</code></div>"#
        ));
    }
    html.push_str(&format!(
        r#"<div class="v2-studio-actions"><button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="approve" data-release-id="{rel_id}" data-v2-approve-sha="{sha}"{disabled_attr}>Approve Digest</button><button type="button" class="v2-btn v2-touch-44" data-v2-studio-action="activate" data-release-id="{rel_id}" data-v2-approve-sha="{sha}"{activate_disabled}>Activate Release</button></div></section>"#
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
    /// Authoritative artifact SHA-256 digests keyed by `extension_id` (P1-2 / P1-3).
    #[serde(default)]
    pub release_digests_by_extension: BTreeMap<String, String>,
    /// Authoritative artifact SHA-256 digests keyed by `release_id` (P1-2 / P1-3).
    #[serde(default)]
    pub release_digests_by_release_id: BTreeMap<String, String>,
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
        let rel_attr = escape_html(inst.active_release_id.as_deref().unwrap_or(""));
        html.push_str(&format!(
            r#"<li class="v2-installed-item" data-v2-ext="{ext}" data-release-id="{rel_attr}" data-status="{status}"><span>{ext} ({kind})</span><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="toggle" data-v2-ext="{ext}" data-release-id="{rel_attr}">Toggle</button><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="quarantine" data-v2-ext="{ext}" data-release-id="{rel_attr}">Quarantine</button><button type="button" class="v2-btn v2-touch-44" data-v2-mgr-action="revoke" data-v2-ext="{ext}" data-release-id="{rel_attr}">Revoke</button></li>"#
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
    pub host_mutations: Vec<WebHostMutation>,
    pub viewport_width_px: u32,
    pub device_id: String,
    /// Pending Trusted Shell capability confirmation challenge (R11-01).
    pub pending_confirmation: Option<PendingCapabilityConfirmation>,
    /// Isolated per-extension data bindings populated by server capability results (R11-02).
    pub extension_data_models: BTreeMap<String, BTreeMap<String, serde_json::Value>>,
    /// Isolated per-(extension_id, MessageExtensionScopeKey) bindings for message slots (R11-03).
    pub message_scoped_bindings:
        BTreeMap<(String, MessageExtensionScopeKey), BTreeMap<String, serde_json::Value>>,
    /// Live per-extension watchdog enforcing isolation vs global Safe Mode (R11-04).
    pub watchdog: ExtensionWatchdog,
    /// Throttled telemetry sampler gating live render duration checks (R11-04).
    pub telemetry_sampler: WatchdogTelemetrySampler,
    /// Last executed local UI effect (e.g. composer insert / navigation) for verification (R11-02).
    pub last_local_ui_effect: Option<LocalUiActionEffect>,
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
            host_mutations: Vec::new(),
            viewport_width_px: 1280,
            device_id: "web-browser-default".to_string(),
            pending_confirmation: None,
            extension_data_models: BTreeMap::new(),
            message_scoped_bindings: BTreeMap::new(),
            watchdog: ExtensionWatchdog::new(
                ExtensionQuota::default(),
                GlobalWatchdogBudget::default(),
            ),
            telemetry_sampler: WatchdogTelemetrySampler::default(),
            last_local_ui_effect: None,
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

    /// Checks whether a host mutation target is protected (always immutable).
    fn is_protected_host_target(target_id: &str) -> bool {
        let lower = target_id.to_ascii_lowercase();
        lower.starts_with("protected.")
            || lower.starts_with("trusted_shell.")
            || lower.contains("emergency_stop")
            || lower.contains("approval")
    }

    /// Resolves the installed artifact SHA-256 digest for a specific extension/release (P1-2 / P1-3).
    /// Never falls back to an unrelated Studio draft digest.
    #[must_use]
    pub fn resolve_extension_artifact_sha256(
        &self,
        extension_id: &str,
        release_id: Option<&str>,
    ) -> Option<String> {
        if let Some(rid) = release_id
            && !rid.is_empty()
            && let Some(sha) = self.manager.release_digests_by_release_id.get(rid)
            && !sha.is_empty()
        {
            return Some(sha.clone());
        }
        if let Some(inst) = self
            .manager
            .installations
            .iter()
            .find(|i| i.extension_id == extension_id)
            && let Some(active_rid) = inst.active_release_id.as_deref()
            && let Some(sha) = self.manager.release_digests_by_release_id.get(active_rid)
            && !sha.is_empty()
        {
            return Some(sha.clone());
        }
        if let Some(sha) = self.manager.release_digests_by_extension.get(extension_id)
            && !sha.is_empty()
        {
            return Some(sha.clone());
        }
        if let Some(cand) = self.candidates.iter().find(|c| {
            c.manifest.extension_id == extension_id
                || release_id.is_some_and(|rid| c.release_id == rid)
        }) && !cand.artifact_sha256.is_empty()
        {
            return Some(cand.artifact_sha256.clone());
        }
        None
    }

    /// Renders a single stable slot for placement at its real product UI anchor (R10-05 + Reviewer B P1-5).
    /// Applies non-protected `host_mutations` (`append`, `insert`, `move`, `hide`, `replace`) targeting this slot
    /// while skipping any protected target IDs.
    #[must_use]
    pub fn render_slot_for_anchor(&self, slot: SlotId) -> String {
        let slot_name = escape_html(slot.as_str());
        if self.safe_mode.safe_mode_active {
            return format!(
                r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="true" data-safe-mode="true" role="region" aria-label="Slot {slot_name}"></section>"#
            );
        }

        let slot_mutations: Vec<&WebHostMutation> = self
            .host_mutations
            .iter()
            .filter(|m| {
                !Self::is_protected_host_target(&m.target_id)
                    && (m.target_id == slot.as_str()
                        || m.target_id.starts_with(&format!("{}.", slot.as_str())))
            })
            .collect();

        if let Some(last_mut) = slot_mutations.last() {
            if last_mut.op == WebHostMutationOp::Hide {
                return format!(
                    r#"<section class="v2-slot" data-slot="{slot_name}" data-host-mutated="hide" hidden role="region" aria-label="Slot {slot_name}"></section>"#
                );
            }
            if last_mut.op == WebHostMutationOp::Replace {
                let ext = escape_html(&last_mut.extension_id);
                let label = escape_html(
                    last_mut
                        .payload_label
                        .as_deref()
                        .unwrap_or("Replaced slot content"),
                );
                return format!(
                    r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="false" data-host-mutated="replace" role="region" aria-label="Slot {slot_name}"><div class="v2-host-mutation" data-v2-ext="{ext}" data-host-op="replace"><span class="v2-provenance-badge">[Extension: {ext}]</span><span>{label}</span></div></section>"#
                );
            }
        }

        let mut plan_owned = self.composition_plan.clone();
        // Apply `Move` mutations by prioritizing the moved extension's contribution first in the slot plan
        if let Some(slot_plan) = plan_owned.slot_plans.get_mut(&slot) {
            for m in &slot_mutations {
                if m.op == WebHostMutationOp::Move
                    && let Some(pos) = slot_plan
                        .visible
                        .iter()
                        .position(|c| c.extension_id == m.extension_id)
                {
                    let moved = slot_plan.visible.remove(pos);
                    slot_plan.visible.insert(0, moved);
                }
            }
        }

        let base_html = self.render_slot_with_bindings_and_watchdog(slot, &plan_owned, None);
        if slot_mutations.is_empty() {
            return base_html;
        }

        let mut inserts = String::new();
        let mut appends = String::new();
        let mut has_move = false;
        for m in &slot_mutations {
            let ext = escape_html(&m.extension_id);
            let label = escape_html(m.payload_label.as_deref().unwrap_or(&m.target_id));
            match m.op {
                WebHostMutationOp::Insert => {
                    inserts.push_str(&format!(
                        r#"<div class="v2-host-mutation" data-v2-ext="{ext}" data-host-op="insert"><span class="v2-provenance-badge">[Extension: {ext}]</span><span>{label}</span></div>"#
                    ));
                }
                WebHostMutationOp::Append => {
                    appends.push_str(&format!(
                        r#"<div class="v2-host-mutation" data-v2-ext="{ext}" data-host-op="append"><span class="v2-provenance-badge">[Extension: {ext}]</span><span>{label}</span></div>"#
                    ));
                }
                WebHostMutationOp::Move => {
                    has_move = true;
                }
                WebHostMutationOp::Hide | WebHostMutationOp::Replace => {}
            }
        }

        let mut out = base_html;
        if has_move {
            out = out.replacen(
                r#"class="v2-slot""#,
                r#"class="v2-slot" data-host-mutated="move""#,
                1,
            );
        }
        if !inserts.is_empty()
            && let Some(open_end) = out.find('>')
        {
            out.insert_str(open_end + 1, &inserts);
        }
        if !appends.is_empty()
            && let Some(close_pos) = out.rfind("</section>")
        {
            out.insert_str(close_pos, &appends);
        }
        out
    }

    pub fn set_viewport_width_px(&mut self, width_px: u32) {
        self.viewport_width_px = width_px.max(320);
    }

    #[must_use]
    pub fn is_narrow_viewport(&self) -> bool {
        self.viewport_width_px < 900
    }

    /// Applies a non-protected host mutation; strictly rejects `protected.*` and `trusted_shell.*`.
    pub fn apply_host_mutation(&mut self, mutation: WebHostMutation) -> Result<(), String> {
        if Self::is_protected_host_target(&mutation.target_id) {
            return Err(format!(
                "Protected host target '{}' cannot be mutated by extensions",
                mutation.target_id
            ));
        }
        self.host_mutations.push(mutation);
        Ok(())
    }

    /// Restores standard host UI by clearing all applied host mutations.
    pub fn restore_standard_host_mutations(&mut self) {
        self.host_mutations.clear();
    }

    /// Renders a single slot using live per-extension bindings (and optional message-scoped bindings)
    /// while skipping any extension currently quarantined by the live watchdog (R11-02 / R11-03 / R11-04).
    fn render_slot_with_bindings_and_watchdog(
        &self,
        slot: SlotId,
        plan: &CompositionPlan,
        msg_ctx: Option<(&MessageExtensionScopeKey, &str)>,
    ) -> String {
        let mut surfaces_by_key: HashMap<(&str, &str), &SurfaceV2> = HashMap::new();
        for cand in &self.candidates {
            for surf in &cand.manifest.surfaces {
                surfaces_by_key.insert(
                    (
                        cand.manifest.extension_id.as_str(),
                        surf.surface_id.as_str(),
                    ),
                    surf,
                );
            }
        }
        let Some(slot_plan) = plan.slot_plans.get(&slot) else {
            let slot_name = escape_html(slot.as_str());
            return format!(
                r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="true" role="region" aria-label="Slot {slot_name}"></section>"#
            );
        };
        let slot_name = escape_html(slot_plan.slot.as_str());
        let std_flag = if slot_plan.using_standard_ui {
            "true"
        } else {
            "false"
        };
        let mut out = format!(
            r#"<section class="v2-slot" data-slot="{slot_name}" data-standard-ui="{std_flag}" role="region" aria-label="Slot {slot_name}">"#
        );
        for contrib in &slot_plan.visible {
            let ext_id = contrib.extension_id.as_str();
            let safe_ext = escape_html(ext_id);
            let safe_prov = escape_html(&contrib.provenance_display_name);
            if self.watchdog.is_extension_quarantined(ext_id) {
                out.push_str(&format!(
                    r#"<div class="v2-quarantined-badge" data-v2-ext="{safe_ext}" data-watchdog-state="quarantined" role="status"><span>[Quarantined: {safe_prov}]</span><button type="button" class="v2-btn v2-touch-44" data-v2-watchdog-recover="{safe_ext}">Re-enable</button></div>"#
                ));
                continue;
            }
            if let Some(surf_id) = &contrib.surface_id
                && let Some(surf) = surfaces_by_key.get(&(ext_id, surf_id.as_str()))
            {
                let ext_bindings = self.extension_data_models.get(ext_id);
                let msg_bindings = msg_ctx.and_then(|(scope_key, _)| {
                    self.message_scoped_bindings
                        .get(&(ext_id.to_string(), scope_key.clone()))
                });
                let projected = project_surface_with_bindings(surf, ext_bindings, msg_bindings);
                let rendered = render_surface_v2_html_for_slot(
                    &projected,
                    ext_id,
                    &contrib.provenance_display_name,
                    Some(slot_plan.slot),
                );
                if let Some((scope_key, role)) = msg_ctx {
                    let safe_mid = escape_html(&scope_key.message_id);
                    let safe_role = escape_html(role);
                    let safe_scope = escape_html(&scope_key.canonical_id());
                    out.push_str(&format!(
                        r#"<div class="v2-msg-ext-item" data-v2-ext="{safe_ext}" data-v2-message-id="{safe_mid}" data-v2-message-role="{safe_role}" data-v2-scope-key="{safe_scope}">{rendered}</div>"#
                    ));
                } else {
                    out.push_str(&rendered);
                }
            } else {
                out.push_str(&format!(
                    r#"<div class="v2-contrib-placeholder" data-v2-ext="{safe_ext}">[Extension: {safe_prov}]</div>"#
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
        out
    }

    /// Renders a per-message contextual extension slot (`chat.message.actions` or `chat.message.footer`)
    /// strictly scoped to `MessageExtensionScopeKey` so multiple messages never cross-talk (R11-03).
    #[must_use]
    pub fn render_message_slot_html(
        &self,
        slot: SlotId,
        session_epoch: u64,
        chat_id: &str,
        message_id: &str,
        message_role: &str,
    ) -> String {
        if self.safe_mode.safe_mode_active {
            return String::new();
        }
        let Some(slot_plan) = self.composition_plan.slot_plans.get(&slot) else {
            return String::new();
        };
        if slot_plan.visible.is_empty() {
            return String::new();
        }
        let scope_key = MessageExtensionScopeKey::new(session_epoch, chat_id, message_id);
        let safe_slot = escape_html(slot.as_str());
        let safe_mid = escape_html(message_id);
        let safe_role = escape_html(message_role);
        let safe_scope = escape_html(&scope_key.canonical_id());
        let inner = self.render_slot_with_bindings_and_watchdog(
            slot,
            &self.composition_plan,
            Some((&scope_key, message_role)),
        );
        format!(
            r#"<div class="v2-msg-slot" data-msg-slot="{safe_slot}" data-v2-message-id="{safe_mid}" data-v2-message-role="{safe_role}" data-v2-scope-key="{safe_scope}">{inner}</div>"#
        )
    }

    /// Renders a slot at its product anchor while recording live per-extension render duration
    /// into `WatchdogTelemetrySampler` + `ExtensionWatchdog::record_sample_with_flags` (R11-04).
    pub fn render_slot_for_anchor_instrumented(
        &mut self,
        slot: SlotId,
        now_ms: u64,
        flags: TelemetryContextFlags,
    ) -> String {
        if self.safe_mode.safe_mode_active {
            return self.render_slot_for_anchor(slot);
        }
        let visible_exts: Vec<(String, usize)> = self
            .composition_plan
            .slot_plans
            .get(&slot)
            .map(|sp| {
                sp.visible
                    .iter()
                    .filter(|c| !self.watchdog.is_extension_quarantined(&c.extension_id))
                    .map(|c| {
                        let nodes = self
                            .candidates
                            .iter()
                            .find(|cand| cand.manifest.extension_id == c.extension_id)
                            .map_or(1, |cand| {
                                cand.manifest
                                    .surfaces
                                    .iter()
                                    .map(|s| s.nodes.len())
                                    .sum::<usize>()
                                    .max(1)
                            });
                        (c.extension_id.clone(), nodes)
                    })
                    .collect()
            })
            .unwrap_or_default();

        let t0 = monotonic_now_ms();
        let html = self.render_slot_for_anchor(slot);
        let elapsed_ms = (monotonic_now_ms() - t0).max(0.0);

        if !visible_exts.is_empty() {
            let per_ext_ms = elapsed_ms / (visible_exts.len() as f64);
            for (ext_id, nodes) in visible_exts {
                let _ = self.record_extension_render_sample(
                    &ext_id, now_ms, per_ext_ms, nodes, nodes, flags,
                );
            }
        }
        html
    }

    /// Records a live render telemetry sample for `ext_id`, respecting `TelemetryContextFlags`
    /// so background tabs, low-power mode, or OS stalls never falsely blame an extension (R11-04).
    pub fn record_extension_render_sample(
        &mut self,
        ext_id: &str,
        now_ms: u64,
        render_ms: f64,
        nodes: usize,
        expr_ops: usize,
        flags: TelemetryContextFlags,
    ) -> TelemetrySampleOutcome {
        let sample = ExtensionUsageSample {
            nodes,
            expr_ops,
            render_ms,
            events_per_sec: 1,
            crashed: false,
            is_foreground: !flags.is_background,
        };
        let outcome =
            self.telemetry_sampler
                .record_if_due(&mut self.watchdog, ext_id, now_ms, sample, flags);
        let _ = self.watchdog.evaluate_global_cascade(
            DEFAULT_GLOBAL_CASCADE_QUARANTINE_THRESHOLD,
            self.safe_mode.consecutive_failures,
        );
        if self.watchdog.is_global_safe_mode() {
            self.safe_mode.safe_mode_active = true;
            self.safe_mode.reason =
                Some("Global Safe Mode triggered by multi-extension watchdog cascade".to_string());
        }
        outcome
    }

    /// Explicitly recovers a single quarantined extension without touching other extensions (R11-04).
    pub fn recover_quarantined_extension(&mut self, ext_id: &str) -> bool {
        self.telemetry_sampler.reset_extension(ext_id);
        self.watchdog.recover_extension(ext_id)
    }

    /// Stores a server-issued 409 confirmation challenge to open the Trusted Shell modal (R11-01).
    pub fn set_pending_confirmation(
        &mut self,
        challenge: CapabilityConfirmChallenge,
        payload: serde_json::Value,
        session_epoch: u64,
        message_scope: Option<MessageExtensionScopeKey>,
    ) {
        self.studio.pending_operation = None;
        self.pending_confirmation = Some(PendingCapabilityConfirmation {
            challenge,
            payload,
            session_epoch,
            message_scope,
            in_flight: false,
            error: None,
        });
    }

    /// Dismisses the Trusted Shell confirmation modal without executing (R11-01).
    pub fn cancel_pending_confirmation(&mut self) {
        self.pending_confirmation = None;
        self.studio.pending_operation = None;
    }

    /// Renders the Trusted Shell confirmation modal HTML (empty when no challenge is pending).
    #[must_use]
    pub fn render_confirm_modal_html(&self) -> String {
        render_trusted_confirm_modal_html(self.pending_confirmation.as_ref())
    }

    /// Looks up a declarative `UiActionV2` by `action_id` or `capability` within `extension_id`.
    #[must_use]
    pub fn find_action_def(
        &self,
        extension_id: &str,
        action_or_cap_id: &str,
    ) -> Option<&UiActionV2> {
        let cand = self
            .candidates
            .iter()
            .find(|c| c.manifest.extension_id == extension_id)?;
        for surf in &cand.manifest.surfaces {
            if let Some(act) = surf.actions.iter().find(|a| {
                a.id == action_or_cap_id || a.capability.as_deref() == Some(action_or_cap_id)
            }) {
                return Some(act);
            }
        }
        None
    }

    /// Resolves a clicked declarative action or read-only capability into a typed local UI effect
    /// or typed server capability payload (never a blind `{}`) via `client_core::resolve_capability_execution_target` (R11-02).
    pub fn resolve_action_for_extension(
        &self,
        extension_id: &str,
        action_or_cap_id: &str,
        ctx: &UiActionExecutionContext,
    ) -> Result<CapabilityExecutionTarget, String> {
        let action_def = self.find_action_def(extension_id, action_or_cap_id);
        let capability_id = action_def
            .and_then(|a| a.capability.as_deref())
            .unwrap_or(action_or_cap_id);
        let mut norm_ctx = ctx.clone();
        // Backend validates `usage.summary.read` window against ("day", "week", "month").
        if capability_id == "usage.summary.read" {
            let valid = norm_ctx
                .form_inputs
                .get("window")
                .and_then(serde_json::Value::as_str)
                .is_some_and(|w| matches!(w, "day" | "week" | "month"));
            if !valid {
                norm_ctx
                    .form_inputs
                    .insert("window".to_string(), serde_json::json!("day"));
            }
        }
        resolve_capability_execution_target(capability_id, action_def, &norm_ctx)
    }

    /// Reflects a 2xx server capability result into ONLY the invoking extension's permitted
    /// data bindings (or per-message `MessageExtensionScopeKey` bindings for `chat.message.translate`) (R11-02 / R11-03).
    pub fn apply_capability_result(
        &mut self,
        extension_id: &str,
        capability_id: &str,
        result_val: &serde_json::Value,
        scope_key: Option<&MessageExtensionScopeKey>,
    ) -> Result<Vec<String>, String> {
        let mut normalized = result_val.clone();
        if let Some(obj) = normalized.as_object_mut() {
            if !obj.contains_key("contextUsedPct")
                && let Some(v) = obj
                    .get("utilizationPct")
                    .or_else(|| obj.get("usagePercent"))
                    .cloned()
            {
                obj.insert("contextUsedPct".to_string(), v);
            }
            if !obj.contains_key("totalTokens")
                && let Some(v) = obj.get("runTokensUsed").cloned()
            {
                obj.insert("totalTokens".to_string(), v);
            }
        }

        let ext_model = self
            .extension_data_models
            .entry(extension_id.to_string())
            .or_default();
        let mut temp_msg_map: BTreeMap<
            MessageExtensionScopeKey,
            BTreeMap<String, serde_json::Value>,
        > = BTreeMap::new();
        if let Some(sk) = scope_key
            && let Some(existing) = self
                .message_scoped_bindings
                .get(&(extension_id.to_string(), sk.clone()))
        {
            temp_msg_map.insert(sk.clone(), existing.clone());
        }

        let updated = apply_capability_result_to_bindings(
            extension_id,
            capability_id,
            &normalized,
            ext_model,
            &mut temp_msg_map,
            scope_key,
        )?;

        for (sk, bindings) in temp_msg_map {
            self.message_scoped_bindings
                .insert((extension_id.to_string(), sk), bindings);
        }

        self.studio.pending_operation = None;
        self.studio.last_error = None;
        self.studio.last_status = Some(format!(
            "Capability {capability_id} updated {} ({} bindings)",
            extension_id,
            updated.len()
        ));
        Ok(updated)
    }

    /// Prunes stale per-message extension bindings when session epoch changes, chat switches,
    /// or messages are deleted (R11-03).
    pub fn prune_stale_message_bindings(
        &mut self,
        active_session_epoch: u64,
        active_chat_id: Option<&str>,
        valid_message_ids: &[&str],
    ) {
        self.message_scoped_bindings.retain(|(_, key), _| {
            if key.session_epoch != active_session_epoch {
                return false;
            }
            if let Some(cid) = active_chat_id
                && key.chat_id != cid
            {
                return false;
            }
            valid_message_ids.contains(&key.message_id.as_str())
        });
    }

    /// Marks an authoritative server request as in-flight (never claims success before 2xx).
    pub fn begin_pending(&mut self, op_label: &str) {
        self.studio.pending_operation = Some(op_label.to_string());
        self.studio.last_error = None;
    }

    /// Records a server failure and clears the pending flag without mutating authoritative state.
    pub fn fail_pending(&mut self, err: &str) {
        self.studio.pending_operation = None;
        self.studio.last_error = Some(err.to_string());
    }

    /// Reconciles `GET /v1/ui/v2/state` JSON payload into authoritative local state.
    pub fn reconcile_v2_state_json(&mut self, val: &serde_json::Value) -> Result<(), String> {
        self.studio.pending_operation = None;
        self.studio.last_error = None;
        if let Some(head_val) = val.get("head")
            && !head_val.is_null()
            && let Ok(head) = serde_json::from_value::<WorkspaceConfigHeadDto>(head_val.clone())
        {
            self.manager.head = Some(head);
        } else if val.get("configRevision").is_some()
            && let Ok(head) = serde_json::from_value::<WorkspaceConfigHeadDto>(val.clone())
        {
            self.manager.head = Some(head);
        }
        if let Some(inst_val) = val.get("installations")
            && let Ok(insts) =
                serde_json::from_value::<Vec<ExtensionInstallationDto>>(inst_val.clone())
        {
            self.manager.installations = insts;
        }
        if let Some(inst_arr) = val.get("installations").and_then(|v| v.as_array()) {
            for inst_v in inst_arr {
                let ext_id = inst_v
                    .get("extensionId")
                    .or_else(|| inst_v.get("extension_id"))
                    .and_then(|v| v.as_str());
                let rel_id = inst_v
                    .get("activeReleaseId")
                    .or_else(|| inst_v.get("active_release_id"))
                    .and_then(|v| v.as_str());
                let sha = inst_v
                    .get("artifactSha256")
                    .or_else(|| inst_v.get("activeArtifactSha256"))
                    .or_else(|| inst_v.get("artifact_sha256"))
                    .and_then(|v| v.as_str());
                if let Some(sha) = sha
                    && !sha.is_empty()
                {
                    if let Some(eid) = ext_id {
                        self.manager
                            .release_digests_by_extension
                            .insert(eid.to_string(), sha.to_string());
                    }
                    if let Some(rid) = rel_id {
                        self.manager
                            .release_digests_by_release_id
                            .insert(rid.to_string(), sha.to_string());
                    }
                }
            }
        }
        if let Some(snap_val) = val.get("activeSnapshot") {
            if let Some(sha) = snap_val
                .get("snapshotSha256")
                .or_else(|| snap_val.get("snapshot_sha256"))
                .and_then(|v| v.as_str())
            {
                self.manager.applied_snapshot_sha256 = Some(sha.to_string());
            }
            if let Some(active_rels) = snap_val
                .get("activeReleases")
                .or_else(|| snap_val.get("active_releases"))
                .and_then(|v| v.as_array())
            {
                for rel_v in active_rels {
                    let ext_id = rel_v
                        .get("extensionId")
                        .or_else(|| rel_v.get("extension_id"))
                        .and_then(|v| v.as_str());
                    let rel_id = rel_v
                        .get("releaseId")
                        .or_else(|| rel_v.get("id"))
                        .or_else(|| rel_v.get("release_id"))
                        .and_then(|v| v.as_str());
                    let sha = rel_v
                        .get("artifactSha256")
                        .or_else(|| rel_v.get("artifact_sha256"))
                        .and_then(|v| v.as_str());
                    if let Some(sha) = sha
                        && !sha.is_empty()
                    {
                        if let Some(eid) = ext_id {
                            self.manager
                                .release_digests_by_extension
                                .insert(eid.to_string(), sha.to_string());
                        }
                        if let Some(rid) = rel_id {
                            self.manager
                                .release_digests_by_release_id
                                .insert(rid.to_string(), sha.to_string());
                        }
                    }
                }
            }
        }
        if let Some(mp_val) = val.get("marketplacePackages")
            && let Ok(pkgs) = serde_json::from_value::<Vec<MarketplacePackageV2Dto>>(mp_val.clone())
        {
            self.manager.marketplace_packages = pkgs;
        }

        // Reconstruct active declarative candidates from activeSnapshot or installation manifests if present
        let mut next_candidates: Vec<ExtensionCandidate> = Vec::new();
        if let Some(manifests) = val
            .get("activeSnapshot")
            .and_then(|s| s.get("manifests"))
            .and_then(|m| m.as_array())
        {
            for m_val in manifests {
                if let Ok(manifest) = serde_json::from_value::<
                    client_transport::client_ui_model::ManifestV2,
                >(m_val.clone())
                {
                    let ext_id = manifest.extension_id.clone();
                    let inst_opt = self
                        .manager
                        .installations
                        .iter()
                        .find(|i| i.extension_id == ext_id);
                    let enabled = inst_opt.is_none_or(|i| i.enabled && !i.quarantined);
                    let rel_id = inst_opt
                        .and_then(|i| i.active_release_id.clone())
                        .unwrap_or_else(|| format!("rel-{ext_id}"));
                    let sha = self
                        .manager
                        .release_digests_by_release_id
                        .get(&rel_id)
                        .or_else(|| self.manager.release_digests_by_extension.get(&ext_id))
                        .cloned()
                        .unwrap_or_else(|| {
                            client_transport::sha256_hex(m_val.to_string().as_bytes())
                        });
                    self.manager
                        .release_digests_by_extension
                        .entry(ext_id.clone())
                        .or_insert_with(|| sha.clone());
                    self.manager
                        .release_digests_by_release_id
                        .entry(rel_id.clone())
                        .or_insert_with(|| sha.clone());
                    next_candidates.push(ExtensionCandidate::from_manifest(
                        rel_id, sha, manifest, enabled,
                    ));
                }
            }
        }
        // Hydrate any installed built-in reference extensions not already present in activeSnapshot.manifests
        let ref_cands = all_reference_extension_candidates();
        for inst in &self.manager.installations {
            if next_candidates
                .iter()
                .any(|c| c.manifest.extension_id == inst.extension_id)
            {
                continue;
            }
            if let Some(ref_cand) = ref_cands
                .iter()
                .find(|rc| rc.manifest.extension_id == inst.extension_id)
            {
                let rel_id = inst
                    .active_release_id
                    .clone()
                    .unwrap_or_else(|| ref_cand.release_id.clone());
                let sha = self
                    .resolve_extension_artifact_sha256(&inst.extension_id, Some(&rel_id))
                    .unwrap_or_else(|| ref_cand.artifact_sha256.clone());
                next_candidates.push(ExtensionCandidate::from_manifest(
                    rel_id,
                    sha,
                    ref_cand.manifest.clone(),
                    inst.enabled && !inst.quarantined,
                ));
            }
        }

        if !next_candidates.is_empty() {
            self.candidates = next_candidates;
        } else {
            // Sync enabled/quarantined flags onto existing candidates
            for cand in &mut self.candidates {
                if let Some(inst) = self
                    .manager
                    .installations
                    .iter()
                    .find(|i| i.extension_id == cand.manifest.extension_id)
                {
                    cand.enabled = inst.enabled && !inst.quarantined;
                }
            }
        }
        let ctx = CompositionContext {
            platform: "web".to_string(),
            ..Default::default()
        };
        self.composition_plan = CompatibilityEngine::compose(&self.candidates, &ctx);
        let rev = self.manager.head.as_ref().map_or(0, |h| h.config_revision);
        let epoch = self.manager.head.as_ref().map_or(0, |h| h.revocation_epoch);
        self.studio.last_status = Some(format!(
            "Synced server state (rev={rev}, epoch={epoch}, installations={})",
            self.manager.installations.len()
        ));
        Ok(())
    }

    /// Reconciles `POST /v1/ui/v2/studio/generate` or `studio/patch` response into Studio state.
    pub fn reconcile_v2_generate_json(
        &mut self,
        val: &serde_json::Value,
        is_patch: bool,
    ) -> Result<String, String> {
        self.studio.pending_operation = None;
        self.studio.last_error = None;
        let rel = val.get("release").unwrap_or(val);
        let rel_id = rel
            .get("releaseId")
            .or_else(|| rel.get("id"))
            .or_else(|| rel.get("release_id"))
            .and_then(|v| v.as_str())
            .ok_or_else(|| "server response missing releaseId".to_string())?
            .to_string();
        let sha = rel
            .get("artifactSha256")
            .or_else(|| rel.get("artifact_sha256"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let ext_id = rel
            .get("extensionId")
            .or_else(|| rel.get("extension_id"))
            .and_then(|v| v.as_str())
            .map(str::to_string);
        self.studio.candidate_release_id = Some(rel_id.clone());
        self.studio.base_release_id = Some(rel_id.clone());
        if !sha.is_empty() {
            self.studio.candidate_artifact_sha256 = Some(sha.clone());
            self.studio.expected_base_artifact_sha256 = Some(sha.clone());
            self.manager
                .release_digests_by_release_id
                .insert(rel_id.clone(), sha.clone());
            if let Some(eid) = &ext_id {
                self.manager
                    .release_digests_by_extension
                    .insert(eid.clone(), sha.clone());
            }
        }
        if ext_id.is_some() {
            self.studio.candidate_extension_id = ext_id;
        }
        self.studio.candidate_requested_capabilities = rel
            .get("permissions")
            .or_else(|| rel.get("requestedCapabilities"))
            .or_else(|| rel.get("manifest").and_then(|m| m.get("capabilities")))
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        self.studio.approved_release_id = None;
        let verb = if is_patch { "Patched" } else { "Generated" };
        self.studio.diff_lines.push(format!(
            "{} release {rel_id} (sha256: {})",
            if is_patch { "~" } else { "+" },
            &sha[..sha.len().min(12)]
        ));
        self.studio.last_status = Some(format!("{verb} draft release {rel_id}"));
        Ok(rel_id)
    }

    /// Reconciles `POST /v1/ui/v2/releases/{id}/approve` response into Studio state.
    pub fn reconcile_v2_approve_json(&mut self, val: &serde_json::Value) -> Result<String, String> {
        self.studio.pending_operation = None;
        self.studio.last_error = None;
        let rel = val.get("release").unwrap_or(val);
        let rel_id = rel
            .get("releaseId")
            .or_else(|| rel.get("id"))
            .or_else(|| rel.get("release_id"))
            .and_then(|v| v.as_str())
            .map(str::to_string)
            .or_else(|| self.studio.candidate_release_id.clone())
            .unwrap_or_default();
        self.studio.approved_release_id = Some(rel_id.clone());
        self.studio.last_status = Some(format!("Approved release {rel_id}"));
        Ok(rel_id)
    }

    /// Reconciles mutation responses (`activate`, `disable`, `quarantine`, `revoke`, `promote-lkg`, `rollback`, `sync`).
    pub fn reconcile_v2_mutation_json(
        &mut self,
        op: &str,
        val: &serde_json::Value,
    ) -> Result<String, String> {
        self.studio.pending_operation = None;
        self.studio.last_error = None;
        if let Some(head_val) = val.get("head")
            && let Ok(head) = serde_json::from_value::<WorkspaceConfigHeadDto>(head_val.clone())
        {
            self.manager.head = Some(head);
        } else if let Some(rev) = val
            .get("configRevision")
            .or_else(|| val.get("config_revision"))
            .and_then(|v| v.as_u64())
            && let Some(head) = self.manager.head.as_mut()
        {
            head.config_revision = rev;
        }
        if let Some(snap_sha) = val
            .get("snapshotSha256")
            .or_else(|| val.get("snapshot_sha256"))
            .and_then(|v| v.as_str())
        {
            self.manager.applied_snapshot_sha256 = Some(snap_sha.to_string());
        }
        self.studio.last_status = Some(format!("Completed {op}"));
        Ok(format!("{op}:ok"))
    }

    /// Renders the complete Platform 2.0 control panel (Studio 2.0, Extension Manager,
    /// and Safe Mode / Extension Bisect UI) under strict CSP.
    #[must_use]
    pub fn render_full_panel_html(&self) -> String {
        format!(
            r#"<div id="v8-customization-v2-panel" class="v2-control-panel">{}{}{}</div>"#,
            render_studio_v2_html(&self.studio),
            render_extension_manager_html(&self.manager),
            render_safe_mode_bisect_html(&self.safe_mode),
        )
    }

    /// Dispatches `data-v2-studio-action` (`generate`, `patch`, `approve`).
    pub fn handle_studio_action(
        &mut self,
        action: &str,
        prompt: Option<&str>,
        approve_sha: Option<&str>,
    ) -> Result<String, String> {
        match action {
            "generate" => {
                if let Some(p) = prompt {
                    self.studio.prompt = p.to_string();
                }
                if self.studio.prompt.trim().is_empty() {
                    return Err("prompt is required for Studio 2.0 generate".to_string());
                }
                let sha = client_transport::sha256_hex(self.studio.prompt.as_bytes());
                self.studio.candidate_artifact_sha256 = Some(sha.clone());
                self.studio.diff_lines = vec![format!("+ prompt: {}", self.studio.prompt)];
                Ok(format!("generated:{sha}"))
            }
            "patch" => {
                let base_id = self
                    .studio
                    .base_release_id
                    .clone()
                    .ok_or_else(|| "baseReleaseId is required for CAS patch".to_string())?;
                let base_sha = self
                    .studio
                    .expected_base_artifact_sha256
                    .clone()
                    .ok_or_else(|| {
                        "expectedBaseArtifactSha256 is required for CAS patch".to_string()
                    })?;
                if let Some(p) = prompt {
                    self.studio.prompt = p.to_string();
                }
                let new_sha = client_transport::sha256_hex(
                    format!("{base_id}:{base_sha}:{}", self.studio.prompt).as_bytes(),
                );
                self.studio.candidate_artifact_sha256 = Some(new_sha.clone());
                self.studio
                    .diff_lines
                    .push(format!("~ patch({base_id}): {}", self.studio.prompt));
                Ok(format!("patched:{new_sha}"))
            }
            "approve" => {
                let has_blocked = self
                    .studio
                    .diagnostics
                    .iter()
                    .any(|d| d.severity == DiagnosticSeverity::Blocked);
                if has_blocked {
                    return Err(
                        "cannot approve draft with Blocked compatibility diagnostics".to_string(),
                    );
                }
                let expected = approve_sha
                    .map(str::to_string)
                    .or_else(|| self.studio.candidate_artifact_sha256.clone())
                    .ok_or_else(|| "candidate artifact digest missing".to_string())?;
                if self.studio.candidate_artifact_sha256.as_deref() != Some(expected.as_str()) {
                    return Err("artifact digest mismatch".to_string());
                }
                Ok(format!("approved:{expected}"))
            }
            "activate" => {
                let has_blocked = self
                    .studio
                    .diagnostics
                    .iter()
                    .any(|d| d.severity == DiagnosticSeverity::Blocked);
                if has_blocked {
                    return Err(
                        "cannot activate draft with Blocked compatibility diagnostics".to_string(),
                    );
                }
                let expected = approve_sha
                    .map(str::to_string)
                    .or_else(|| self.studio.candidate_artifact_sha256.clone())
                    .ok_or_else(|| "candidate artifact digest missing".to_string())?;
                Ok(format!("activated:{expected}"))
            }
            other => Err(format!("unsupported studio v2 action: {other}")),
        }
    }

    /// Dispatches `data-v2-mgr-action` (`enable`, `disable`, `toggle`, `revoke`, `promote-lkg`, `rollback`, `sync`, `install-pkg` / `install_marketplace`).
    pub fn handle_manager_action(
        &mut self,
        action: &str,
        ext_id: Option<&str>,
    ) -> Result<String, String> {
        match action {
            "enable" | "disable" | "toggle" | "quarantine" | "revoke" => {
                let id = ext_id.ok_or_else(|| "extension_id required".to_string())?;
                let mut found = false;
                let mut next_enabled = action == "enable";
                if action == "toggle" {
                    if let Some(c) = self
                        .candidates
                        .iter()
                        .find(|c| c.manifest.extension_id == id)
                    {
                        next_enabled = !c.enabled;
                        found = true;
                    } else if let Some(inst) = self
                        .manager
                        .installations
                        .iter()
                        .find(|i| i.extension_id == id)
                    {
                        next_enabled = !inst.enabled;
                        found = true;
                    }
                } else if action == "revoke" || action == "quarantine" {
                    next_enabled = false;
                }
                for c in &mut self.candidates {
                    if c.manifest.extension_id == id {
                        c.enabled = next_enabled;
                        found = true;
                    }
                }
                for inst in &mut self.manager.installations {
                    if inst.extension_id == id {
                        inst.enabled = next_enabled;
                        if action == "revoke" || action == "quarantine" {
                            inst.quarantined = true;
                        }
                        found = true;
                    }
                }
                if !found {
                    return Err(format!("extension not found: {id}"));
                }
                let ctx = CompositionContext {
                    platform: "web".to_string(),
                    ..Default::default()
                };
                self.composition_plan = CompatibilityEngine::compose(&self.candidates, &ctx);
                Ok(format!("{action}:{id}:enabled={next_enabled}"))
            }
            "promote-lkg" | "promote_lkg" => {
                let rev = self.manager.head.as_ref().map_or(0, |h| h.config_revision);
                Ok(format!("promoted_lkg:rev={rev}"))
            }
            "rollback" => {
                self.safe_mode.safe_mode_active = false;
                self.safe_mode.reason = None;
                Ok("rolled_back_to_lkg".to_string())
            }
            "sync" => Ok(format!(
                "synced:rev={}",
                self.manager.head.as_ref().map_or(0, |h| h.config_revision)
            )),
            "install_marketplace" | "install-pkg" => {
                let id = ext_id.ok_or_else(|| "extension_id required".to_string())?;
                Ok(format!("installed_marketplace:{id}"))
            }
            other => Err(format!("unsupported manager v2 action: {other}")),
        }
    }

    /// Dispatches `data-v2-safe-action` (`enter`, `exit`, `restore-standard`, `rollback-lkg` / `rollback_lkg`).
    pub fn handle_safe_mode_action(&mut self, action: &str) -> Result<String, String> {
        match action {
            "enter" => {
                self.safe_mode.safe_mode_active = true;
                self.safe_mode.reason = Some("Entered Safe Mode by operator".to_string());
                let (default_theme, _) =
                    resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
                self.resolved_theme_v2 = default_theme;
                Ok("safe_mode_entered".to_string())
            }
            "exit" => {
                self.safe_mode.safe_mode_active = false;
                self.safe_mode.reason = None;
                Ok("safe_mode_exited".to_string())
            }
            "restore-standard" | "restore_standard" => {
                self.safe_mode.safe_mode_active = false;
                self.safe_mode.reason = None;
                let (default_theme, _) =
                    resolve_theme_v2(&SemanticTokensV2::builtin_dark(), None, None, None, true);
                self.resolved_theme_v2 = default_theme;
                for c in &mut self.candidates {
                    c.enabled = false;
                }
                for inst in &mut self.manager.installations {
                    inst.enabled = false;
                }
                let ctx = CompositionContext {
                    platform: "web".to_string(),
                    ..Default::default()
                };
                self.composition_plan = CompatibilityEngine::compose(&self.candidates, &ctx);
                Ok("restored_standard_ui".to_string())
            }
            "rollback_lkg" | "rollback-lkg" => {
                self.safe_mode.safe_mode_active = false;
                self.safe_mode.reason = None;
                Ok("safe_mode_rollback_lkg".to_string())
            }
            other => Err(format!("unsupported safe mode action: {other}")),
        }
    }

    /// Dispatches `data-v2-bisect-action` (`start`, `good`, `bad`, `abort`, `reset`).
    pub fn handle_bisect_action(&mut self, action: &str) -> Result<String, String> {
        match action {
            "start" => {
                self.safe_mode.bisect_active = true;
                self.safe_mode.bisect_testing_extensions = self
                    .candidates
                    .iter()
                    .filter(|c| c.enabled)
                    .map(|c| c.manifest.extension_id.clone())
                    .collect();
                self.safe_mode.bisect_culprit = None;
                Ok(format!(
                    "bisect_started:{}",
                    self.safe_mode.bisect_testing_extensions.len()
                ))
            }
            "good" | "bad" => {
                if !self.safe_mode.bisect_active {
                    return Err("bisect session is not active".to_string());
                }
                let mid = self.safe_mode.bisect_testing_extensions.len() / 2;
                if self.safe_mode.bisect_testing_extensions.len() > 1 {
                    if action == "bad" {
                        self.safe_mode
                            .bisect_testing_extensions
                            .truncate(mid.max(1));
                    } else {
                        self.safe_mode.bisect_testing_extensions = self
                            .safe_mode
                            .bisect_testing_extensions
                            .split_off(mid.max(1));
                    }
                }
                if self.safe_mode.bisect_testing_extensions.len() == 1 {
                    self.safe_mode.bisect_culprit =
                        self.safe_mode.bisect_testing_extensions.first().cloned();
                }
                Ok(format!(
                    "bisect_{action}:remaining={}",
                    self.safe_mode.bisect_testing_extensions.len()
                ))
            }
            "reset" | "abort" => {
                self.safe_mode.bisect_active = false;
                self.safe_mode.bisect_testing_extensions.clear();
                self.safe_mode.bisect_culprit = None;
                Ok(format!("bisect_{action}"))
            }
            other => Err(format!("unsupported bisect action: {other}")),
        }
    }
}
