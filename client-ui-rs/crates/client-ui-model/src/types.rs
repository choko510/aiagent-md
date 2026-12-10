use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::fmt;

pub const SCHEMA_VERSION: i64 = 1;
pub const CATALOG_ID: &str = "aiagent.basic.v1";

pub const MAX_SNAPSHOT_BYTES_UTF8: usize = 262_144;
pub const MAX_NODES: usize = 256;
pub const MAX_DEPTH: usize = 16;
pub const MAX_CHILDREN_PER_NODE: usize = 64;
pub const MAX_STRING_BYTES_UTF8: usize = 8_192;
pub const MAX_DATA_MODEL_BYTES_UTF8: usize = 262_144;
pub const MAX_TABLE_ROWS: usize = 500;
pub const MAX_CHART_POINTS: usize = 1000;
pub const MAX_ACTIONS: usize = 64;

pub const MAX_ACTIVE_SURFACES: usize = 16;
pub const MAX_GLOBAL_QUEUED_UPDATES: usize = 32;
pub const MAX_AGGREGATE_UPDATES_PER_SEC: usize = 30;
pub const MIN_SURFACE_UPDATE_INTERVAL_MS: u64 = 100;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[allow(non_camel_case_types)]
pub enum RejectCode {
    INVALID_JSON,
    PAYLOAD_TOO_LARGE,
    DUPLICATE_JSON_KEY,
    NON_FINITE_NUMBER,
    INVALID_SCHEMA_VERSION,
    UNKNOWN_CATALOG,
    INVALID_SURFACE_META,
    FORBIDDEN_AUTHORITY_CLAIM,
    SPOOFED_PROTECTED_CONTROL,
    UNKNOWN_NODE_KIND,
    UNKNOWN_FIELD,
    INVALID_PROPS,
    DUPLICATE_NODE_ID,
    MISSING_ROOT,
    DANGLING_NODE_REF,
    UNREACHABLE_NODE,
    CYCLE_DETECTED,
    SHARED_PARENT_FORBIDDEN,
    MAX_DEPTH_EXCEEDED,
    MAX_NODES_EXCEEDED,
    MAX_CHILDREN_EXCEEDED,
    STRING_TOO_LARGE,
    DATA_MODEL_TOO_LARGE,
    ROWS_LIMIT_EXCEEDED,
    POINTS_LIMIT_EXCEEDED,
    UNSAFE_RESOURCE_REF,
    UNSAFE_BINDING_PATH,
    UNSAFE_CONTROL_CHAR,
    HTML_INJECTION_FORBIDDEN,
    THEME_INVALID_MANIFEST,
    THEME_CONTRAST_TOO_LOW,
    THEME_EXTERNAL_URL_FORBIDDEN,
    THEME_PROTECTED_SHELL_VIOLATION,
    INVALID_ACTION_INTENT,
    INVALID_STREAM_PATCH,
    DUPLICATE_STREAM_SEQ,
    OUT_OF_ORDER_STREAM_SEQ,
    BASE_REVISION_MISMATCH,
    MAX_ACTIVE_SURFACES_EXCEEDED,
    QUEUE_OVERFLOW,
}

