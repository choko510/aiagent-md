use crate::markdown::{MarkdownBlock, parse_markdown};
use crate::trusted_shell::TrustedShellViewModel;
use client_ui_model::{
    ActionIntentV1, ActionKind, CanonicalUiSurfaceV1, ComponentKind, RejectCode, UiActionV1,
    UiNodeV1, is_safe_binding_path, validate_action_intent,
};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Platform-agnostic accessibility/semantic role aligned with WAI-ARIA and AccessKit.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SemanticRole {
    Text,
    Heading,
    Article,
    Group,
    Region,
    Separator,
    Image,
    Status,
    Progressbar,
    Table,
    Figure,
    Button,
    Switch,
    Combobox,
    Textbox,
    Form,
    Tablist,
    Alert,
}

/// Resolved action binding attached to an interactive [`ProjectedNode`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectedActionBinding {
    pub surface_id: String,
    pub revision: i64,
    pub action_id: String,
    pub kind: ActionKind,
    pub label: Option<String>,
    pub target: Option<String>,
    pub tool_key: Option<String>,
    pub requires_confirmation: bool,
    pub defaults: Option<Map<String, Value>>,
}

impl ProjectedActionBinding {
    /// Builds and validates a Canonical IR v1 [`ActionIntentV1`] using `client-ui-model`.
    pub fn build_intent(
        &self,
        idempotency_key: impl Into<String>,
        payload: Map<String, Value>,
    ) -> Result<ActionIntentV1, RejectCode> {
        let intent = ActionIntentV1 {
            surface_id: self.surface_id.clone(),
            revision: self.revision,
            action_id: self.action_id.clone(),
            kind: self.kind,
            idempotency_key: idempotency_key.into(),
            payload,
        };
        let res = validate_action_intent(&intent);
        if res.valid {
            Ok(intent)
        } else {
            Err(res.reject_code.unwrap_or(RejectCode::INVALID_ACTION_INTENT))
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectedTableColumn {
    pub key: String,
    pub label: String,
    pub align: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectedChartPoint {
    pub x: String,
    pub y: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectedChartSeries {
    pub name: String,
    pub points: Vec<ProjectedChartPoint>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectedSelectOption {
    pub value: String,
    pub label: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectedTabItem {
    pub id: String,
    pub label: String,
}

/// Strongly-typed, renderer-agnostic projected properties covering all 19 Canonical IR v1 components.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ProjectedProps {
    Text {
        text: String,
        variant: String,
        align: String,
        truncate: bool,
    },
    RichText {
        markdown_blocks: Vec<MarkdownBlock>,
        raw_text_preview: String,
        max_preview_chars: Option<usize>,
    },
    Column {
        gap: String,
        align: String,
        padding: String,
    },
    Row {
        gap: String,
        align: String,
        justify: String,
        wrap: bool,
        padding: String,
    },
    Grid {
        columns: u32,
        gap: String,
        padding: String,
    },
    Divider {
        orientation: String,
        label: Option<String>,
    },
    Card {
        title: Option<String>,
        subtitle: Option<String>,
        variant: String,
        padding: String,
    },
    Image {
        artifact_ref: String,
        alt: String,
        width_px: Option<u32>,
        height_px: Option<u32>,
        fit: String,
    },
    Badge {
        label: String,
        tone: String,
    },
    Progress {
        value: Option<f64>,
        max: f64,
        ratio: Option<f32>,
        label: Option<String>,
        indeterminate: bool,
    },
    Table {
        columns: Vec<ProjectedTableColumn>,
        rows: Vec<BTreeMap<String, String>>,
        page_size: Option<usize>,
        caption: Option<String>,
    },
    Chart {
        chart_type: String,
        title: Option<String>,
        x_label: Option<String>,
        y_label: Option<String>,
        series: Vec<ProjectedChartSeries>,
    },
    Button {
        label: String,
        variant: String,
        disabled: bool,
    },
    Toggle {
        label: String,
        checked: bool,
        disabled: bool,
    },
    Select {
        label: String,
        options: Vec<ProjectedSelectOption>,
        selected_value: Option<String>,
        disabled: bool,
    },
    TextInput {
        label: String,
        value: String,
        placeholder: Option<String>,
        multiline: bool,
        max_length: Option<usize>,
        disabled: bool,
    },
    Form {
        title: Option<String>,
        submit_label: String,
        gap: String,
    },
    Tabs {
        tabs: Vec<ProjectedTabItem>,
        active_tab_id: Option<String>,
    },
    Error {
        title: Option<String>,
        message: String,
        code: Option<String>,
        recoverable: bool,
    },
}

/// Renderer-agnostic tree node projected from [`UiNodeV1`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectedNode {
    pub id: String,
    pub component_type: ComponentKind,
    pub semantic_role: SemanticRole,
    pub aria_label: Option<String>,
    pub props: ProjectedProps,
    pub action_intent: Option<ProjectedActionBinding>,
    pub children: Vec<ProjectedNode>,
}

/// Complete renderer-agnostic projection of a validated [`CanonicalUiSurfaceV1`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectedSurface {
    pub surface_id: String,
    pub revision: i64,
    pub title: Option<String>,
    pub fallback_text: String,
    /// Strictly clamped below [`crate::trusted_shell::TRUSTED_SHELL_Z_INDEX`].
    pub z_index: u32,
    pub root: ProjectedNode,
    pub actions: Vec<ProjectedActionBinding>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SurfaceProjectionError {
    MissingRoot(String),
    DanglingChildRef { parent_id: String, child_id: String },
    CycleDetected(String),
}

/// Resolves a dot-delimited safe binding path against a surface `data_model`.
pub fn resolve_binding<'a>(
    data_model: Option<&'a Map<String, Value>>,
    path: &str,
) -> Option<&'a Value> {
    if !is_safe_binding_path(path) {
        return None;
    }
    let mut cur_map = data_model?;
    let segments: Vec<&str> = path.split('.').collect();
    for (idx, seg) in segments.iter().enumerate() {
        let val = cur_map.get(*seg)?;
        if idx + 1 == segments.len() {
            return Some(val);
        }
        cur_map = val.as_object()?;
    }
    None
}

/// Converts a JSON value into a safe display string.
pub fn value_to_display_string(val: &Value) -> String {
    match val {
        Value::Null => String::new(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        Value::Array(_) | Value::Object(_) => "[structured]".to_string(),
    }
}

/// Projects a validated [`CanonicalUiSurfaceV1`] into a renderer-agnostic [`ProjectedSurface`].
///
/// Covers all 19 `ComponentKind` variants and all 5 `ActionKind` variants in `aiagent.basic.v1`.
pub fn project_surface(
    surface: &CanonicalUiSurfaceV1,
) -> Result<ProjectedSurface, SurfaceProjectionError> {
    let node_map: BTreeMap<&str, &UiNodeV1> =
        surface.nodes.iter().map(|n| (n.id.as_str(), n)).collect();
    let action_map: BTreeMap<&str, ProjectedActionBinding> = surface
        .actions
        .iter()
        .map(|a| (a.id.as_str(), to_action_binding(surface, a)))
        .collect();

    let mut visited = BTreeSet::new();
    let root = project_node_recursive(
        &surface.root,
        &node_map,
        &action_map,
        surface.data_model.as_ref(),
        &mut visited,
    )?;

    Ok(ProjectedSurface {
        surface_id: surface.surface_id.clone(),
        revision: surface.revision,
        title: surface.title.clone(),
        fallback_text: surface.fallback_text.clone(),
        z_index: TrustedShellViewModel::clamp_generated_surface_z_index(100),
        root,
        actions: action_map.into_values().collect(),
    })
}

fn to_action_binding(
    surface: &CanonicalUiSurfaceV1,
    action: &UiActionV1,
) -> ProjectedActionBinding {
    ProjectedActionBinding {
        surface_id: surface.surface_id.clone(),
        revision: surface.revision,
        action_id: action.id.clone(),
        kind: action.kind,
        label: action.label.clone(),
        target: action.target.clone(),
        tool_key: action.tool_key.clone(),
        requires_confirmation: action.requires_confirmation.unwrap_or(false),
        defaults: action.defaults.clone(),
    }
}

fn project_node_recursive(
    node_id: &str,
    node_map: &BTreeMap<&str, &UiNodeV1>,
    action_map: &BTreeMap<&str, ProjectedActionBinding>,
    data_model: Option<&Map<String, Value>>,
    visited: &mut BTreeSet<String>,
) -> Result<ProjectedNode, SurfaceProjectionError> {
    if !visited.insert(node_id.to_string()) {
        return Err(SurfaceProjectionError::CycleDetected(node_id.to_string()));
    }
    let node = node_map
        .get(node_id)
        .copied()
        .ok_or_else(|| SurfaceProjectionError::MissingRoot(node_id.to_string()))?;

    let raw_props = node.props.as_ref();
    let action_intent = raw_props
        .and_then(|p| p.get("actionId"))
        .and_then(Value::as_str)
        .and_then(|aid| action_map.get(aid).cloned());

    let (semantic_role, aria_label, props) = project_props(node.kind, raw_props, data_model);

    let mut children = Vec::new();
    if let Some(child_ids) = &node.children {
        for cid in child_ids {
            if !node_map.contains_key(cid.as_str()) {
                return Err(SurfaceProjectionError::DanglingChildRef {
                    parent_id: node.id.clone(),
                    child_id: cid.clone(),
                });
            }
            children.push(project_node_recursive(
                cid, node_map, action_map, data_model, visited,
            )?);
        }
    }

    Ok(ProjectedNode {
        id: node.id.clone(),
        component_type: node.kind,
        semantic_role,
        aria_label,
        props,
        action_intent,
        children,
    })
}

fn prop_str<'a>(props: Option<&'a Map<String, Value>>, key: &str) -> Option<&'a str> {
    props.and_then(|p| p.get(key)).and_then(Value::as_str)
}

fn prop_bool(props: Option<&Map<String, Value>>, key: &str) -> Option<bool> {
    props.and_then(|p| p.get(key)).and_then(Value::as_bool)
}

fn prop_f64(props: Option<&Map<String, Value>>, key: &str) -> Option<f64> {
    props.and_then(|p| p.get(key)).and_then(Value::as_f64)
}

fn prop_u64(props: Option<&Map<String, Value>>, key: &str) -> Option<u64> {
    props.and_then(|p| p.get(key)).and_then(Value::as_u64)
}

fn resolve_prop_or_binding<'a>(
    props: Option<&'a Map<String, Value>>,
    data_model: Option<&'a Map<String, Value>>,
    direct_key: &str,
) -> Option<&'a Value> {
    if let Some(binding_path) = prop_str(props, "binding")
        && let Some(bound) = resolve_binding(data_model, binding_path)
    {
        return Some(bound);
    }
    props.and_then(|p| p.get(direct_key))
}

