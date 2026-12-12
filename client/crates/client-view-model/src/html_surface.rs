use crate::markdown::{HtmlEscaped, escape_html};
use crate::surface::{resolve_binding, value_to_display_string};
use client_ui_model::{
    ComponentKindV2, EvalBudget, MAX_COLLECTION_ITEMS, MAX_DEPTH, SlotId, SurfaceV2, UiNodeV2,
    eval_expr, parse_expr_value,
};
use serde_json::{Map, Value};
use std::borrow::Cow;
use std::collections::HashMap;
use std::fmt::Write;

/// Maximum total expanded nodes rendered per surface (bounds nested `node.repeat` expansion).
pub const MAX_EXPANDED_NODES_PER_SURFACE: usize = 512;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HtmlRenderContext {
    pub extension_id: String,
    pub display_name: String,
    pub slot: Option<SlotId>,
}

impl HtmlRenderContext {
    pub fn new(
        extension_id: impl Into<String>,
        display_name: impl Into<String>,
        slot: Option<SlotId>,
    ) -> Self {
        Self {
            extension_id: extension_id.into(),
            display_name: display_name.into(),
            slot,
        }
    }
}

fn resolve_text_prop(
    props: Option<&Map<String, Value>>,
    primary_key: &str,
    data_model: &Value,
    budget: &mut EvalBudget,
) -> String {
    let Some(p) = props else {
        return String::new();
    };
    if let Some(expr_val) = p.get("expr")
        && let Ok(ast) = parse_expr_value(expr_val)
        && let Ok(evaluated) = eval_expr(&ast, data_model, budget)
    {
        return value_to_display_string(&evaluated);
    }
    if let Some(binding) = p.get("binding").and_then(Value::as_str)
        && let Some(resolved) = resolve_binding(data_model.as_object(), binding)
    {
        return value_to_display_string(resolved);
    }
    p.get(primary_key)
        .map(value_to_display_string)
        .unwrap_or_default()
}

fn prop_str<'a>(props: Option<&'a Map<String, Value>>, key: &str) -> &'a str {
    props
        .and_then(|p| p.get(key))
        .and_then(Value::as_str)
        .unwrap_or("")
}

fn prop_bool(props: Option<&Map<String, Value>>, key: &str) -> bool {
    props
        .and_then(|p| p.get(key))
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

fn prop_f64(props: Option<&Map<String, Value>>, key: &str, default: f64) -> f64 {
    props
        .and_then(|p| p.get(key))
        .and_then(Value::as_f64)
        .filter(|f| f.is_finite())
        .unwrap_or(default)
}

fn sanitize_token_class<'a>(raw: &'a str, default: &'a str) -> Cow<'a, str> {
    if !raw.is_empty()
        && raw.len() <= 32
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        if raw.bytes().any(|b| b.is_ascii_uppercase()) {
            Cow::Owned(raw.to_ascii_lowercase())
        } else {
            Cow::Borrowed(raw)
        }
    } else {
        Cow::Borrowed(default)
    }
}

struct ActionAttrs<'a>(&'a str);

impl std::fmt::Display for ActionAttrs<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.0.is_empty() {
            Ok(())
        } else {
            let escaped = HtmlEscaped(self.0);
            write!(
                f,
                " data-action=\"{escaped}\" data-v2-ext-action=\"{escaped}\""
            )
        }
    }
}

/// Renders a safe, escaped fallback badge for any unsupported or unknown component.
pub fn render_unsupported_component_badge(kind_name: &str, ext_id: &str) -> String {
    format!(
        "<span class=\"cui-badge cui-badge-warning cui-unsupported\" role=\"status\" data-ext-id=\"{}\">Unsupported component: {}</span>",
        HtmlEscaped(ext_id),
        HtmlEscaped(kind_name)
    )
}