impl RejectCode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::INVALID_JSON => "INVALID_JSON",
            Self::PAYLOAD_TOO_LARGE => "PAYLOAD_TOO_LARGE",
            Self::DUPLICATE_JSON_KEY => "DUPLICATE_JSON_KEY",
            Self::NON_FINITE_NUMBER => "NON_FINITE_NUMBER",
            Self::INVALID_SCHEMA_VERSION => "INVALID_SCHEMA_VERSION",
            Self::UNKNOWN_CATALOG => "UNKNOWN_CATALOG",
            Self::INVALID_SURFACE_META => "INVALID_SURFACE_META",
            Self::FORBIDDEN_AUTHORITY_CLAIM => "FORBIDDEN_AUTHORITY_CLAIM",
            Self::SPOOFED_PROTECTED_CONTROL => "SPOOFED_PROTECTED_CONTROL",
            Self::UNKNOWN_NODE_KIND => "UNKNOWN_NODE_KIND",
            Self::UNKNOWN_FIELD => "UNKNOWN_FIELD",
            Self::INVALID_PROPS => "INVALID_PROPS",
            Self::DUPLICATE_NODE_ID => "DUPLICATE_NODE_ID",
            Self::MISSING_ROOT => "MISSING_ROOT",
            Self::DANGLING_NODE_REF => "DANGLING_NODE_REF",
            Self::UNREACHABLE_NODE => "UNREACHABLE_NODE",
            Self::CYCLE_DETECTED => "CYCLE_DETECTED",
            Self::SHARED_PARENT_FORBIDDEN => "SHARED_PARENT_FORBIDDEN",
            Self::MAX_DEPTH_EXCEEDED => "MAX_DEPTH_EXCEEDED",
            Self::MAX_NODES_EXCEEDED => "MAX_NODES_EXCEEDED",
            Self::MAX_CHILDREN_EXCEEDED => "MAX_CHILDREN_EXCEEDED",
            Self::STRING_TOO_LARGE => "STRING_TOO_LARGE",
            Self::DATA_MODEL_TOO_LARGE => "DATA_MODEL_TOO_LARGE",
            Self::ROWS_LIMIT_EXCEEDED => "ROWS_LIMIT_EXCEEDED",
            Self::POINTS_LIMIT_EXCEEDED => "POINTS_LIMIT_EXCEEDED",
            Self::UNSAFE_RESOURCE_REF => "UNSAFE_RESOURCE_REF",
            Self::UNSAFE_BINDING_PATH => "UNSAFE_BINDING_PATH",
            Self::UNSAFE_CONTROL_CHAR => "UNSAFE_CONTROL_CHAR",
            Self::HTML_INJECTION_FORBIDDEN => "HTML_INJECTION_FORBIDDEN",
            Self::THEME_INVALID_MANIFEST => "THEME_INVALID_MANIFEST",
            Self::THEME_CONTRAST_TOO_LOW => "THEME_CONTRAST_TOO_LOW",
            Self::THEME_EXTERNAL_URL_FORBIDDEN => "THEME_EXTERNAL_URL_FORBIDDEN",
            Self::THEME_PROTECTED_SHELL_VIOLATION => "THEME_PROTECTED_SHELL_VIOLATION",
            Self::INVALID_ACTION_INTENT => "INVALID_ACTION_INTENT",
            Self::INVALID_STREAM_PATCH => "INVALID_STREAM_PATCH",
            Self::DUPLICATE_STREAM_SEQ => "DUPLICATE_STREAM_SEQ",
            Self::OUT_OF_ORDER_STREAM_SEQ => "OUT_OF_ORDER_STREAM_SEQ",
            Self::BASE_REVISION_MISMATCH => "BASE_REVISION_MISMATCH",
            Self::MAX_ACTIVE_SURFACES_EXCEEDED => "MAX_ACTIVE_SURFACES_EXCEEDED",
            Self::QUEUE_OVERFLOW => "QUEUE_OVERFLOW",
        }
    }

    pub fn from_code_str(s: &str) -> Option<Self> {
        match s {
            "INVALID_JSON" => Some(Self::INVALID_JSON),
            "PAYLOAD_TOO_LARGE" => Some(Self::PAYLOAD_TOO_LARGE),
            "DUPLICATE_JSON_KEY" => Some(Self::DUPLICATE_JSON_KEY),
            "NON_FINITE_NUMBER" => Some(Self::NON_FINITE_NUMBER),
            "INVALID_SCHEMA_VERSION" => Some(Self::INVALID_SCHEMA_VERSION),
            "UNKNOWN_CATALOG" => Some(Self::UNKNOWN_CATALOG),
            "INVALID_SURFACE_META" => Some(Self::INVALID_SURFACE_META),
            "FORBIDDEN_AUTHORITY_CLAIM" => Some(Self::FORBIDDEN_AUTHORITY_CLAIM),
            "SPOOFED_PROTECTED_CONTROL" => Some(Self::SPOOFED_PROTECTED_CONTROL),
            "UNKNOWN_NODE_KIND" => Some(Self::UNKNOWN_NODE_KIND),
            "UNKNOWN_FIELD" => Some(Self::UNKNOWN_FIELD),
            "INVALID_PROPS" => Some(Self::INVALID_PROPS),
            "DUPLICATE_NODE_ID" => Some(Self::DUPLICATE_NODE_ID),
            "MISSING_ROOT" => Some(Self::MISSING_ROOT),
            "DANGLING_NODE_REF" => Some(Self::DANGLING_NODE_REF),
            "UNREACHABLE_NODE" => Some(Self::UNREACHABLE_NODE),
            "CYCLE_DETECTED" => Some(Self::CYCLE_DETECTED),
            "SHARED_PARENT_FORBIDDEN" => Some(Self::SHARED_PARENT_FORBIDDEN),
            "MAX_DEPTH_EXCEEDED" => Some(Self::MAX_DEPTH_EXCEEDED),
            "MAX_NODES_EXCEEDED" => Some(Self::MAX_NODES_EXCEEDED),
            "MAX_CHILDREN_EXCEEDED" => Some(Self::MAX_CHILDREN_EXCEEDED),
            "STRING_TOO_LARGE" => Some(Self::STRING_TOO_LARGE),
            "DATA_MODEL_TOO_LARGE" => Some(Self::DATA_MODEL_TOO_LARGE),
            "ROWS_LIMIT_EXCEEDED" => Some(Self::ROWS_LIMIT_EXCEEDED),
            "POINTS_LIMIT_EXCEEDED" => Some(Self::POINTS_LIMIT_EXCEEDED),
            "UNSAFE_RESOURCE_REF" => Some(Self::UNSAFE_RESOURCE_REF),
            "UNSAFE_BINDING_PATH" => Some(Self::UNSAFE_BINDING_PATH),
            "UNSAFE_CONTROL_CHAR" => Some(Self::UNSAFE_CONTROL_CHAR),
            "HTML_INJECTION_FORBIDDEN" => Some(Self::HTML_INJECTION_FORBIDDEN),
            "THEME_INVALID_MANIFEST" => Some(Self::THEME_INVALID_MANIFEST),
            "THEME_CONTRAST_TOO_LOW" => Some(Self::THEME_CONTRAST_TOO_LOW),
            "THEME_EXTERNAL_URL_FORBIDDEN" => Some(Self::THEME_EXTERNAL_URL_FORBIDDEN),
            "THEME_PROTECTED_SHELL_VIOLATION" => Some(Self::THEME_PROTECTED_SHELL_VIOLATION),
            "INVALID_ACTION_INTENT" => Some(Self::INVALID_ACTION_INTENT),
            "INVALID_STREAM_PATCH" => Some(Self::INVALID_STREAM_PATCH),
            "DUPLICATE_STREAM_SEQ" => Some(Self::DUPLICATE_STREAM_SEQ),
            "OUT_OF_ORDER_STREAM_SEQ" => Some(Self::OUT_OF_ORDER_STREAM_SEQ),
            "BASE_REVISION_MISMATCH" => Some(Self::BASE_REVISION_MISMATCH),
            "MAX_ACTIVE_SURFACES_EXCEEDED" => Some(Self::MAX_ACTIVE_SURFACES_EXCEEDED),
            "QUEUE_OVERFLOW" => Some(Self::QUEUE_OVERFLOW),
            _ => None,
        }
    }
}