fn project_props(
    kind: ComponentKind,
    props: Option<&Map<String, Value>>,
    data_model: Option<&Map<String, Value>>,
) -> (SemanticRole, Option<String>, ProjectedProps) {
    match kind {
        ComponentKind::Text => {
            let text = resolve_prop_or_binding(props, data_model, "text")
                .map(value_to_display_string)
                .unwrap_or_default();
            let variant = prop_str(props, "variant").unwrap_or("body").to_string();
            let align = prop_str(props, "align").unwrap_or("start").to_string();
            let truncate = prop_bool(props, "truncate").unwrap_or(false);
            let role = if variant == "heading" || variant == "subheading" {
                SemanticRole::Heading
            } else {
                SemanticRole::Text
            };
            (
                role,
                None,
                ProjectedProps::Text {
                    text,
                    variant,
                    align,
                    truncate,
                },
            )
        }
        ComponentKind::RichText => {
            let md = resolve_prop_or_binding(props, data_model, "markdown")
                .map(value_to_display_string)
                .unwrap_or_default();
            let max_preview_chars = prop_u64(props, "maxPreviewChars").map(|v| v as usize);
            let truncated = match max_preview_chars {
                Some(limit) if md.chars().count() > limit => {
                    md.chars().take(limit).collect::<String>()
                }
                _ => md.clone(),
            };
            let markdown_blocks = parse_markdown(&truncated);
            (
                SemanticRole::Article,
                None,
                ProjectedProps::RichText {
                    markdown_blocks,
                    raw_text_preview: truncated,
                    max_preview_chars,
                },
            )
        }
        ComponentKind::Column => (
            SemanticRole::Group,
            None,
            ProjectedProps::Column {
                gap: prop_str(props, "gap").unwrap_or("sm").to_string(),
                align: prop_str(props, "align").unwrap_or("stretch").to_string(),
                padding: prop_str(props, "padding").unwrap_or("none").to_string(),
            },
        ),
        ComponentKind::Row => (
            SemanticRole::Group,
            None,
            ProjectedProps::Row {
                gap: prop_str(props, "gap").unwrap_or("sm").to_string(),
                align: prop_str(props, "align").unwrap_or("center").to_string(),
                justify: prop_str(props, "justify").unwrap_or("start").to_string(),
                wrap: prop_bool(props, "wrap").unwrap_or(false),
                padding: prop_str(props, "padding").unwrap_or("none").to_string(),
            },
        ),
        ComponentKind::Grid => (
            SemanticRole::Group,
            None,
            ProjectedProps::Grid {
                columns: prop_u64(props, "columns").unwrap_or(1).clamp(1, 12) as u32,
                gap: prop_str(props, "gap").unwrap_or("md").to_string(),
                padding: prop_str(props, "padding").unwrap_or("none").to_string(),
            },
        ),
        ComponentKind::Divider => {
            let label = prop_str(props, "label").map(ToString::to_string);
            (
                SemanticRole::Separator,
                label.clone(),
                ProjectedProps::Divider {
                    orientation: prop_str(props, "orientation")
                        .unwrap_or("horizontal")
                        .to_string(),
                    label,
                },
            )
        }
        ComponentKind::Card => {
            let title = prop_str(props, "title").map(ToString::to_string);
            let subtitle = prop_str(props, "subtitle").map(ToString::to_string);
            (
                SemanticRole::Region,
                title.clone(),
                ProjectedProps::Card {
                    title,
                    subtitle,
                    variant: prop_str(props, "variant").unwrap_or("default").to_string(),
                    padding: prop_str(props, "padding").unwrap_or("md").to_string(),
                },
            )
        }
        ComponentKind::Image => {
            let artifact_ref = prop_str(props, "artifactRef")
                .unwrap_or_default()
                .to_string();
            let alt = prop_str(props, "alt").unwrap_or_default().to_string();
            (
                SemanticRole::Image,
                Some(alt.clone()),
                ProjectedProps::Image {
                    artifact_ref,
                    alt,
                    width_px: prop_u64(props, "widthPx").map(|v| v as u32),
                    height_px: prop_u64(props, "heightPx").map(|v| v as u32),
                    fit: prop_str(props, "fit").unwrap_or("contain").to_string(),
                },
            )
        }
        ComponentKind::Badge => {
            let label = resolve_prop_or_binding(props, data_model, "label")
                .map(value_to_display_string)
                .unwrap_or_default();
            let tone = prop_str(props, "tone").unwrap_or("neutral").to_string();
            (
                SemanticRole::Status,
                Some(label.clone()),
                ProjectedProps::Badge { label, tone },
            )
        }
        ComponentKind::Progress => {
            let indeterminate = prop_bool(props, "indeterminate").unwrap_or(false);
            let max = prop_f64(props, "max").unwrap_or(100.0).max(f64::EPSILON);
            let value = resolve_prop_or_binding(props, data_model, "value").and_then(Value::as_f64);
            let ratio = if indeterminate {
                None
            } else {
                value.map(|v| (v / max).clamp(0.0, 1.0) as f32)
            };
            let label = prop_str(props, "label").map(ToString::to_string);
            (
                SemanticRole::Progressbar,
                label.clone(),
                ProjectedProps::Progress {
                    value,
                    max,
                    ratio,
                    label,
                    indeterminate,
                },
            )
        }
        ComponentKind::Table => {
            let columns: Vec<ProjectedTableColumn> = props
                .and_then(|p| p.get("columns"))
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|c| {
                            let obj = c.as_object()?;
                            Some(ProjectedTableColumn {
                                key: obj.get("key")?.as_str()?.to_string(),
                                label: obj.get("label")?.as_str()?.to_string(),
                                align: obj
                                    .get("align")
                                    .and_then(Value::as_str)
                                    .unwrap_or("start")
                                    .to_string(),
                            })
                        })
                        .collect()
                })
                .unwrap_or_default();
            let rows_val = resolve_prop_or_binding(props, data_model, "rows");
            let rows: Vec<BTreeMap<String, String>> = rows_val
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|row| {
                            let obj = row.as_object()?;
                            let mut map = BTreeMap::new();
                            for (k, v) in obj {
                                map.insert(k.clone(), value_to_display_string(v));
                            }
                            Some(map)
                        })
                        .collect()
                })
                .unwrap_or_default();
            let caption = prop_str(props, "caption").map(ToString::to_string);
            (
                SemanticRole::Table,
                caption.clone(),
                ProjectedProps::Table {
                    columns,
                    rows,
                    page_size: prop_u64(props, "pageSize").map(|v| v as usize),
                    caption,
                },
            )
        }
        ComponentKind::Chart => {
            let chart_type = prop_str(props, "chartType").unwrap_or("bar").to_string();
            let title = prop_str(props, "title").map(ToString::to_string);
            let x_label = prop_str(props, "xLabel").map(ToString::to_string);
            let y_label = prop_str(props, "yLabel").map(ToString::to_string);
            let series_val = resolve_prop_or_binding(props, data_model, "series");
            let series: Vec<ProjectedChartSeries> = series_val
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|s| {
                            let obj = s.as_object()?;
                            let name = obj
                                .get("name")
                                .and_then(Value::as_str)
                                .unwrap_or("Series")
                                .to_string();
                            let points = obj
                                .get("points")
                                .and_then(Value::as_array)
                                .map(|pts| {
                                    pts.iter()
                                        .filter_map(|pt| {
                                            let pobj = pt.as_object()?;
                                            let x = pobj
                                                .get("x")
                                                .map(value_to_display_string)
                                                .unwrap_or_default();
                                            let y = pobj.get("y").and_then(Value::as_f64)?;
                                            Some(ProjectedChartPoint { x, y })
                                        })
                                        .collect()
                                })
                                .unwrap_or_default();
                            Some(ProjectedChartSeries { name, points })
                        })
                        .collect()
                })
                .unwrap_or_default();
            (
                SemanticRole::Figure,
                title.clone(),
                ProjectedProps::Chart {
                    chart_type,
                    title,
                    x_label,
                    y_label,
                    series,
                },
            )
        }
        ComponentKind::Button => {
            let label = prop_str(props, "label").unwrap_or_default().to_string();
            (
                SemanticRole::Button,
                Some(label.clone()),
                ProjectedProps::Button {
                    label,
                    variant: prop_str(props, "variant")
                        .unwrap_or("secondary")
                        .to_string(),
                    disabled: prop_bool(props, "disabled").unwrap_or(false),
                },
            )
        }
        ComponentKind::Toggle => {
            let label = prop_str(props, "label").unwrap_or_default().to_string();
            let checked = resolve_prop_or_binding(props, data_model, "checked")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            (
                SemanticRole::Switch,
                Some(label.clone()),
                ProjectedProps::Toggle {
                    label,
                    checked,
                    disabled: prop_bool(props, "disabled").unwrap_or(false),
                },
            )
        }
        ComponentKind::Select => {
            let label = prop_str(props, "label").unwrap_or_default().to_string();
            let options: Vec<ProjectedSelectOption> = props
                .and_then(|p| p.get("options"))
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|opt| {
                            let obj = opt.as_object()?;
                            Some(ProjectedSelectOption {
                                value: obj.get("value")?.as_str()?.to_string(),
                                label: obj.get("label")?.as_str()?.to_string(),
                            })
                        })
                        .collect()
                })
                .unwrap_or_default();
            let selected_value = resolve_prop_or_binding(props, data_model, "value")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .or_else(|| options.first().map(|o| o.value.clone()));
            (
                SemanticRole::Combobox,
                Some(label.clone()),
                ProjectedProps::Select {
                    label,
                    options,
                    selected_value,
                    disabled: prop_bool(props, "disabled").unwrap_or(false),
                },
            )
        }
        ComponentKind::TextInput => {
            let label = prop_str(props, "label").unwrap_or_default().to_string();
            let value = resolve_prop_or_binding(props, data_model, "value")
                .map(value_to_display_string)
                .unwrap_or_default();
            (
                SemanticRole::Textbox,
                Some(label.clone()),
                ProjectedProps::TextInput {
                    label,
                    value,
                    placeholder: prop_str(props, "placeholder").map(ToString::to_string),
                    multiline: prop_bool(props, "multiline").unwrap_or(false),
                    max_length: prop_u64(props, "maxLength").map(|v| v as usize),
                    disabled: prop_bool(props, "disabled").unwrap_or(false),
                },
            )
        }
        ComponentKind::Form => {
            let title = prop_str(props, "title").map(ToString::to_string);
            (
                SemanticRole::Form,
                title.clone(),
                ProjectedProps::Form {
                    title,
                    submit_label: prop_str(props, "submitLabel")
                        .unwrap_or("Submit")
                        .to_string(),
                    gap: prop_str(props, "gap").unwrap_or("sm").to_string(),
                },
            )
        }
        ComponentKind::Tabs => {
            let tabs: Vec<ProjectedTabItem> = props
                .and_then(|p| p.get("tabs"))
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|t| {
                            let obj = t.as_object()?;
                            Some(ProjectedTabItem {
                                id: obj.get("id")?.as_str()?.to_string(),
                                label: obj.get("label")?.as_str()?.to_string(),
                            })
                        })
                        .collect()
                })
                .unwrap_or_default();
            let active_tab_id = prop_str(props, "activeTabId")
                .map(ToString::to_string)
                .or_else(|| tabs.first().map(|t| t.id.clone()));
            (
                SemanticRole::Tablist,
                Some("Tabs".to_string()),
                ProjectedProps::Tabs {
                    tabs,
                    active_tab_id,
                },
            )
        }
        ComponentKind::Error => {
            let title = prop_str(props, "title").map(ToString::to_string);
            let message = prop_str(props, "message").unwrap_or_default().to_string();
            (
                SemanticRole::Alert,
                title.clone().or_else(|| Some(message.clone())),
                ProjectedProps::Error {
                    title,
                    message,
                    code: prop_str(props, "code").map(ToString::to_string),
                    recoverable: prop_bool(props, "recoverable").unwrap_or(false),
                },
            )
        }
    }
}