/// Renders a validated [`SurfaceV2`] into pure-Rust, CUI-T18-compliant declarative HTML.
///
/// Guarantees:
/// - Strict HTML escaping on all text and attributes (`escape_html`).
/// - Zero inline `style=` attributes, zero `on*=` event handlers, zero `<script>` tags.
/// - ARIA roles and `cui-touch-target v2-touch-44` (`>= 44px`) classes on interactive elements.
/// - `data-action` & `data-ext-id` attributes for host-delegated action dispatch.
/// - Mandatory host-rendered `[Extension: <displayName>]` provenance chrome on `notifications.items`.
pub fn render_surface_v2_html(surface: &SurfaceV2, ctx: &HtmlRenderContext) -> String {
    let mut node_map: HashMap<&str, &UiNodeV2> = HashMap::with_capacity(surface.nodes.len());
    for node in &surface.nodes {
        node_map.insert(node.id.as_str(), node);
    }

    let data_model = surface
        .data_model
        .as_ref()
        .map(|m| Value::Object(m.clone()))
        .unwrap_or(Value::Null);
    let mut budget = EvalBudget::default();

    let ext_attr = escape_html(&ctx.extension_id);
    let surface_attr = HtmlEscaped(&surface.surface_id);
    let mut out = String::with_capacity(512 + surface.nodes.len().saturating_mul(128));

    let _ = write!(
        out,
        "<section class=\"cui-surface cui-v2\" role=\"region\" data-surface-id=\"{surface_attr}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\">"
    );

    // Mandatory host-rendered provenance chrome on notifications.items (T-03)
    if ctx.slot == Some(SlotId::NotificationsItems) {
        let _ = write!(
            out,
            "<div class=\"cui-provenance-chrome\" role=\"note\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\">[Extension: {}]</div>",
            HtmlEscaped(&ctx.display_name)
        );
    }

    if let Some(title) = &surface.title {
        let _ = write!(
            out,
            "<h3 class=\"cui-surface-title\">{}</h3>",
            HtmlEscaped(title)
        );
    }

    let mut expanded_nodes: usize = 0;
    if let Some(root) = node_map.get(surface.root.as_str()) {
        render_node_html(
            root,
            &node_map,
            &data_model,
            &ext_attr,
            &mut budget,
            &mut expanded_nodes,
            1,
            &mut out,
        );
    } else {
        out.push_str(&render_unsupported_component_badge(
            "missing_root",
            &ctx.extension_id,
        ));
    }

    out.push_str("</section>");
    out
}