impl fmt::Display for RejectCode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ComponentKind {
    Text,
    RichText,
    Column,
    Row,
    Grid,
    Divider,
    Card,
    Image,
    Badge,
    Progress,
    Table,
    Chart,
    Button,
    Toggle,
    Select,
    TextInput,
    Form,
    Tabs,
    Error,
}

impl ComponentKind {
    pub const ALL: [ComponentKind; 19] = [
        Self::Text,
        Self::RichText,
        Self::Column,
        Self::Row,
        Self::Grid,
        Self::Divider,
        Self::Card,
        Self::Image,
        Self::Badge,
        Self::Progress,
        Self::Table,
        Self::Chart,
        Self::Button,
        Self::Toggle,
        Self::Select,
        Self::TextInput,
        Self::Form,
        Self::Tabs,
        Self::Error,
    ];

    pub fn from_kind_str(s: &str) -> Option<Self> {
        match s {
            "Text" => Some(Self::Text),
            "RichText" => Some(Self::RichText),
            "Column" => Some(Self::Column),
            "Row" => Some(Self::Row),
            "Grid" => Some(Self::Grid),
            "Divider" => Some(Self::Divider),
            "Card" => Some(Self::Card),
            "Image" => Some(Self::Image),
            "Badge" => Some(Self::Badge),
            "Progress" => Some(Self::Progress),
            "Table" => Some(Self::Table),
            "Chart" => Some(Self::Chart),
            "Button" => Some(Self::Button),
            "Toggle" => Some(Self::Toggle),
            "Select" => Some(Self::Select),
            "TextInput" => Some(Self::TextInput),
            "Form" => Some(Self::Form),
            "Tabs" => Some(Self::Tabs),
            "Error" => Some(Self::Error),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Text => "Text",
            Self::RichText => "RichText",
            Self::Column => "Column",
            Self::Row => "Row",
            Self::Grid => "Grid",
            Self::Divider => "Divider",
            Self::Card => "Card",
            Self::Image => "Image",
            Self::Badge => "Badge",
            Self::Progress => "Progress",
            Self::Table => "Table",
            Self::Chart => "Chart",
            Self::Button => "Button",
            Self::Toggle => "Toggle",
            Self::Select => "Select",
            Self::TextInput => "TextInput",
            Self::Form => "Form",
            Self::Tabs => "Tabs",
            Self::Error => "Error",
        }
    }