#[allow(clippy::too_many_arguments)]
fn render_children_html(
    node: &UiNodeV2,
    node_map: &HashMap<&str, &UiNodeV2>,
    data_model: &Value,
    ext_attr: &str,
    budget: &mut EvalBudget,
    expanded_nodes: &mut usize,
    depth: usize,
    out: &mut String,
) {
    if let Some(children) = &node.children {
        for cid in children {
            if *expanded_nodes >= MAX_EXPANDED_NODES_PER_SURFACE {
                break;
            }
            if let Some(child) = node_map.get(cid.as_str()) {
                render_node_html(
                    child,
                    node_map,
                    data_model,
                    ext_attr,
                    budget,
                    expanded_nodes,
                    depth + 1,
                    out,
                );
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn render_node_html(
    node: &UiNodeV2,
    node_map: &HashMap<&str, &UiNodeV2>,
    data_model: &Value,
    ext_attr: &str,
    budget: &mut EvalBudget,
    expanded_nodes: &mut usize,
    depth: usize,
    out: &mut String,
) {
    if depth > MAX_DEPTH || *expanded_nodes >= MAX_EXPANDED_NODES_PER_SURFACE {
        return;
    }

    if let Some(repeat) = &node.repeat {
        let Some(items) =
            resolve_binding(data_model.as_object(), &repeat.binding).and_then(Value::as_array)
        else {
            return;
        };
        let cap = repeat
            .max_items
            .unwrap_or(MAX_COLLECTION_ITEMS)
            .min(MAX_COLLECTION_ITEMS);
        if items.is_empty() || cap == 0 {
            return;
        }
        let mut scoped_data = Value::Object(data_model.as_object().cloned().unwrap_or_default());
        if let Some(map) = scoped_data.as_object_mut() {
            map.insert(repeat.item_var.clone(), Value::Null);
            map.insert("$index".to_string(), Value::from(0u64));
        }
        for (idx, item) in items.iter().take(cap).enumerate() {
            if *expanded_nodes >= MAX_EXPANDED_NODES_PER_SURFACE {
                break;
            }
            if let Some(map) = scoped_data.as_object_mut() {
                if let Some(slot) = map.get_mut(&repeat.item_var) {
                    *slot = item.clone();
                }
                if let Some(slot) = map.get_mut("$index") {
                    *slot = Value::from(idx as u64);
                }
            }
            render_node_single_html(
                node,
                node_map,
                &scoped_data,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
        }
        return;
    }

    render_node_single_html(
        node,
        node_map,
        data_model,
        ext_attr,
        budget,
        expanded_nodes,
        depth,
        out,
    );
}

#[allow(clippy::too_many_arguments)]
fn render_node_single_html(
    node: &UiNodeV2,
    node_map: &HashMap<&str, &UiNodeV2>,
    data_model: &Value,
    ext_attr: &str,
    budget: &mut EvalBudget,
    expanded_nodes: &mut usize,
    depth: usize,
    out: &mut String,
) {
    if depth > MAX_DEPTH || *expanded_nodes >= MAX_EXPANDED_NODES_PER_SURFACE {
        return;
    }

    if let Some(when_ast) = &node.when {
        let visible = match eval_expr(when_ast, data_model, budget) {
            Ok(Value::Bool(b)) => b,
            Ok(Value::Null) => false,
            Ok(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
            Ok(Value::String(s)) => !s.is_empty(),
            Ok(_) => true,
            Err(_) => false,
        };
        if !visible {
            return;
        }
    }

    *expanded_nodes += 1;
    let props = node.props.as_ref();
    let id_attr = HtmlEscaped(&node.id);
    let action_attr = ActionAttrs(prop_str(props, "actionId"));

    match node.kind {
        ComponentKindV2::Text => {
            let text = resolve_text_prop(props, "text", data_model, budget);
            let variant = sanitize_token_class(prop_str(props, "variant"), "body");
            let _ = write!(
                out,
                "<p class=\"cui-text cui-text-{variant}\" data-node-id=\"{id_attr}\">{}</p>",
                HtmlEscaped(&text)
            );
        }
        ComponentKindV2::RichText => {
            let md = resolve_text_prop(props, "markdown", data_model, budget);
            let _ = write!(
                out,
                "<div class=\"cui-richtext\" data-node-id=\"{id_attr}\">{}</div>",
                HtmlEscaped(&md)
            );
        }
        ComponentKindV2::Column => {
            let gap = sanitize_token_class(prop_str(props, "gap"), "sm");
            let _ = write!(
                out,
                "<div class=\"cui-column cui-gap-{gap}\" data-node-id=\"{id_attr}\">"
            );
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</div>");
        }
        ComponentKindV2::Row => {
            let gap = sanitize_token_class(prop_str(props, "gap"), "sm");
            let _ = write!(
                out,
                "<div class=\"cui-row cui-gap-{gap}\" data-node-id=\"{id_attr}\">"
            );
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</div>");
        }
        ComponentKindV2::Grid => {
            let cols = props
                .and_then(|p| p.get("columns"))
                .and_then(Value::as_i64)
                .unwrap_or(2)
                .clamp(1, 6);
            let _ = write!(
                out,
                "<div class=\"cui-grid cui-grid-cols-{cols}\" data-node-id=\"{id_attr}\">"
            );
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</div>");
        }
        ComponentKindV2::Divider => {
            let label = prop_str(props, "label");
            if label.is_empty() {
                let _ = write!(
                    out,
                    "<hr class=\"cui-divider\" role=\"separator\" data-node-id=\"{id_attr}\" />"
                );
            } else {
                let _ = write!(
                    out,
                    "<div class=\"cui-divider-labeled\" role=\"separator\" data-node-id=\"{id_attr}\">{}</div>",
                    HtmlEscaped(label)
                );
            }
        }
        ComponentKindV2::Card => {
            let variant = sanitize_token_class(prop_str(props, "variant"), "default");
            let _ = write!(
                out,
                "<article class=\"cui-card cui-card-{variant}\" data-node-id=\"{id_attr}\">"
            );
            let title = prop_str(props, "title");
            if !title.is_empty() {
                let _ = write!(
                    out,
                    "<h4 class=\"cui-card-title\">{}</h4>",
                    HtmlEscaped(title)
                );
            }
            let subtitle = prop_str(props, "subtitle");
            if !subtitle.is_empty() {
                let _ = write!(
                    out,
                    "<p class=\"cui-card-subtitle\">{}</p>",
                    HtmlEscaped(subtitle)
                );
            }
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</article>");
        }
        ComponentKindV2::Image => {
            let alt = prop_str(props, "alt");
            let artifact_ref = prop_str(props, "artifactRef");
            let _ = write!(
                out,
                "<figure class=\"cui-image\" data-node-id=\"{id_attr}\" data-artifact-ref=\"{}\"><span class=\"cui-image-alt\" role=\"img\" aria-label=\"{}\">{}</span></figure>",
                HtmlEscaped(artifact_ref),
                HtmlEscaped(alt),
                HtmlEscaped(alt)
            );
        }
        ComponentKindV2::Badge => {
            let label = resolve_text_prop(props, "label", data_model, budget);
            let tone = sanitize_token_class(prop_str(props, "tone"), "neutral");
            let _ = write!(
                out,
                "<span class=\"cui-badge cui-badge-{tone}\" role=\"status\" data-node-id=\"{id_attr}\">{}</span>",
                HtmlEscaped(&label)
            );
        }
        ComponentKindV2::Progress => {
            let val = prop_f64(props, "value", 0.0);
            let max = prop_f64(props, "max", 100.0).max(1.0);
            let label = prop_str(props, "label");
            let _ = write!(
                out,
                "<div class=\"cui-progress\" role=\"progressbar\" aria-valuenow=\"{val:.0}\" aria-valuemax=\"{max:.0}\" aria-label=\"{}\" data-node-id=\"{id_attr}\"><progress value=\"{val}\" max=\"{max}\"></progress></div>",
                HtmlEscaped(label)
            );
        }
        ComponentKindV2::Table => {
            let _ = write!(
                out,
                "<table class=\"cui-table\" data-node-id=\"{id_attr}\">"
            );
            if let Some(cols) = props
                .and_then(|p| p.get("columns"))
                .and_then(Value::as_array)
            {
                out.push_str("<thead><tr>");
                for col in cols {
                    let lbl = col
                        .get("label")
                        .and_then(Value::as_str)
                        .or_else(|| col.as_str())
                        .unwrap_or("");
                    let _ = write!(out, "<th scope=\"col\">{}</th>", HtmlEscaped(lbl));
                }
                out.push_str("</tr></thead>");
            }
            out.push_str("<tbody>");
            if let Some(rows) = props.and_then(|p| p.get("rows")).and_then(Value::as_array) {
                for row in rows {
                    out.push_str("<tr>");
                    if let Some(arr) = row.as_array() {
                        for cell in arr {
                            let _ = write!(
                                out,
                                "<td>{}</td>",
                                HtmlEscaped(&value_to_display_string(cell))
                            );
                        }
                    } else if let Some(obj) = row.as_object() {
                        for val in obj.values() {
                            let _ = write!(
                                out,
                                "<td>{}</td>",
                                HtmlEscaped(&value_to_display_string(val))
                            );
                        }
                    }
                    out.push_str("</tr>");
                }
            }
            out.push_str("</tbody></table>");
        }
        ComponentKindV2::Chart => {
            let title = prop_str(props, "title");
            let chart_type = sanitize_token_class(prop_str(props, "chartType"), "bar");
            let _ = write!(
                out,
                "<figure class=\"cui-chart cui-chart-{chart_type}\" role=\"img\" aria-label=\"{}\" data-node-id=\"{id_attr}\"><figcaption>{}</figcaption></figure>",
                HtmlEscaped(title),
                HtmlEscaped(title)
            );
        }
        ComponentKindV2::Button => {
            let label = prop_str(props, "label");
            let variant = sanitize_token_class(prop_str(props, "variant"), "secondary");
            let disabled = if prop_bool(props, "disabled") {
                " disabled"
            } else {
                ""
            };
            let _ = write!(
                out,
                "<button type=\"button\" class=\"cui-button cui-button-{variant} cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}{disabled}>{}</button>",
                HtmlEscaped(label)
            );
        }
        ComponentKindV2::Toggle => {
            let label = prop_str(props, "label");
            let checked = if prop_bool(props, "checked") {
                " checked"
            } else {
                ""
            };
            let _ = write!(
                out,
                "<label class=\"cui-toggle cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><input type=\"checkbox\" role=\"switch\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}{checked} /><span>{}</span></label>",
                HtmlEscaped(label)
            );
        }
        ComponentKindV2::Select => {
            let label = prop_str(props, "label");
            let _ = write!(
                out,
                "<label class=\"cui-select cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><span>{}</span><select data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}>",
                HtmlEscaped(label)
            );
            if let Some(opts) = props
                .and_then(|p| p.get("options"))
                .and_then(Value::as_array)
            {
                for opt in opts {
                    let v = opt.get("value").and_then(Value::as_str).unwrap_or("");
                    let l = opt.get("label").and_then(Value::as_str).unwrap_or(v);
                    let _ = write!(
                        out,
                        "<option value=\"{}\">{}</option>",
                        HtmlEscaped(v),
                        HtmlEscaped(l)
                    );
                }
            }
            out.push_str("</select></label>");
        }
        ComponentKindV2::TextInput => {
            let label = prop_str(props, "label");
            let placeholder = prop_str(props, "placeholder");
            let val = resolve_text_prop(props, "value", data_model, budget);
            let _ = write!(
                out,
                "<label class=\"cui-text-input cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><span>{}</span><input type=\"text\" value=\"{}\" placeholder=\"{}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr} /></label>",
                HtmlEscaped(label),
                HtmlEscaped(&val),
                HtmlEscaped(placeholder)
            );
        }
        ComponentKindV2::Form => {
            let submit = prop_str(props, "submitLabel");
            let submit_text = if submit.is_empty() { "Submit" } else { submit };
            let _ = write!(
                out,
                "<form class=\"cui-form\" data-node-id=\"{id_attr}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}>"
            );
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            let _ = write!(
                out,
                "<button type=\"submit\" class=\"cui-button cui-button-primary cui-touch-target v2-touch-44\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}>{}</button></form>",
                HtmlEscaped(submit_text)
            );
        }
        ComponentKindV2::Tabs => {
            let _ = write!(
                out,
                "<div class=\"cui-tabs\" data-node-id=\"{id_attr}\"><div class=\"cui-tablist\" role=\"tablist\">"
            );
            if let Some(tabs) = props.and_then(|p| p.get("tabs")).and_then(Value::as_array) {
                for tab in tabs {
                    let tid = tab.get("id").and_then(Value::as_str).unwrap_or("");
                    let lbl = tab.get("label").and_then(Value::as_str).unwrap_or(tid);
                    let _ = write!(
                        out,
                        "<button type=\"button\" role=\"tab\" class=\"cui-tab cui-touch-target v2-touch-44\" data-tab-id=\"{}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr}>{}</button>",
                        HtmlEscaped(tid),
                        HtmlEscaped(lbl)
                    );
                }
            }
            out.push_str("</div>");
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</div>");
        }
        ComponentKindV2::Error => {
            let title = prop_str(props, "title");
            let msg = prop_str(props, "message");
            let _ = write!(
                out,
                "<div class=\"cui-error\" role=\"alert\" data-node-id=\"{id_attr}\"><strong>{}</strong><span>{}</span></div>",
                HtmlEscaped(title),
                HtmlEscaped(msg)
            );
        }
        // ---------- 10 new v2 components ----------
        ComponentKindV2::Metric => {
            let label = prop_str(props, "label");
            let value = resolve_text_prop(props, "value", data_model, budget);
            let unit = prop_str(props, "unit");
            let delta = prop_str(props, "delta");
            let _ = write!(
                out,
                "<div class=\"cui-metric\" role=\"group\" aria-label=\"{}\" data-node-id=\"{id_attr}\"><span class=\"cui-metric-label\">{}</span><strong class=\"cui-metric-value\">{}{}</strong>",
                HtmlEscaped(label),
                HtmlEscaped(label),
                HtmlEscaped(&value),
                HtmlEscaped(unit)
            );
            if !delta.is_empty() {
                let tone = sanitize_token_class(prop_str(props, "deltaTone"), "neutral");
                let _ = write!(
                    out,
                    "<span class=\"cui-metric-delta cui-tone-{tone}\">{}</span>",
                    HtmlEscaped(delta)
                );
            }
            out.push_str("</div>");
        }
        ComponentKindV2::Callout => {
            let tone = sanitize_token_class(prop_str(props, "tone"), "info");
            let title = prop_str(props, "title");
            let msg = resolve_text_prop(props, "message", data_model, budget);
            let _ = write!(
                out,
                "<aside class=\"cui-callout cui-tone-{tone}\" role=\"note\" data-node-id=\"{id_attr}\">"
            );
            if !title.is_empty() {
                let _ = write!(
                    out,
                    "<strong class=\"cui-callout-title\">{}</strong>",
                    HtmlEscaped(title)
                );
            }
            if !msg.is_empty() {
                let _ = write!(
                    out,
                    "<p class=\"cui-callout-message\">{}</p>",
                    HtmlEscaped(&msg)
                );
            }
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</aside>");
        }
        ComponentKindV2::KeyValue => {
            let layout = sanitize_token_class(prop_str(props, "layout"), "stacked");
            let _ = write!(
                out,
                "<dl class=\"cui-keyvalue cui-kv-{layout}\" data-node-id=\"{id_attr}\">"
            );
            if let Some(items) = props.and_then(|p| p.get("items")).and_then(Value::as_array) {
                for item in items {
                    let k = item.get("key").and_then(Value::as_str).unwrap_or("");
                    let v = item
                        .get("value")
                        .map(value_to_display_string)
                        .unwrap_or_default();
                    let _ = write!(
                        out,
                        "<dt>{}</dt><dd>{}</dd>",
                        HtmlEscaped(k),
                        HtmlEscaped(&v)
                    );
                }
            }
            out.push_str("</dl>");
        }
        ComponentKindV2::Accordion => {
            let _ = write!(
                out,
                "<div class=\"cui-accordion\" data-node-id=\"{id_attr}\">"
            );
            if let Some(sections) = props
                .and_then(|p| p.get("sections"))
                .and_then(Value::as_array)
            {
                for sec in sections {
                    let title = sec.get("title").and_then(Value::as_str).unwrap_or("");
                    let _ = write!(
                        out,
                        "<details class=\"cui-accordion-section\"><summary class=\"cui-touch-target v2-touch-44\">{}</summary></details>",
                        HtmlEscaped(title)
                    );
                }
            }
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</div>");
        }
        ComponentKindV2::List => {
            let dense = if prop_bool(props, "dense") {
                " cui-list-dense"
            } else {
                ""
            };
            let _ = write!(
                out,
                "<ul class=\"cui-list{dense}\" role=\"list\" data-node-id=\"{id_attr}\">"
            );
            if let Some(items) = props.and_then(|p| p.get("items")).and_then(Value::as_array) {
                for item in items {
                    let _ = write!(
                        out,
                        "<li role=\"listitem\">{}</li>",
                        HtmlEscaped(&value_to_display_string(item))
                    );
                }
            }
            render_children_html(
                node,
                node_map,
                data_model,
                ext_attr,
                budget,
                expanded_nodes,
                depth,
                out,
            );
            out.push_str("</ul>");
        }
        ComponentKindV2::Slider => {
            let label = prop_str(props, "label");
            let min = prop_f64(props, "min", 0.0);
            let max = prop_f64(props, "max", 100.0);
            let val = prop_f64(props, "value", min);
            let _ = write!(
                out,
                "<label class=\"cui-slider cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><span>{}</span><input type=\"range\" min=\"{min}\" max=\"{max}\" value=\"{val}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr} /></label>",
                HtmlEscaped(label)
            );
        }
        ComponentKindV2::NumberInput => {
            let label = prop_str(props, "label");
            let val = prop_f64(props, "value", 0.0);
            let _ = write!(
                out,
                "<label class=\"cui-number-input cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><span>{}</span><input type=\"number\" value=\"{val}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr} /></label>",
                HtmlEscaped(label)
            );
        }
        ComponentKindV2::DateTimeInput => {
            let label = prop_str(props, "label");
            let input_type = match prop_str(props, "mode") {
                "date" => "date",
                "time" => "time",
                _ => "datetime-local",
            };
            let val = prop_str(props, "value");
            let _ = write!(
                out,
                "<label class=\"cui-datetime-input cui-touch-target v2-touch-44\" data-node-id=\"{id_attr}\"><span>{}</span><input type=\"{input_type}\" value=\"{}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr} /></label>",
                HtmlEscaped(label),
                HtmlEscaped(val)
            );
        }
        ComponentKindV2::ChoiceGroup => {
            let label = prop_str(props, "label");
            let input_type = if prop_bool(props, "multiple") {
                "checkbox"
            } else {
                "radio"
            };
            let _ = write!(
                out,
                "<fieldset class=\"cui-choice-group\" role=\"radiogroup\" data-node-id=\"{id_attr}\"><legend>{}</legend>",
                HtmlEscaped(label)
            );
            if let Some(opts) = props
                .and_then(|p| p.get("options"))
                .and_then(Value::as_array)
            {
                for opt in opts {
                    let v = opt.get("value").and_then(Value::as_str).unwrap_or("");
                    let l = opt.get("label").and_then(Value::as_str).unwrap_or(v);
                    let _ = write!(
                        out,
                        "<label class=\"cui-choice cui-touch-target v2-touch-44\"><input type=\"{input_type}\" name=\"{id_attr}\" value=\"{}\" data-ext-id=\"{ext_attr}\" data-v2-ext=\"{ext_attr}\"{action_attr} /><span>{}</span></label>",
                        HtmlEscaped(v),
                        HtmlEscaped(l)
                    );
                }
            }
            out.push_str("</fieldset>");
        }
        ComponentKindV2::CodeBlock => {
            let code = resolve_text_prop(props, "code", data_model, budget);
            let lang = sanitize_token_class(prop_str(props, "language"), "text");
            let title = prop_str(props, "title");
            let _ = write!(
                out,
                "<div class=\"cui-codeblock\" data-node-id=\"{id_attr}\">"
            );
            if !title.is_empty() {
                let _ = write!(
                    out,
                    "<div class=\"cui-codeblock-title\">{}</div>",
                    HtmlEscaped(title)
                );
            }
            let _ = write!(
                out,
                "<pre class=\"cui-code cui-lang-{lang}\"><code>{}</code></pre></div>",
                HtmlEscaped(&code)
            );
        }
    }
}

#[cfg(test)]
mod repeat_tests {
    use super::*;
    use client_ui_model::{RepeatSpecV2, SCHEMA_VERSION_V2};
    use serde_json::json;

    #[test]
    fn html_surface_expands_repeat_with_item_var_and_max_items_cap() {
        let mut root_props = Map::new();
        root_props.insert("gap".to_string(), json!("sm"));
        let mut item_props = Map::new();
        item_props.insert("binding".to_string(), json!("entry.name"));

        let mut data = Map::new();
        data.insert(
            "items".to_string(),
            json!([
                {"name": "Alpha"},
                {"name": "Beta"},
                {"name": "Gamma"},
                {"name": "Delta"}
            ]),
        );

        let surface = SurfaceV2 {
            schema_version: SCHEMA_VERSION_V2,
            surface_id: "repeat_test".to_string(),
            catalog: "standard-v2".to_string(),
            revision: 1,
            title: None,
            root: "root".to_string(),
            fallback_text: "fallback".to_string(),
            nodes: vec![
                UiNodeV2 {
                    id: "root".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["item_row".to_string()]),
                    props: Some(root_props),
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "item_row".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(item_props),
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "items".to_string(),
                        item_var: "entry".to_string(),
                        max_items: Some(2),
                    }),
                },
            ],
            actions: Vec::new(),
            data_model: Some(data),
        };

        let ctx = HtmlRenderContext::new("ext.test", "Test Ext", None);
        let html = render_surface_v2_html(&surface, &ctx);
        assert!(html.contains("Alpha"));
        assert!(html.contains("Beta"));
        assert!(!html.contains("Gamma"));
        assert!(!html.contains("Delta"));
    }

    #[test]
    fn html_surface_enforces_max_expanded_nodes_per_surface_cap() {
        let big: Vec<Value> = (0..100)
            .map(|i| json!({"v": format!("item-{i}")}))
            .collect();
        let mut data = Map::new();
        data.insert("outer".to_string(), Value::Array(big.clone()));
        data.insert("inner".to_string(), Value::Array(big));

        let mut item_props = Map::new();
        item_props.insert("binding".to_string(), json!("y.v"));

        let surface = SurfaceV2 {
            schema_version: SCHEMA_VERSION_V2,
            surface_id: "cap_test".to_string(),
            catalog: "standard-v2".to_string(),
            revision: 1,
            title: None,
            root: "root".to_string(),
            fallback_text: "fallback".to_string(),
            nodes: vec![
                UiNodeV2 {
                    id: "root".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["outer_col".to_string()]),
                    props: None,
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "outer_col".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["inner_txt".to_string()]),
                    props: None,
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "outer".to_string(),
                        item_var: "x".to_string(),
                        max_items: Some(100),
                    }),
                },
                UiNodeV2 {
                    id: "inner_txt".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(item_props),
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "inner".to_string(),
                        item_var: "y".to_string(),
                        max_items: Some(100),
                    }),
                },
            ],
            actions: Vec::new(),
            data_model: Some(data),
        };

        let ctx = HtmlRenderContext::new("ext.cap", "Cap Ext", None);
        let html = render_surface_v2_html(&surface, &ctx);
        let rendered_nodes = html.matches("data-node-id=").count();
        assert!(
            rendered_nodes <= MAX_EXPANDED_NODES_PER_SURFACE,
            "expected <= {}, got {}",
            MAX_EXPANDED_NODES_PER_SURFACE,
            rendered_nodes
        );
        assert_eq!(rendered_nodes, MAX_EXPANDED_NODES_PER_SURFACE);
    }

    #[test]
    fn html_surface_repeat_handles_empty_array_shadowing_and_index() {
        // 1. Empty array renders zero repeated nodes
        let mut data_empty = Map::new();
        data_empty.insert("items".to_string(), json!([]));
        let surface_empty = SurfaceV2 {
            schema_version: SCHEMA_VERSION_V2,
            surface_id: "empty_repeat".to_string(),
            catalog: "standard-v2".to_string(),
            revision: 1,
            title: None,
            root: "root".to_string(),
            fallback_text: "fallback".to_string(),
            nodes: vec![
                UiNodeV2 {
                    id: "root".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["row".to_string()]),
                    props: None,
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "row".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([("binding".to_string(), json!("x.v"))])),
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "items".to_string(),
                        item_var: "x".to_string(),
                        max_items: None,
                    }),
                },
            ],
            actions: Vec::new(),
            data_model: Some(data_empty),
        };
        let ctx = HtmlRenderContext::new("ext.test", "Test", None);
        let empty_html = render_surface_v2_html(&surface_empty, &ctx);
        assert_eq!(empty_html.matches("data-node-id=\"row\"").count(), 0);

        // 2. Nested repeat with shadowed item_var ("x") and $index preservation
        let mut data = Map::new();
        data.insert("outer".to_string(), json!([{"v": "O0"}, {"v": "O1"}]));
        data.insert("inner".to_string(), json!([{"v": "I0"}, {"v": "I1"}]));
        let surface_shadow = SurfaceV2 {
            schema_version: SCHEMA_VERSION_V2,
            surface_id: "shadow_repeat".to_string(),
            catalog: "standard-v2".to_string(),
            revision: 1,
            title: None,
            root: "root".to_string(),
            fallback_text: "fallback".to_string(),
            nodes: vec![
                UiNodeV2 {
                    id: "root".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["outer_col".to_string()]),
                    props: None,
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "outer_col".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec![
                        "outer_before".to_string(),
                        "inner_txt".to_string(),
                        "outer_after".to_string(),
                        "outer_idx".to_string(),
                    ]),
                    props: None,
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "outer".to_string(),
                        item_var: "x".to_string(),
                        max_items: None,
                    }),
                },
                UiNodeV2 {
                    id: "outer_before".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([("binding".to_string(), json!("x.v"))])),
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "inner_txt".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([("binding".to_string(), json!("x.v"))])),
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "inner".to_string(),
                        item_var: "x".to_string(),
                        max_items: None,
                    }),
                },
                UiNodeV2 {
                    id: "outer_after".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([("binding".to_string(), json!("x.v"))])),
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "outer_idx".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([(
                        "expr".to_string(),
                        json!({"op": "ref", "path": "$index"}),
                    )])),
                    when: None,
                    repeat: None,
                },
            ],
            actions: Vec::new(),
            data_model: Some(data),
        };
        let html = render_surface_v2_html(&surface_shadow, &ctx);
        assert_eq!(html.matches(">O0<").count(), 2);
        assert_eq!(html.matches(">O1<").count(), 2);
        assert_eq!(html.matches(">I0<").count(), 2);
        assert_eq!(html.matches(">I1<").count(), 2);
        // `$index` is bound in scoped_data on each iteration for parity with
        // pre-optimization behavior (resolve_binding/eval_expr reject `$` paths,
        // so outer_idx renders empty without panicking).
        assert_eq!(html.matches("data-node-id=\"outer_idx\"></p>").count(), 2);

        // 3. Expansion cap via max_items and MAX_EXPANDED_NODES_PER_SURFACE
        let mut many_items = Vec::new();
        for i in 0..300 {
            many_items.push(json!({"label": format!("Item{i}")}));
        }
        let mut cap_data = Map::new();
        cap_data.insert("many".to_string(), Value::Array(many_items));
        let surface_cap = SurfaceV2 {
            schema_version: SCHEMA_VERSION_V2,
            surface_id: "s-cap".to_string(),
            catalog: "standard-v2".to_string(),
            revision: 1,
            title: None,
            root: "root".to_string(),
            fallback_text: "fallback".to_string(),
            nodes: vec![
                UiNodeV2 {
                    id: "root".to_string(),
                    kind: ComponentKindV2::Column,
                    children: Some(vec!["row".to_string()]),
                    props: None,
                    when: None,
                    repeat: None,
                },
                UiNodeV2 {
                    id: "row".to_string(),
                    kind: ComponentKindV2::Text,
                    children: None,
                    props: Some(Map::from_iter([("binding".to_string(), json!("it.label"))])),
                    when: None,
                    repeat: Some(RepeatSpecV2 {
                        binding: "many".to_string(),
                        item_var: "it".to_string(),
                        max_items: Some(5),
                    }),
                },
            ],
            actions: Vec::new(),
            data_model: Some(cap_data),
        };
        let html_cap = render_surface_v2_html(&surface_cap, &ctx);
        assert_eq!(html_cap.matches("data-node-id=\"row\"").count(), 5);
        assert!(html_cap.contains(">Item4<"));
        assert!(!html_cap.contains(">Item5<"));
    }
}