    pub fn allows_children(self) -> bool {
        matches!(
            self,
            Self::Column | Self::Row | Self::Grid | Self::Card | Self::Form | Self::Tabs
        )
    }

    pub fn requires_props(self) -> bool {
        !matches!(self, Self::Column | Self::Row | Self::Divider | Self::Card)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ActionKind {
    LocalSelect,
    LocalToggle,
    ReadProjection,
    SubmitForm,
    ProposeToolIntent,
}

impl ActionKind {
    pub const ALL: [ActionKind; 5] = [
        Self::LocalSelect,
        Self::LocalToggle,
        Self::ReadProjection,
        Self::SubmitForm,
        Self::ProposeToolIntent,
    ];

    pub fn from_kind_str(s: &str) -> Option<Self> {
        match s {
            "LocalSelect" => Some(Self::LocalSelect),
            "LocalToggle" => Some(Self::LocalToggle),
            "ReadProjection" => Some(Self::ReadProjection),
            "SubmitForm" => Some(Self::SubmitForm),
            "ProposeToolIntent" => Some(Self::ProposeToolIntent),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::LocalSelect => "LocalSelect",
            Self::LocalToggle => "LocalToggle",
            Self::ReadProjection => "ReadProjection",
            Self::SubmitForm => "SubmitForm",
            Self::ProposeToolIntent => "ProposeToolIntent",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UiNodeV1 {
    pub id: String,
    pub kind: ComponentKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub children: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub props: Option<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UiActionV1 {
    pub id: String,
    pub kind: ActionKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_key: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub requires_confirmation: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub defaults: Option<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CanonicalUiSurfaceV1 {
    pub schema_version: i64,
    pub catalog: String,
    pub surface_id: String,
    pub revision: i64,
    pub root: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    pub fallback_text: String,
    pub nodes: Vec<UiNodeV1>,
    pub actions: Vec<UiActionV1>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data_model: Option<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActionIntentV1 {
    pub surface_id: String,
    pub revision: i64,
    pub action_id: String,
    pub kind: ActionKind,
    pub idempotency_key: String,
    pub payload: Map<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum StreamPatchOp {
    ReplaceDataModel {
        #[serde(rename = "dataModel")]
        data_model: Map<String, Value>,
    },
    SetFallbackText {
        #[serde(rename = "fallbackText")]
        fallback_text: String,
    },
    UpdateNodeProps {
        #[serde(rename = "nodeId")]
        node_id: String,
        props: Map<String, Value>,
    },
    ReplaceNode {
        node: Value,
    },
    UpsertNode {
        node: Value,
    },
    RemoveNode {
        #[serde(rename = "nodeId")]
        node_id: String,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum StreamEnvelopeV1 {
    Snapshot {
        #[serde(rename = "surfaceId")]
        surface_id: String,
        seq: i64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        revision: Option<i64>,
        surface: Value,
    },
    Patch {
        #[serde(rename = "surfaceId")]
        surface_id: String,
        seq: i64,
        #[serde(rename = "baseRevision")]
        base_revision: i64,
        revision: i64,
        ops: Vec<Value>,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub struct SurfaceStreamState {
    pub surface_id: String,
    pub last_seq: Option<i64>,
    pub last_valid_surface: Option<CanonicalUiSurfaceV1>,
    pub needs_resync: bool,
    pub last_error_code: Option<RejectCode>,
}

impl SurfaceStreamState {
    pub fn new(surface_id: impl Into<String>) -> Self {
        Self {
            surface_id: surface_id.into(),
            last_seq: None,
            last_valid_surface: None,
            needs_resync: false,
            last_error_code: None,
        }
    }

    pub fn current_revision(&self) -> Option<i64> {
        self.last_valid_surface.as_ref().map(|s| s.revision)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StreamApplyResult {
    pub accepted: bool,
    pub surface_id: String,
    pub revision: Option<i64>,
    pub last_seq: Option<i64>,
    pub needs_resync: bool,
    pub reject_code: Option<RejectCode>,
    pub message: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidationResult<T> {
    pub valid: bool,
    pub reject_code: Option<RejectCode>,
    pub message: Option<String>,
    pub value: Option<T>,
}

impl<T> ValidationResult<T> {
    pub fn ok(value: T) -> Self {
        Self {
            valid: true,
            reject_code: None,
            message: None,
            value: Some(value),
        }
    }

    pub fn err(code: RejectCode, message: impl Into<String>) -> Self {
        Self {
            valid: false,
            reject_code: Some(code),
            message: Some(message.into()),
            value: None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThemeBase {
    Dark,
    Light,
    Oled,
    HighContrast,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThemeDensity {
    Compact,
    Comfortable,
    Spacious,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeTypographyV1 {
    pub font_family: String,
    pub base_font_size_px: f64,
    pub base_line_height: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeMotionV1 {
    pub reduced_motion: bool,
    pub transition_ms: i64,
    pub toast_duration_ms: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeOpacityV1 {
    pub surface: f64,
    pub elevated: f64,
    pub backdrop: f64,
    pub disabled: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeProtectedShellV1 {
    pub min_text_contrast_ratio: f64,
    pub min_focus_outline_width_px: f64,
    pub min_protected_button_font_size_px: f64,
    pub min_protected_button_opacity: f64,
    pub allow_hide_approval_or_stop: bool,
    pub allow_mutate_layout_shell: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeManifestV1 {
    pub schema_version: i64,
    pub id: String,
    pub name: String,
    pub base: ThemeBase,
    pub colors: BTreeMap<String, String>,
    pub radii: BTreeMap<String, f64>,
    pub spacing: BTreeMap<String, f64>,
    pub typography: ThemeTypographyV1,
    pub density: ThemeDensity,
    pub motion: ThemeMotionV1,
    pub opacity: ThemeOpacityV1,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub asset_refs: Option<BTreeMap<String, String>>,
    pub protected_shell: ThemeProtectedShellV1,
}
