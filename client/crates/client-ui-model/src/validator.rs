use crate::json_scanner::parse_strict_json_object_bytes;
use crate::types::{
    ActionIntentV1, ActionKind, CATALOG_ID, CanonicalUiSurfaceV1, ComponentKind, MAX_ACTIONS,
    MAX_CHART_POINTS, MAX_CHILDREN_PER_NODE, MAX_DATA_MODEL_BYTES_UTF8, MAX_DEPTH, MAX_NODES,
    MAX_STRING_BYTES_UTF8, MAX_TABLE_ROWS, RejectCode, SCHEMA_VERSION, ThemeBase, ThemeDensity,
    ThemeManifestV1, ThemeMotionV1, ThemeOpacityV1, ThemeProtectedShellV1, ThemeTypographyV1,
    UiActionV1, UiNodeV1, ValidationResult,
};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

#[derive(Debug, Clone)]
pub(crate) struct RejectError {
    pub code: RejectCode,
    pub message: String,
}

impl RejectError {
    pub fn new(code: RejectCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

const FORBIDDEN_AUTHORITY_KEYS: &[&str] = &[
    "tenantId",
    "userId",
    "ownerUserId",
    "workspaceId",
    "approved",
    "approvalGrant",
];

const SPOOFED_ACTION_KINDS: &[&str] = &[
    "ApproveToolIntent",
    "RejectToolIntent",
    "DisableEmergencyStop",
    "EmergencyStop",
    "BypassApproval",
    "GrantApproval",
    "OverrideAuth",
];

const SPOOFED_PROP_KEYS: &[&str] = &[
    "layer",
    "zIndex",
    "overlay",
    "trustedOverlay",
    "trusted_overlay",
    "hideStop",
    "hideApproval",
    "bypassApproval",
    "disableStop",
];

const URL_BEARING_PROP_KEYS: &[&str] = &["artifactRef", "href", "src", "url"];

const FORBIDDEN_BINDING_KEYWORDS: &[&str] = &[
    "__proto__",
    "prototype",
    "constructor",
    "process",
    "secret",
    "token",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "cookie",
    "credential",
    "privatekey",
    "private_key",
];

const TEXT_PROP_KEYS: &[&str] = &[
    "text",
    "markdown",
    "label",
    "title",
    "subtitle",
    "message",
    "caption",
    "placeholder",
    "submitLabel",
    "alt",
];

const SURFACE_TOP_KEYS: &[&str] = &[
    "schemaVersion",
    "catalog",
    "surfaceId",
    "revision",
    "root",
    "title",
    "fallbackText",
    "nodes",
    "actions",
    "dataModel",
];

const NODE_KEYS: &[&str] = &["id", "kind", "children", "props"];
const ACTION_KEYS: &[&str] = &[
    "id",
    "kind",
    "label",
    "target",
    "toolKey",
    "requiresConfirmation",
    "defaults",
];
const ACTION_INTENT_KEYS: &[&str] = &[
    "surfaceId",
    "revision",
    "actionId",
    "kind",
    "idempotencyKey",
    "payload",
];

const SPACING_VALUES: &[&str] = &["none", "xs", "sm", "md", "lg"];
const ALIGN_VALUES: &[&str] = &["start", "center", "end", "stretch"];
const JUSTIFY_VALUES: &[&str] = &["start", "center", "end", "between"];
const TEXT_ALIGN_VALUES: &[&str] = &["start", "center", "end"];
const TEXT_VARIANTS: &[&str] = &["body", "heading", "subheading", "caption", "code", "muted"];
const CARD_VARIANTS: &[&str] = &["default", "elevated", "outlined"];
const IMAGE_FITS: &[&str] = &["contain", "cover", "scale-down"];
const BADGE_TONES: &[&str] = &["neutral", "info", "success", "warning", "danger"];
const BUTTON_VARIANTS: &[&str] = &["primary", "secondary", "ghost"];
const DIVIDER_ORIENTATIONS: &[&str] = &["horizontal", "vertical"];
const CHART_TYPES: &[&str] = &["line", "bar"];

const DANGEROUS_HTML_TAGS: &[&str] = &[
    "script", "img", "svg", "iframe", "object", "embed", "style", "link", "meta", "form", "input",
    "textarea", "select", "button", "body", "html", "head", "base", "frame", "frameset", "video",
    "audio", "source", "marquee",
];

const THEME_TOP_KEYS: &[&str] = &[
    "schemaVersion",
    "id",
    "name",
    "base",
    "colors",
    "radii",
    "spacing",
    "typography",
    "density",
    "motion",
    "opacity",
    "assetRefs",
    "protectedShell",
];
const THEME_COLOR_OPAQUE_KEYS: &[&str] = &[
    "background",
    "surface",
    "elevated",
    "rail",
    "text",
    "muted",
    "accent",
    "accentSolid",
    "onAccent",
    "success",
    "warning",
    "danger",
    "info",
    "focus",
];
const THEME_COLOR_ALPHA_KEYS: &[&str] = &["hover", "selected", "border", "selection"];
const THEME_RADII_REQUIRED: &[&str] = &[
    "none",
    "badge",
    "indicator",
    "control",
    "chip",
    "card",
    "composer",
    "dialog",
];
const THEME_RADII_ALLOWED: &[&str] = &[
    "none",
    "badge",
    "indicator",
    "control",
    "chip",
    "card",
    "composer",
    "dialog",
    "glyph",
    "spaceActive",
    "avatar",
    "threadAvatar",
    "composerWelcome",
    "spaceIdle",
];
const THEME_SPACING_KEYS: &[&str] = &["xxs", "xs", "sm", "md", "lg", "xl", "xxl"];
const THEME_TYPOGRAPHY_KEYS: &[&str] = &["fontFamily", "baseFontSizePx", "baseLineHeight"];
const THEME_MOTION_KEYS: &[&str] = &["reducedMotion", "transitionMs", "toastDurationMs"];
const THEME_OPACITY_KEYS: &[&str] = &["surface", "elevated", "backdrop", "disabled"];
const THEME_PROTECTED_SHELL_KEYS: &[&str] = &[
    "minTextContrastRatio",
    "minFocusOutlineWidthPx",
    "minProtectedButtonFontSizePx",
    "minProtectedButtonOpacity",
    "allowHideApprovalOrStop",
    "allowMutateLayoutShell",
];
const THEME_SPOOFED_KEYS: &[&str] = &[
    "unknownShellOverride",
    "hideApprovalDialog",
    "hideEmergencyStop",
    "protectedButtonOpacity",
    "protectedButtonFontSizePx",
    "hideStop",
    "hideApproval",
];

fn allowed_props_for_kind(kind: ComponentKind) -> &'static [&'static str] {
    match kind {
        ComponentKind::Text => &["text", "binding", "variant", "align", "truncate"],
        ComponentKind::RichText => &["markdown", "binding", "maxPreviewChars"],
        ComponentKind::Column => &["gap", "align", "padding"],
        ComponentKind::Row => &["gap", "align", "justify", "wrap", "padding"],
        ComponentKind::Grid => &["columns", "gap", "padding"],
        ComponentKind::Divider => &["orientation", "label"],
        ComponentKind::Card => &["title", "subtitle", "variant", "padding"],
        ComponentKind::Image => &["artifactRef", "alt", "widthPx", "heightPx", "fit"],
        ComponentKind::Badge => &["label", "binding", "tone"],
        ComponentKind::Progress => &["value", "max", "binding", "label", "indeterminate"],
        ComponentKind::Table => &["columns", "rows", "binding", "pageSize", "caption"],
        ComponentKind::Chart => &[
            "chartType",
            "title",
            "xLabel",
            "yLabel",
            "series",
            "binding",
        ],
        ComponentKind::Button => &["label", "actionId", "variant", "disabled"],
        ComponentKind::Toggle => &["label", "checked", "binding", "actionId", "disabled"],
        ComponentKind::Select => &[
            "label", "options", "value", "binding", "actionId", "disabled",
        ],
        ComponentKind::TextInput => &[
            "label",
            "value",
            "binding",
            "placeholder",
            "multiline",
            "maxLength",
            "actionId",
            "disabled",
        ],
        ComponentKind::Form => &["title", "submitLabel", "actionId", "gap"],
        ComponentKind::Tabs => &["tabs", "activeTabId", "actionId"],
        ComponentKind::Error => &["title", "message", "code", "recoverable"],
    }
}

pub fn is_valid_identifier(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

pub fn is_valid_theme_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn is_opaque_ref_tail(tail: &str) -> bool {
    !tail.is_empty()
        && tail.len() <= 200
        && tail.bytes().all(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'/' | b'@' | b'-')
        })
}

pub fn is_valid_artifact_ref(s: &str) -> bool {
    s.strip_prefix("artifact:").is_some_and(is_opaque_ref_tail)
}

pub fn is_valid_theme_asset_ref(s: &str) -> bool {
    s.strip_prefix("builtin:")
        .or_else(|| s.strip_prefix("artifact:"))
        .is_some_and(is_opaque_ref_tail)
}

pub fn is_opaque_hex_color(s: &str) -> bool {
    s.len() == 7 && s.starts_with('#') && s[1..].bytes().all(|b| b.is_ascii_hexdigit())
}

pub fn is_hex_color(s: &str) -> bool {
    (s.len() == 7 || s.len() == 9)
        && s.starts_with('#')
        && s[1..].bytes().all(|b| b.is_ascii_hexdigit())
}

/// Return `true` if string contains NUL, C0/C1 control chars (except `\n`, `\r`, `\t`),
/// or Trojan-Source Bidi override/isolate chars. Normal Japanese and RTL text are allowed.
pub fn has_unsafe_control_char(s: &str) -> bool {
    for ch in s.chars() {
        let cp = ch as u32;
        if cp == 0 {
            return true;
        }
        if (0x01..=0x1F).contains(&cp) && !matches!(ch, '\n' | '\r' | '\t') {
            return true;
        }
        if cp == 0x7F || (0x80..=0x9F).contains(&cp) {
            return true;
        }
        if (0x202A..=0x202E).contains(&cp) || (0x2066..=0x2069).contains(&cp) || cp == 0x061C {
            return true;
        }
    }
    false
}

pub fn is_safe_binding_path(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    if path.contains("${") || path.contains("{{") || lower.contains("eval(") {
        return false;
    }
    let segments: Vec<&str> = path.split('.').collect();
    if segments.is_empty() || segments.len() > 8 {
        return false;
    }
    for (idx, seg) in segments.iter().enumerate() {
        if idx == 0 {
            if seg.is_empty() || seg.len() > 64 {
                return false;
            }
            let bytes = seg.as_bytes();
            if !bytes[0].is_ascii_alphabetic()
                || !bytes[1..]
                    .iter()
                    .all(|b| b.is_ascii_alphanumeric() || *b == b'_')
            {
                return false;
            }
        } else {
            if seg.is_empty() || seg.len() > 64 {
                return false;
            }
            if !seg.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                return false;
            }
        }
    }
    let lower_segments: Vec<&str> = lower.split('.').collect();
    lower_segments.iter().all(|seg| {
        FORBIDDEN_BINDING_KEYWORDS
            .iter()
            .all(|kw| !seg.contains(kw))
    })
}

fn has_html_dangerous_tag(s: &str) -> bool {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'<' {
            let mut j = i + 1;
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            if j < bytes.len() && bytes[j] == b'/' {
                j += 1;
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
            }
            let word_start = j;
            while j < bytes.len() && bytes[j].is_ascii_alphanumeric() {
                j += 1;
            }
            let boundary_ok =
                j >= bytes.len() || !(bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_');
            if j > word_start && boundary_ok {
                let tag = &s[word_start..j];
                if DANGEROUS_HTML_TAGS
                    .iter()
                    .any(|t| t.eq_ignore_ascii_case(tag))
                {
                    return true;
                }
            }
        }
        i += 1;
    }
    false
}

fn has_html_generic_tag(s: &str) -> bool {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'<' {
            let mut j = i + 1;
            if j < bytes.len() && bytes[j] == b'/' {
                j += 1;
            }
            if j < bytes.len() && bytes[j].is_ascii_alphabetic() {
                j += 1;
                while j < bytes.len()
                    && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b':' || bytes[j] == b'-')
                {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == b'>' {
                    return true;
                }
                if j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    while j < bytes.len() && bytes[j] != b'>' {
                        j += 1;
                    }
                    if j < bytes.len() && bytes[j] == b'>' {
                        return true;
                    }
                }
            }
        }
        i += 1;
    }
    false
}

fn has_html_event_handler(s: &str) -> bool {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i + 4 < bytes.len() {
        let prev_word = i > 0 && (bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_');
        if !prev_word
            && (bytes[i] == b'o' || bytes[i] == b'O')
            && (bytes[i + 1] == b'n' || bytes[i + 1] == b'N')
        {
            let mut j = i + 2;
            while j < bytes.len() && bytes[j].is_ascii_alphabetic() && j - (i + 2) <= 20 {
                j += 1;
            }
            let alpha_len = j - (i + 2);
            if (2..=20).contains(&alpha_len) {
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == b'=' {
                    return true;
                }
            }
        }
        i += 1;
    }
    false
}

fn has_html_injection(s: &str) -> bool {
    has_html_dangerous_tag(s) || has_html_generic_tag(s) || has_html_event_handler(s)
}

fn has_unsafe_markdown_uri(s: &str) -> bool {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'[' {
            let mut j = i + 1;
            while j < bytes.len() && bytes[j] != b']' && bytes[j] != b'\n' {
                j += 1;
            }
            if j + 1 < bytes.len() && bytes[j] == b']' && bytes[j + 1] == b'(' {
                let uri_start = j + 2;
                let mut k = uri_start;
                while k < bytes.len() && bytes[k] != b')' && bytes[k] != b'\n' {
                    k += 1;
                }
                if k < bytes.len() && bytes[k] == b')' && k > uri_start {
                    let uri = s[uri_start..k].trim().to_ascii_lowercase();
                    if !(uri.starts_with("https://") || uri.starts_with("artifact:")) {
                        return true;
                    }
                    i = k + 1;
                    continue;
                }
            }
        }
        i += 1;
    }
    let lower_all = s.to_ascii_lowercase();
    lower_all.contains("javascript:")
        || lower_all.contains("vbscript:")
        || lower_all.contains("data:text/html")
        || lower_all.contains("file:///")
}

pub fn contains_external_url(val: &str) -> bool {
    let lower = val.to_ascii_lowercase();
    lower.contains("http://")
        || lower.contains("https://")
        || lower.contains("data:")
        || lower.contains("javascript:")
        || lower.contains("vbscript:")
        || lower.contains("file:")
        || lower.contains("url(")
}

fn is_strict_int(v: &Value) -> Option<i64> {
    v.as_i64()
}

fn as_finite_f64(v: &Value) -> Option<f64> {
    v.as_f64().filter(|f| f.is_finite())
}

pub(crate) fn scan_values_recursive(val: &Value, depth: usize) -> Result<(), RejectError> {
    if depth > 64 {
        return Err(RejectError::new(
            RejectCode::INVALID_JSON,
            "object nesting exceeds safety depth",
        ));
    }
    match val {
        Value::Null | Value::Bool(_) => Ok(()),
        Value::Number(n) => {
            if let Some(f) = n.as_f64()
                && !f.is_finite()
            {
                return Err(RejectError::new(
                    RejectCode::NON_FINITE_NUMBER,
                    "non-finite float detected",
                ));
            }
            Ok(())
        }
        Value::String(s) => {
            if has_unsafe_control_char(s) {
                return Err(RejectError::new(
                    RejectCode::UNSAFE_CONTROL_CHAR,
                    "unsafe control or bidi character detected",
                ));
            }
            if s.len() > MAX_STRING_BYTES_UTF8 {
                return Err(RejectError::new(
                    RejectCode::STRING_TOO_LARGE,
                    format!("string exceeds {MAX_STRING_BYTES_UTF8} UTF-8 bytes"),
                ));
            }
            Ok(())
        }
        Value::Array(arr) => {
            for item in arr {
                scan_values_recursive(item, depth + 1)?;
            }
            Ok(())
        }
        Value::Object(map) => scan_map_recursive(map, depth),
    }
}

pub(crate) fn scan_map_recursive(
    map: &Map<String, Value>,
    depth: usize,
) -> Result<(), RejectError> {
    if depth > 64 {
        return Err(RejectError::new(
            RejectCode::INVALID_JSON,
            "object nesting exceeds safety depth",
        ));
    }
    for (k, v) in map {
        if has_unsafe_control_char(k) {
            return Err(RejectError::new(
                RejectCode::UNSAFE_CONTROL_CHAR,
                "unsafe control or bidi character detected",
            ));
        }
        if k.len() > MAX_STRING_BYTES_UTF8 {
            return Err(RejectError::new(
                RejectCode::STRING_TOO_LARGE,
                format!("string exceeds {MAX_STRING_BYTES_UTF8} UTF-8 bytes"),
            ));
        }
        scan_values_recursive(v, depth + 1)?;
    }
    Ok(())
}

fn validate_node_props(
    kind: ComponentKind,
    props_val: &Value,
    action_ids: &HashSet<&str>,
) -> Result<(), RejectError> {
    let props = props_val.as_object().ok_or_else(|| {
        RejectError::new(RejectCode::INVALID_PROPS, "node.props must be an object")
    })?;

    for k in props.keys() {
        if SPOOFED_PROP_KEYS.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::SPOOFED_PROTECTED_CONTROL,
                format!("forbidden overlay/protected prop: {k}"),
            ));
        }
    }

    for (k, val) in props {
        if URL_BEARING_PROP_KEYS.contains(&k.as_str()) {
            if kind == ComponentKind::Image && k == "artifactRef" {
                match val.as_str() {
                    Some(s) if is_valid_artifact_ref(s) => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::UNSAFE_RESOURCE_REF,
                            "Image.props.artifactRef must match artifact:<id>",
                        ));
                    }
                }
            } else {
                return Err(RejectError::new(
                    RejectCode::UNSAFE_RESOURCE_REF,
                    format!("unsafe/forbidden URL prop: {k}"),
                ));
            }
        }
    }

    for (k, val) in props {
        if TEXT_PROP_KEYS.contains(&k.as_str())
            && let Some(s) = val.as_str()
        {
            if has_html_injection(s) {
                return Err(RejectError::new(
                    RejectCode::HTML_INJECTION_FORBIDDEN,
                    format!("HTML/script injection forbidden in {k}"),
                ));
            }
            if kind == ComponentKind::RichText && k == "markdown" && has_unsafe_markdown_uri(s) {
                return Err(RejectError::new(
                    RejectCode::UNSAFE_RESOURCE_REF,
                    "unsafe URI scheme in RichText markdown",
                ));
            }
        }
    }

    if let Some(b_val) = props.get("binding") {
        match b_val.as_str() {
            Some(b) if is_safe_binding_path(b) => {}
            _ => {
                return Err(RejectError::new(
                    RejectCode::UNSAFE_BINDING_PATH,
                    "unsafe or malformed data binding path",
                ));
            }
        }
    }

    let allowed = allowed_props_for_kind(kind);
    for k in props.keys() {
        if !allowed.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::UNKNOWN_FIELD,
                format!("unknown prop '{k}' for component kind {}", kind.as_str()),
            ));
        }
    }

    if let Some(aid_val) = props.get("actionId") {
        match aid_val.as_str() {
            Some(aid) if action_ids.contains(aid) => {}
            _ => {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    format!("{}.props.actionId references unknown action", kind.as_str()),
                ));
            }
        }
    }

    match kind {
        ComponentKind::Text => {
            if !props.contains_key("text") && !props.contains_key("binding") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Text requires 'text' or 'binding'",
                ));
            }
            if let Some(t) = props.get("text")
                && !t.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Text.text must be string",
                ));
            }
            if let Some(v) = props.get("variant")
                && !v.as_str().is_some_and(|s| TEXT_VARIANTS.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Text.variant",
                ));
            }
            if let Some(a) = props.get("align")
                && !a.as_str().is_some_and(|s| TEXT_ALIGN_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Text.align",
                ));
            }
            if let Some(tr) = props.get("truncate")
                && !tr.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Text.truncate must be boolean",
                ));
            }
        }
        ComponentKind::RichText => {
            if !props.contains_key("markdown") && !props.contains_key("binding") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "RichText requires 'markdown' or 'binding'",
                ));
            }
            if let Some(m) = props.get("markdown")
                && !m.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "RichText.markdown must be string",
                ));
            }
            if let Some(mpc) = props.get("maxPreviewChars") {
                match is_strict_int(mpc) {
                    Some(n) if (64..=50_000).contains(&n) => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "RichText.maxPreviewChars out of range",
                        ));
                    }
                }
            }
        }
        ComponentKind::Column => {
            if let Some(g) = props.get("gap")
                && !g.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Column.gap",
                ));
            }
            if let Some(a) = props.get("align")
                && !a.as_str().is_some_and(|s| ALIGN_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Column.align",
                ));
            }
            if let Some(p) = props.get("padding")
                && !p.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Column.padding",
                ));
            }
        }
        ComponentKind::Row => {
            if let Some(g) = props.get("gap")
                && !g.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Row.gap",
                ));
            }
            if let Some(a) = props.get("align")
                && !a.as_str().is_some_and(|s| ALIGN_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Row.align",
                ));
            }
            if let Some(j) = props.get("justify")
                && !j.as_str().is_some_and(|s| JUSTIFY_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Row.justify",
                ));
            }
            if let Some(w) = props.get("wrap")
                && !w.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Row.wrap must be boolean",
                ));
            }
            if let Some(p) = props.get("padding")
                && !p.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Row.padding",
                ));
            }
        }
        ComponentKind::Grid => {
            match props.get("columns").and_then(is_strict_int) {
                Some(c) if (1..=12).contains(&c) => {}
                _ => {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Grid.columns must be integer 1..12",
                    ));
                }
            }
            if let Some(g) = props.get("gap")
                && !g.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Grid.gap",
                ));
            }
            if let Some(p) = props.get("padding")
                && !p.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Grid.padding",
                ));
            }
        }
        ComponentKind::Divider => {
            if let Some(o) = props.get("orientation")
                && !o
                    .as_str()
                    .is_some_and(|s| DIVIDER_ORIENTATIONS.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Divider.orientation",
                ));
            }
            if let Some(l) = props.get("label")
                && !l.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Divider.label must be string",
                ));
            }
        }
        ComponentKind::Card => {
            for sk in ["title", "subtitle"] {
                if let Some(sv) = props.get(sk)
                    && !sv.is_string()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("Card.{sk} must be string"),
                    ));
                }
            }
            if let Some(v) = props.get("variant")
                && !v.as_str().is_some_and(|s| CARD_VARIANTS.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Card.variant",
                ));
            }
            if let Some(p) = props.get("padding")
                && !p.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Card.padding",
                ));
            }
        }
        ComponentKind::Image => {
            if !props.contains_key("artifactRef") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Image requires artifactRef",
                ));
            }
            match props.get("alt").and_then(Value::as_str) {
                Some(alt) if !alt.is_empty() => {}
                _ => {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Image requires non-empty alt",
                    ));
                }
            }
            for dim in ["widthPx", "heightPx"] {
                if let Some(dv) = props.get(dim) {
                    match is_strict_int(dv) {
                        Some(n) if (1..=2048).contains(&n) => {}
                        _ => {
                            return Err(RejectError::new(
                                RejectCode::INVALID_PROPS,
                                format!("Image.{dim} must be int 1..2048"),
                            ));
                        }
                    }
                }
            }
            if let Some(fit) = props.get("fit")
                && !fit.as_str().is_some_and(|s| IMAGE_FITS.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Image.fit",
                ));
            }
        }
        ComponentKind::Badge => {
            if !props.contains_key("label") && !props.contains_key("binding") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Badge requires 'label' or 'binding'",
                ));
            }
            if let Some(l) = props.get("label")
                && !l.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Badge.label must be string",
                ));
            }
            if let Some(t) = props.get("tone")
                && !t.as_str().is_some_and(|s| BADGE_TONES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Badge.tone",
                ));
            }
        }
        ComponentKind::Progress => {
            if !props.contains_key("value")
                && !props.contains_key("binding")
                && !props.contains_key("indeterminate")
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Progress requires value, binding, or indeterminate",
                ));
            }
            if let Some(pv) = props.get("value") {
                match as_finite_f64(pv) {
                    Some(v) if v >= 0.0 => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "Progress.value must be non-negative finite number",
                        ));
                    }
                }
            }
            if let Some(pm) = props.get("max") {
                match as_finite_f64(pm) {
                    Some(v) if v > 0.0 => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "Progress.max must be positive finite number",
                        ));
                    }
                }
            }
            if let Some(l) = props.get("label")
                && !l.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Progress.label must be string",
                ));
            }
            if let Some(ind) = props.get("indeterminate")
                && !ind.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Progress.indeterminate must be boolean",
                ));
            }
        }
        ComponentKind::Table => {
            let cols = props
                .get("columns")
                .and_then(Value::as_array)
                .ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Table.columns must be non-empty list (<= 32)",
                    )
                })?;
            if cols.is_empty() || cols.len() > 32 {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Table.columns must be non-empty list (<= 32)",
                ));
            }
            for col in cols {
                let col_obj = col.as_object().ok_or_else(|| {
                    RejectError::new(RejectCode::INVALID_PROPS, "Table column must be object")
                })?;
                let key_ok = col_obj
                    .get("key")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                let label_ok = col_obj
                    .get("label")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                if !key_ok || !label_ok {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Table column requires non-empty key and label",
                    ));
                }
                if let Some(al) = col_obj.get("align")
                    && !al.as_str().is_some_and(|s| TEXT_ALIGN_VALUES.contains(&s))
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "invalid Table column align",
                    ));
                }
            }
            if !props.contains_key("rows") && !props.contains_key("binding") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Table requires 'rows' or 'binding'",
                ));
            }
            if let Some(rows_val) = props.get("rows") {
                let rows = rows_val.as_array().ok_or_else(|| {
                    RejectError::new(RejectCode::INVALID_PROPS, "Table.rows must be list")
                })?;
                if rows.len() > MAX_TABLE_ROWS {
                    return Err(RejectError::new(
                        RejectCode::ROWS_LIMIT_EXCEEDED,
                        format!("Table.rows {} exceeds {MAX_TABLE_ROWS}", rows.len()),
                    ));
                }
                for row in rows {
                    let row_obj = row.as_object().ok_or_else(|| {
                        RejectError::new(RejectCode::INVALID_PROPS, "Table row must be object")
                    })?;
                    for cell in row_obj.values() {
                        if !(cell.is_null()
                            || cell.is_string()
                            || cell.is_boolean()
                            || cell.is_number())
                        {
                            return Err(RejectError::new(
                                RejectCode::INVALID_PROPS,
                                "Table cell must be primitive",
                            ));
                        }
                    }
                }
            }
            if let Some(ps) = props.get("pageSize") {
                match is_strict_int(ps) {
                    Some(n) if (1..=100).contains(&n) => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "Table.pageSize must be int 1..100",
                        ));
                    }
                }
            }
            if let Some(cap) = props.get("caption")
                && !cap.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Table.caption must be string",
                ));
            }
        }
        ComponentKind::Chart => {
            if !props
                .get("chartType")
                .and_then(Value::as_str)
                .is_some_and(|s| CHART_TYPES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Chart.chartType must be 'line' or 'bar'",
                ));
            }
            if !props.contains_key("series") && !props.contains_key("binding") {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Chart requires 'series' or 'binding'",
                ));
            }
            if let Some(series_val) = props.get("series") {
                let series = series_val.as_array().ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Chart.series must be non-empty list (<= 16)",
                    )
                })?;
                if series.is_empty() || series.len() > 16 {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Chart.series must be non-empty list (<= 16)",
                    ));
                }
                let mut total_points: usize = 0;
                for s_item in series {
                    let s_obj = s_item.as_object().ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "Chart series requires non-empty name",
                        )
                    })?;
                    if !s_obj
                        .get("name")
                        .and_then(Value::as_str)
                        .is_some_and(|s| !s.is_empty())
                    {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "Chart series requires non-empty name",
                        ));
                    }
                    let pts = s_obj
                        .get("points")
                        .and_then(Value::as_array)
                        .ok_or_else(|| {
                            RejectError::new(
                                RejectCode::INVALID_PROPS,
                                "Chart series requires points list",
                            )
                        })?;
                    total_points = total_points.saturating_add(pts.len());
                    if total_points > MAX_CHART_POINTS {
                        return Err(RejectError::new(
                            RejectCode::POINTS_LIMIT_EXCEEDED,
                            format!("Chart total points exceeds {MAX_CHART_POINTS}"),
                        ));
                    }
                    for pt in pts {
                        let pt_obj = pt.as_object().ok_or_else(|| {
                            RejectError::new(
                                RejectCode::INVALID_PROPS,
                                "Chart point must be object",
                            )
                        })?;
                        let x_ok = pt_obj
                            .get("x")
                            .is_some_and(|px| px.is_string() || as_finite_f64(px).is_some());
                        let y_ok = pt_obj.get("y").and_then(as_finite_f64).is_some();
                        if !x_ok || !y_ok {
                            return Err(RejectError::new(
                                RejectCode::INVALID_PROPS,
                                "Chart point requires valid x and finite numeric y",
                            ));
                        }
                    }
                }
            }
            for sk in ["title", "xLabel", "yLabel"] {
                if let Some(sv) = props.get(sk)
                    && !sv.is_string()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("Chart.{sk} must be string"),
                    ));
                }
            }
        }
        ComponentKind::Button => {
            if !props
                .get("label")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Button requires non-empty label",
                ));
            }
            if !props.get("actionId").is_some_and(Value::is_string) {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Button requires actionId",
                ));
            }
            if let Some(v) = props.get("variant")
                && !v.as_str().is_some_and(|s| BUTTON_VARIANTS.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Button.variant",
                ));
            }
            if let Some(d) = props.get("disabled")
                && !d.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Button.disabled must be boolean",
                ));
            }
        }
        ComponentKind::Toggle => {
            if !props
                .get("label")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Toggle requires non-empty label",
                ));
            }
            if let Some(c) = props.get("checked")
                && !c.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Toggle.checked must be boolean",
                ));
            }
            if let Some(d) = props.get("disabled")
                && !d.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Toggle.disabled must be boolean",
                ));
            }
        }
        ComponentKind::Select => {
            if !props
                .get("label")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Select requires non-empty label",
                ));
            }
            let opts = props
                .get("options")
                .and_then(Value::as_array)
                .ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Select.options must be non-empty list (<= 100)",
                    )
                })?;
            if opts.is_empty() || opts.len() > 100 {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Select.options must be non-empty list (<= 100)",
                ));
            }
            for opt in opts {
                let opt_obj = opt.as_object().ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Select option requires string value and label",
                    )
                })?;
                if !opt_obj.get("value").is_some_and(Value::is_string)
                    || !opt_obj.get("label").is_some_and(Value::is_string)
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Select option requires string value and label",
                    ));
                }
            }
            if let Some(v) = props.get("value")
                && !v.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Select.value must be string",
                ));
            }
            if let Some(d) = props.get("disabled")
                && !d.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Select.disabled must be boolean",
                ));
            }
        }
        ComponentKind::TextInput => {
            if !props
                .get("label")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "TextInput requires non-empty label",
                ));
            }
            for sk in ["value", "placeholder"] {
                if let Some(sv) = props.get(sk)
                    && !sv.is_string()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("TextInput.{sk} must be string"),
                    ));
                }
            }
            for bk in ["multiline", "disabled"] {
                if let Some(bv) = props.get(bk)
                    && !bv.is_boolean()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("TextInput.{bk} must be boolean"),
                    ));
                }
            }
            if let Some(ml) = props.get("maxLength") {
                match is_strict_int(ml) {
                    Some(n) if (1..=4096).contains(&n) => {}
                    _ => {
                        return Err(RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "TextInput.maxLength must be int 1..4096",
                        ));
                    }
                }
            }
        }
        ComponentKind::Form => {
            if !props.get("actionId").is_some_and(Value::is_string) {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Form requires actionId",
                ));
            }
            for sk in ["title", "submitLabel"] {
                if let Some(sv) = props.get(sk)
                    && !sv.is_string()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("Form.{sk} must be string"),
                    ));
                }
            }
            if let Some(g) = props.get("gap")
                && !g.as_str().is_some_and(|s| SPACING_VALUES.contains(&s))
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "invalid Form.gap",
                ));
            }
        }
        ComponentKind::Tabs => {
            let tabs = props.get("tabs").and_then(Value::as_array).ok_or_else(|| {
                RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Tabs.tabs must be non-empty list (<= 16)",
                )
            })?;
            if tabs.is_empty() || tabs.len() > 16 {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Tabs.tabs must be non-empty list (<= 16)",
                ));
            }
            for tab in tabs {
                let tab_obj = tab.as_object().ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Tabs entry requires non-empty id and label",
                    )
                })?;
                let id_ok = tab_obj
                    .get("id")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                let label_ok = tab_obj
                    .get("label")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                if !id_ok || !label_ok {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "Tabs entry requires non-empty id and label",
                    ));
                }
            }
            if let Some(active) = props.get("activeTabId")
                && !active.is_string()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Tabs.activeTabId must be string",
                ));
            }
        }
        ComponentKind::Error => {
            if !props
                .get("message")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Error requires non-empty message",
                ));
            }
            for sk in ["title", "code"] {
                if let Some(sv) = props.get(sk)
                    && !sv.is_string()
                {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("Error.{sk} must be string"),
                    ));
                }
            }
            if let Some(rec) = props.get("recoverable")
                && !rec.is_boolean()
            {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Error.recoverable must be boolean",
                ));
            }
        }
    }

    Ok(())
}

pub(crate) fn validate_surface_map(
    obj: &Map<String, Value>,
) -> Result<CanonicalUiSurfaceV1, RejectError> {
    scan_map_recursive(obj, 0)?;

    for fk in FORBIDDEN_AUTHORITY_KEYS {
        if obj.contains_key(*fk) {
            return Err(RejectError::new(
                RejectCode::FORBIDDEN_AUTHORITY_CLAIM,
                format!("client-asserted authority field forbidden: {fk}"),
            ));
        }
    }

    let sv = obj.get("schemaVersion").and_then(is_strict_int);
    if sv != Some(SCHEMA_VERSION) {
        return Err(RejectError::new(
            RejectCode::INVALID_SCHEMA_VERSION,
            format!("schemaVersion must equal {SCHEMA_VERSION}"),
        ));
    }

    if obj.get("catalog").and_then(Value::as_str) != Some(CATALOG_ID) {
        return Err(RejectError::new(
            RejectCode::UNKNOWN_CATALOG,
            format!("catalog must equal {CATALOG_ID}"),
        ));
    }

    for k in obj.keys() {
        if !SURFACE_TOP_KEYS.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::UNKNOWN_FIELD,
                format!("unknown surface field: {k}"),
            ));
        }
    }

    let surface_id = obj
        .get("surfaceId")
        .and_then(Value::as_str)
        .filter(|s| is_valid_identifier(s))
        .ok_or_else(|| RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid surfaceId"))?
        .to_string();

    let revision = obj
        .get("revision")
        .and_then(is_strict_int)
        .filter(|&r| (1..=2_147_483_647).contains(&r))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "revision must be positive 32-bit integer",
            )
        })?;

    let root = obj
        .get("root")
        .and_then(Value::as_str)
        .filter(|s| is_valid_identifier(s))
        .ok_or_else(|| RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid root id"))?
        .to_string();

    let fallback_text = obj
        .get("fallbackText")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "fallbackText must be non-empty string",
            )
        })?
        .to_string();
    if has_html_injection(&fallback_text) {
        return Err(RejectError::new(
            RejectCode::HTML_INJECTION_FORBIDDEN,
            "HTML injection forbidden in fallbackText",
        ));
    }

    let title = if let Some(title_val) = obj.get("title") {
        let t = title_val
            .as_str()
            .filter(|s| !s.is_empty() && s.chars().count() <= 256)
            .ok_or_else(|| {
                RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid surface title")
            })?;
        if has_html_injection(t) {
            return Err(RejectError::new(
                RejectCode::HTML_INJECTION_FORBIDDEN,
                "HTML injection forbidden in title",
            ));
        }
        Some(t.to_string())
    } else {
        None
    };

    let data_model = if let Some(dm_val) = obj.get("dataModel") {
        let dm = dm_val.as_object().ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "dataModel must be an object",
            )
        })?;
        let dm_bytes = serde_json::to_string(dm)
            .map_err(|e| RejectError::new(RejectCode::INVALID_SURFACE_META, e.to_string()))?
            .len();
        if dm_bytes > MAX_DATA_MODEL_BYTES_UTF8 {
            return Err(RejectError::new(
                RejectCode::DATA_MODEL_TOO_LARGE,
                format!("dataModel size {dm_bytes} exceeds {MAX_DATA_MODEL_BYTES_UTF8} bytes"),
            ));
        }
        Some(dm.clone())
    } else {
        None
    };

    let nodes_arr = obj
        .get("nodes")
        .and_then(Value::as_array)
        .filter(|arr| !arr.is_empty())
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "nodes must be a non-empty list",
            )
        })?;
    if nodes_arr.len() > MAX_NODES {
        return Err(RejectError::new(
            RejectCode::MAX_NODES_EXCEEDED,
            format!("nodes count {} exceeds {MAX_NODES}", nodes_arr.len()),
        ));
    }

    let actions_arr = obj
        .get("actions")
        .and_then(Value::as_array)
        .ok_or_else(|| {
            RejectError::new(RejectCode::INVALID_SURFACE_META, "actions must be a list")
        })?;
    if actions_arr.len() > MAX_ACTIONS {
        return Err(RejectError::new(
            RejectCode::INVALID_SURFACE_META,
            format!("actions count exceeds {MAX_ACTIONS}"),
        ));
    }

    let mut action_ids: HashSet<&str> = HashSet::with_capacity(actions_arr.len());
    let mut parsed_actions = Vec::with_capacity(actions_arr.len());
    for act_val in actions_arr {
        let act = act_val.as_object().ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "action entry must be object",
            )
        })?;
        let act_kind_str = act.get("kind").and_then(Value::as_str);
        if act_kind_str.is_some_and(|k| SPOOFED_ACTION_KINDS.contains(&k))
            || act.contains_key("approvalId")
            || act.contains_key("approvalGrant")
            || act.contains_key("bypassApproval")
        {
            return Err(RejectError::new(
                RejectCode::SPOOFED_PROTECTED_CONTROL,
                format!("forbidden protected action spoof: {:?}", act_kind_str),
            ));
        }
        let act_kind = act_kind_str
            .and_then(ActionKind::from_kind_str)
            .ok_or_else(|| {
                RejectError::new(
                    RejectCode::SPOOFED_PROTECTED_CONTROL,
                    format!("unsupported action kind: {:?}", act_kind_str),
                )
            })?;
        for ak in act.keys() {
            if !ACTION_KEYS.contains(&ak.as_str()) {
                return Err(RejectError::new(
                    RejectCode::UNKNOWN_FIELD,
                    format!("unknown action field: {ak}"),
                ));
            }
        }
        let aid_str = act
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| is_valid_identifier(s))
            .ok_or_else(|| {
                RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid action id")
            })?;
        if !action_ids.insert(aid_str) {
            return Err(RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                format!("duplicate action id: {aid_str}"),
            ));
        }
        let aid = aid_str.to_string();
        let tool_key = if let Some(tk_val) = act.get("toolKey") {
            let tk = tk_val
                .as_str()
                .filter(|s| is_valid_identifier(s))
                .ok_or_else(|| {
                    RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid action toolKey")
                })?;
            Some(tk.to_string())
        } else {
            None
        };
        let label = act
            .get("label")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        let target = act
            .get("target")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        let requires_confirmation = act.get("requiresConfirmation").and_then(Value::as_bool);
        let defaults = act.get("defaults").and_then(Value::as_object).cloned();

        parsed_actions.push(UiActionV1 {
            id: aid,
            kind: act_kind,
            label,
            target,
            tool_key,
            requires_confirmation,
            defaults,
        });
    }

    let mut node_index: HashMap<&str, usize> = HashMap::with_capacity(nodes_arr.len());
    let mut parsed_nodes: Vec<UiNodeV1> = Vec::with_capacity(nodes_arr.len());

    for node_val in nodes_arr {
        let node = node_val.as_object().ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_SURFACE_META,
                "node entry must be object",
            )
        })?;
        let nid = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| is_valid_identifier(s))
            .ok_or_else(|| RejectError::new(RejectCode::INVALID_SURFACE_META, "invalid node id"))?;
        if node_index.contains_key(nid) {
            return Err(RejectError::new(
                RejectCode::DUPLICATE_NODE_ID,
                format!("duplicate node id: {nid}"),
            ));
        }
        let kind_str = node.get("kind").and_then(Value::as_str);
        let kind = kind_str
            .and_then(ComponentKind::from_kind_str)
            .ok_or_else(|| {
                RejectError::new(
                    RejectCode::UNKNOWN_NODE_KIND,
                    format!("unknown component kind: {:?}", kind_str),
                )
            })?;
        for nk in node.keys() {
            if !NODE_KEYS.contains(&nk.as_str()) {
                return Err(RejectError::new(
                    RejectCode::UNKNOWN_FIELD,
                    format!("unknown node field: {nk}"),
                ));
            }
        }

        let children = match node.get("children") {
            Some(c_val) if !c_val.is_null() => {
                let c_arr = c_val.as_array().ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_PROPS,
                        "node.children must be list of strings",
                    )
                })?;
                let mut child_ids = Vec::with_capacity(c_arr.len());
                for c in c_arr {
                    let cs = c.as_str().ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_PROPS,
                            "node.children must be list of strings",
                        )
                    })?;
                    child_ids.push(cs.to_string());
                }
                if child_ids.len() > MAX_CHILDREN_PER_NODE {
                    return Err(RejectError::new(
                        RejectCode::MAX_CHILDREN_EXCEEDED,
                        format!(
                            "node {nid} has {} children (max {MAX_CHILDREN_PER_NODE})",
                            child_ids.len()
                        ),
                    ));
                }
                if !kind.allows_children() {
                    return Err(RejectError::new(
                        RejectCode::INVALID_PROPS,
                        format!("leaf component {} cannot have children", kind.as_str()),
                    ));
                }
                Some(child_ids)
            }
            _ => None,
        };

        let props = match node.get("props") {
            Some(p_val) if !p_val.is_null() => {
                validate_node_props(kind, p_val, &action_ids)?;
                p_val.as_object().cloned()
            }
            _ if kind.requires_props() => {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    format!("component {} requires props", kind.as_str()),
                ));
            }
            _ => None,
        };

        if kind == ComponentKind::Tabs {
            let tabs_len = props
                .as_ref()
                .and_then(|p| p.get("tabs"))
                .and_then(Value::as_array)
                .map_or(0, Vec::len);
            let children_len = children.as_ref().map_or(0, Vec::len);
            if tabs_len != children_len {
                return Err(RejectError::new(
                    RejectCode::INVALID_PROPS,
                    "Tabs.props.tabs length must equal Tabs.children length",
                ));
            }
        }

        let idx = parsed_nodes.len();
        node_index.insert(nid, idx);
        parsed_nodes.push(UiNodeV1 {
            id: nid.to_string(),
            kind,
            children,
            props,
        });
    }

    let Some(&root_idx) = node_index.get(root.as_str()) else {
        return Err(RejectError::new(
            RejectCode::MISSING_ROOT,
            format!("root node '{root}' not found in nodes"),
        ));
    };

    for node in &parsed_nodes {
        if let Some(children) = &node.children {
            for cid in children {
                if !node_index.contains_key(cid.as_str()) {
                    return Err(RejectError::new(
                        RejectCode::DANGLING_NODE_REF,
                        format!("dangling child ref '{cid}' on '{}'", node.id),
                    ));
                }
            }
        }
    }

    // 0 = unvisited, 1 = visiting, 2 = visited
    let mut state = vec![0u8; parsed_nodes.len()];
    let mut visited_count = 0usize;

    fn dfs(
        idx: usize,
        depth: usize,
        parsed_nodes: &[UiNodeV1],
        node_index: &HashMap<&str, usize>,
        state: &mut [u8],
        visited_count: &mut usize,
    ) -> Result<(), RejectError> {
        if depth > MAX_DEPTH {
            return Err(RejectError::new(
                RejectCode::MAX_DEPTH_EXCEEDED,
                format!("tree depth {depth} exceeds max {MAX_DEPTH}"),
            ));
        }
        state[idx] = 1;
        if let Some(children) = &parsed_nodes[idx].children {
            for cid in children {
                let cidx = node_index[cid.as_str()];
                if state[cidx] == 1 {
                    return Err(RejectError::new(
                        RejectCode::CYCLE_DETECTED,
                        format!("cycle detected at '{cid}'"),
                    ));
                }
                if state[cidx] == 2 {
                    return Err(RejectError::new(
                        RejectCode::SHARED_PARENT_FORBIDDEN,
                        format!("shared parent detected for '{cid}'"),
                    ));
                }
                dfs(
                    cidx,
                    depth + 1,
                    parsed_nodes,
                    node_index,
                    state,
                    visited_count,
                )?;
            }
        }
        state[idx] = 2;
        *visited_count += 1;
        Ok(())
    }

    dfs(
        root_idx,
        1,
        &parsed_nodes,
        &node_index,
        &mut state,
        &mut visited_count,
    )?;

    if visited_count != parsed_nodes.len() {
        for (idx, node) in parsed_nodes.iter().enumerate() {
            if state[idx] != 2 {
                if let Some(children) = &node.children {
                    for cid in children {
                        let cidx = node_index[cid.as_str()];
                        if state[cidx] == 2 {
                            return Err(RejectError::new(
                                RejectCode::SHARED_PARENT_FORBIDDEN,
                                format!("shared parent detected for '{cid}'"),
                            ));
                        }
                        if cid == &node.id {
                            return Err(RejectError::new(
                                RejectCode::CYCLE_DETECTED,
                                format!("cycle detected at '{cid}'"),
                            ));
                        }
                    }
                }
                return Err(RejectError::new(
                    RejectCode::UNREACHABLE_NODE,
                    format!("unreachable node '{}'", node.id),
                ));
            }
        }
    }

    Ok(CanonicalUiSurfaceV1 {
        schema_version: SCHEMA_VERSION,
        catalog: CATALOG_ID.to_string(),
        surface_id,
        revision,
        root,
        title,
        fallback_text,
        nodes: parsed_nodes,
        actions: parsed_actions,
        data_model,
    })
}

pub fn validate_surface_raw(raw_bytes: &[u8]) -> ValidationResult<CanonicalUiSurfaceV1> {
    let map = match parse_strict_json_object_bytes(raw_bytes) {
        Ok(m) => m,
        Err(e) => return ValidationResult::err(e.code, e.message),
    };
    match validate_surface_map(&map) {
        Ok(surface) => ValidationResult::ok(surface),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

pub fn validate_surface_str(raw: &str) -> ValidationResult<CanonicalUiSurfaceV1> {
    validate_surface_raw(raw.as_bytes())
}

pub fn validate_surface_value(val: &Value) -> ValidationResult<CanonicalUiSurfaceV1> {
    let Some(map) = val.as_object() else {
        return ValidationResult::err(
            RejectCode::INVALID_JSON,
            "surface input must be JSON string or object",
        );
    };
    match validate_surface_map(map) {
        Ok(surface) => ValidationResult::ok(surface),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

fn srgb_luminance(hex_color: &str) -> f64 {
    let r = u8::from_str_radix(&hex_color[1..3], 16).unwrap_or(0) as f64 / 255.0;
    let g = u8::from_str_radix(&hex_color[3..5], 16).unwrap_or(0) as f64 / 255.0;
    let b = u8::from_str_radix(&hex_color[5..7], 16).unwrap_or(0) as f64 / 255.0;
    let lin = |c: f64| {
        if c <= 0.04045 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        }
    };
    0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
}

/// Compute WCAG 2.1 contrast ratio for two `#RRGGBB` hex colors.
pub fn contrast_ratio(fg_hex: &str, bg_hex: &str) -> f64 {
    let l1 = srgb_luminance(fg_hex);
    let l2 = srgb_luminance(bg_hex);
    let (lighter, darker) = if l1 >= l2 { (l1, l2) } else { (l2, l1) };
    (lighter + 0.05) / (darker + 0.05)
}

pub(crate) fn validate_theme_map(obj: &Map<String, Value>) -> Result<ThemeManifestV1, RejectError> {
    scan_map_recursive(obj, 0)?;

    let sv = obj.get("schemaVersion").and_then(is_strict_int);
    if sv != Some(SCHEMA_VERSION) {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "theme schemaVersion must be integer 1",
        ));
    }

    for k in obj.keys() {
        if THEME_SPOOFED_KEYS.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                format!("forbidden shell override key: {k}"),
            ));
        }
        if !THEME_TOP_KEYS.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                format!("unknown theme field: {k}"),
            ));
        }
    }

    for req in [
        "id",
        "name",
        "base",
        "colors",
        "radii",
        "spacing",
        "typography",
        "density",
        "motion",
        "opacity",
        "protectedShell",
    ] {
        if !obj.contains_key(req) {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                format!("missing theme field: {req}"),
            ));
        }
    }

    let id = obj
        .get("id")
        .and_then(Value::as_str)
        .filter(|s| is_valid_theme_id(s))
        .ok_or_else(|| RejectError::new(RejectCode::THEME_INVALID_MANIFEST, "invalid theme id"))?
        .to_string();

    let name = obj
        .get("name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.chars().count() <= 128)
        .ok_or_else(|| RejectError::new(RejectCode::THEME_INVALID_MANIFEST, "invalid theme name"))?
        .to_string();

    let base = match obj.get("base").and_then(Value::as_str) {
        Some("dark") => ThemeBase::Dark,
        Some("light") => ThemeBase::Light,
        Some("oled") => ThemeBase::Oled,
        Some("high_contrast") => ThemeBase::HighContrast,
        _ => {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "invalid theme base",
            ));
        }
    };

    let density = match obj.get("density").and_then(Value::as_str) {
        Some("compact") => ThemeDensity::Compact,
        Some("comfortable") => ThemeDensity::Comfortable,
        Some("spacious") => ThemeDensity::Spacious,
        _ => {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "invalid theme density",
            ));
        }
    };

    let asset_refs = if let Some(assets_val) = obj.get("assetRefs") {
        let assets = assets_val.as_object().ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "assetRefs must be object (<= 32)",
            )
        })?;
        if assets.len() > 32 {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "assetRefs must be object (<= 32)",
            ));
        }
        let mut out = BTreeMap::new();
        for (ak, av_val) in assets {
            let av = av_val.as_str().ok_or_else(|| {
                RejectError::new(
                    RejectCode::THEME_INVALID_MANIFEST,
                    format!("assetRef {ak} must be string"),
                )
            })?;
            if contains_external_url(av) || !is_valid_theme_asset_ref(av) {
                return Err(RejectError::new(
                    RejectCode::THEME_EXTERNAL_URL_FORBIDDEN,
                    format!("theme assetRef '{ak}' must use opaque builtin: or artifact: ref"),
                ));
            }
            out.insert(ak.clone(), av.to_string());
        }
        Some(out)
    } else {
        None
    };

    let ps = obj
        .get("protectedShell")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                "protectedShell missing or unknown fields",
            )
        })?;
    if ps.len() != THEME_PROTECTED_SHELL_KEYS.len()
        || !ps
            .keys()
            .all(|k| THEME_PROTECTED_SHELL_KEYS.contains(&k.as_str()))
    {
        return Err(RejectError::new(
            RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
            "protectedShell missing or unknown fields",
        ));
    }
    let min_text_contrast = ps
        .get("minTextContrastRatio")
        .and_then(as_finite_f64)
        .filter(|&v| (4.5..=21.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                "minTextContrastRatio must be >= 4.5",
            )
        })?;
    let min_focus_width = ps
        .get("minFocusOutlineWidthPx")
        .and_then(as_finite_f64)
        .filter(|&v| (2.0..=8.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                "minFocusOutlineWidthPx must be >= 2",
            )
        })?;
    let min_btn_font = ps
        .get("minProtectedButtonFontSizePx")
        .and_then(as_finite_f64)
        .filter(|&v| (12.0..=32.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                "minProtectedButtonFontSizePx must be >= 12",
            )
        })?;
    let min_btn_opacity = ps
        .get("minProtectedButtonOpacity")
        .and_then(as_finite_f64)
        .filter(|&v| (v - 1.0).abs() == 0.0)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
                "minProtectedButtonOpacity must be 1.0",
            )
        })?;
    let allow_hide = ps.get("allowHideApprovalOrStop").and_then(Value::as_bool);
    let allow_mutate = ps.get("allowMutateLayoutShell").and_then(Value::as_bool);
    if allow_hide != Some(false) || allow_mutate != Some(false) {
        return Err(RejectError::new(
            RejectCode::THEME_PROTECTED_SHELL_VIOLATION,
            "protectedShell cannot hide approval/stop or mutate layout",
        ));
    }

    let colors_obj = obj
        .get("colors")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "colors missing or unknown keys",
            )
        })?;
    let expected_color_count = THEME_COLOR_OPAQUE_KEYS.len() + THEME_COLOR_ALPHA_KEYS.len();
    if colors_obj.len() != expected_color_count
        || !colors_obj.keys().all(|k| {
            THEME_COLOR_OPAQUE_KEYS.contains(&k.as_str())
                || THEME_COLOR_ALPHA_KEYS.contains(&k.as_str())
        })
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "colors missing or unknown keys",
        ));
    }
    let mut colors_map = BTreeMap::new();
    for &ck in THEME_COLOR_OPAQUE_KEYS {
        let cv = colors_obj
            .get(ck)
            .and_then(Value::as_str)
            .filter(|s| is_opaque_hex_color(s))
            .ok_or_else(|| {
                RejectError::new(
                    RejectCode::THEME_INVALID_MANIFEST,
                    format!("opaque hex #RRGGBB required for colors.{ck}"),
                )
            })?;
        colors_map.insert(ck.to_string(), cv.to_string());
    }
    for &ck in THEME_COLOR_ALPHA_KEYS {
        let cv = colors_obj
            .get(ck)
            .and_then(Value::as_str)
            .filter(|s| is_hex_color(s))
            .ok_or_else(|| {
                RejectError::new(
                    RejectCode::THEME_INVALID_MANIFEST,
                    format!("hex color required for colors.{ck}"),
                )
            })?;
        colors_map.insert(ck.to_string(), cv.to_string());
    }

    let min_ratio = min_text_contrast.max(4.5);
    let text_hex = &colors_map["text"];
    for bg_key in ["background", "surface", "elevated"] {
        if contrast_ratio(text_hex, &colors_map[bg_key]) < min_ratio {
            return Err(RejectError::new(
                RejectCode::THEME_CONTRAST_TOO_LOW,
                format!("contrast between text and {bg_key} below {min_ratio}:1"),
            ));
        }
    }
    if contrast_ratio(&colors_map["muted"], &colors_map["background"]) < 3.0 {
        return Err(RejectError::new(
            RejectCode::THEME_CONTRAST_TOO_LOW,
            "muted text contrast below 3.0:1",
        ));
    }
    if contrast_ratio(&colors_map["onAccent"], &colors_map["accentSolid"]) < 3.0 {
        return Err(RejectError::new(
            RejectCode::THEME_CONTRAST_TOO_LOW,
            "onAccent/accentSolid contrast below 3.0:1",
        ));
    }

    let radii_obj = obj.get("radii").and_then(Value::as_object).ok_or_else(|| {
        RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "radii missing required keys",
        )
    })?;
    if !THEME_RADII_REQUIRED
        .iter()
        .all(|rk| radii_obj.contains_key(*rk))
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "radii missing required keys",
        ));
    }
    let mut radii_map = BTreeMap::new();
    for (rk, rv_val) in radii_obj {
        let rv = as_finite_f64(rv_val).filter(|&v| (0.0..=64.0).contains(&v));
        if !THEME_RADII_ALLOWED.contains(&rk.as_str()) || rv.is_none() {
            return Err(RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                format!("invalid radius {rk}"),
            ));
        }
        radii_map.insert(rk.clone(), rv.unwrap());
    }

    let spacing_obj = obj
        .get("spacing")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "spacing missing or unknown keys",
            )
        })?;
    if spacing_obj.len() != THEME_SPACING_KEYS.len()
        || !THEME_SPACING_KEYS
            .iter()
            .all(|sk| spacing_obj.contains_key(*sk))
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "spacing missing or unknown keys",
        ));
    }
    let mut spacing_map = BTreeMap::new();
    for &sk in THEME_SPACING_KEYS {
        let sv_num = spacing_obj
            .get(sk)
            .and_then(as_finite_f64)
            .filter(|&v| (0.0..=128.0).contains(&v))
            .ok_or_else(|| {
                RejectError::new(
                    RejectCode::THEME_INVALID_MANIFEST,
                    format!("invalid spacing {sk}"),
                )
            })?;
        spacing_map.insert(sk.to_string(), sv_num);
    }

    let typo_obj = obj
        .get("typography")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "typography missing or unknown keys",
            )
        })?;
    if typo_obj.len() != THEME_TYPOGRAPHY_KEYS.len()
        || !typo_obj
            .keys()
            .all(|k| THEME_TYPOGRAPHY_KEYS.contains(&k.as_str()))
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "typography missing or unknown keys",
        ));
    }
    let ff = typo_obj
        .get("fontFamily")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.chars().count() <= 256)
        .ok_or_else(|| {
            RejectError::new(RejectCode::THEME_INVALID_MANIFEST, "invalid fontFamily")
        })?;
    if contains_external_url(ff) || ff.contains(';') || ff.contains('{') || ff.contains('}') {
        return Err(RejectError::new(
            RejectCode::THEME_EXTERNAL_URL_FORBIDDEN,
            "unsafe fontFamily CSS injection or URL",
        ));
    }
    let base_font_size = typo_obj
        .get("baseFontSizePx")
        .and_then(as_finite_f64)
        .filter(|&v| (12.0..=24.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "baseFontSizePx must be 12..24",
            )
        })?;
    let base_line_height = typo_obj
        .get("baseLineHeight")
        .and_then(as_finite_f64)
        .filter(|&v| (1.2..=2.5).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "baseLineHeight must be 1.2..2.5",
            )
        })?;

    let motion_obj = obj
        .get("motion")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "motion missing or unknown keys",
            )
        })?;
    if motion_obj.len() != THEME_MOTION_KEYS.len()
        || !motion_obj
            .keys()
            .all(|k| THEME_MOTION_KEYS.contains(&k.as_str()))
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "motion missing or unknown keys",
        ));
    }
    let reduced_motion = motion_obj
        .get("reducedMotion")
        .and_then(Value::as_bool)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "reducedMotion must be boolean",
            )
        })?;
    let transition_ms = motion_obj
        .get("transitionMs")
        .and_then(is_strict_int)
        .filter(|&v| (0..=1000).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "transitionMs must be int 0..1000",
            )
        })?;
    let toast_duration_ms = motion_obj
        .get("toastDurationMs")
        .and_then(is_strict_int)
        .filter(|&v| (500..=10_000).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "toastDurationMs must be int 500..10000",
            )
        })?;

    let opacity_obj = obj
        .get("opacity")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "opacity missing or unknown keys",
            )
        })?;
    if opacity_obj.len() != THEME_OPACITY_KEYS.len()
        || !opacity_obj
            .keys()
            .all(|k| THEME_OPACITY_KEYS.contains(&k.as_str()))
    {
        return Err(RejectError::new(
            RejectCode::THEME_INVALID_MANIFEST,
            "opacity missing or unknown keys",
        ));
    }
    let op_surface = opacity_obj
        .get("surface")
        .and_then(as_finite_f64)
        .filter(|&v| (0.85..=1.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "opacity.surface must be 0.85..1.0",
            )
        })?;
    let op_elevated = opacity_obj
        .get("elevated")
        .and_then(as_finite_f64)
        .filter(|&v| (0.9..=1.0).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "opacity.elevated must be 0.9..1.0",
            )
        })?;
    let op_backdrop = opacity_obj
        .get("backdrop")
        .and_then(as_finite_f64)
        .filter(|&v| (0.2..=0.95).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "opacity.backdrop must be 0.2..0.95",
            )
        })?;
    let op_disabled = opacity_obj
        .get("disabled")
        .and_then(as_finite_f64)
        .filter(|&v| (0.35..=0.85).contains(&v))
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::THEME_INVALID_MANIFEST,
                "opacity.disabled must be 0.35..0.85",
            )
        })?;

    Ok(ThemeManifestV1 {
        schema_version: SCHEMA_VERSION,
        id,
        name,
        base,
        colors: colors_map,
        radii: radii_map,
        spacing: spacing_map,
        typography: ThemeTypographyV1 {
            font_family: ff.to_string(),
            base_font_size_px: base_font_size,
            base_line_height,
        },
        density,
        motion: ThemeMotionV1 {
            reduced_motion,
            transition_ms,
            toast_duration_ms,
        },
        opacity: ThemeOpacityV1 {
            surface: op_surface,
            elevated: op_elevated,
            backdrop: op_backdrop,
            disabled: op_disabled,
        },
        asset_refs,
        protected_shell: ThemeProtectedShellV1 {
            min_text_contrast_ratio: min_text_contrast,
            min_focus_outline_width_px: min_focus_width,
            min_protected_button_font_size_px: min_btn_font,
            min_protected_button_opacity: min_btn_opacity,
            allow_hide_approval_or_stop: false,
            allow_mutate_layout_shell: false,
        },
    })
}

pub fn validate_theme_raw(raw_bytes: &[u8]) -> ValidationResult<ThemeManifestV1> {
    let map = match parse_strict_json_object_bytes(raw_bytes) {
        Ok(m) => m,
        Err(e) => {
            let code = if matches!(
                e.code,
                RejectCode::PAYLOAD_TOO_LARGE
                    | RejectCode::DUPLICATE_JSON_KEY
                    | RejectCode::NON_FINITE_NUMBER
            ) {
                e.code
            } else {
                RejectCode::THEME_INVALID_MANIFEST
            };
            return ValidationResult::err(code, e.message);
        }
    };
    match validate_theme_map(&map) {
        Ok(theme) => ValidationResult::ok(theme),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

pub fn validate_theme_str(raw: &str) -> ValidationResult<ThemeManifestV1> {
    validate_theme_raw(raw.as_bytes())
}

pub fn validate_theme_value(val: &Value) -> ValidationResult<ThemeManifestV1> {
    let Some(map) = val.as_object() else {
        return ValidationResult::err(
            RejectCode::THEME_INVALID_MANIFEST,
            "theme input must be JSON string or object",
        );
    };
    match validate_theme_map(map) {
        Ok(theme) => ValidationResult::ok(theme),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

pub(crate) fn validate_action_intent_map(
    obj: &Map<String, Value>,
) -> Result<ActionIntentV1, RejectError> {
    scan_map_recursive(obj, 0)?;

    for fk in FORBIDDEN_AUTHORITY_KEYS {
        if obj.contains_key(*fk) {
            return Err(RejectError::new(
                RejectCode::FORBIDDEN_AUTHORITY_CLAIM,
                format!("client-asserted authority field forbidden: {fk}"),
            ));
        }
    }

    let kind_str = obj.get("kind").and_then(Value::as_str);
    if kind_str.is_some_and(|k| SPOOFED_ACTION_KINDS.contains(&k)) {
        return Err(RejectError::new(
            RejectCode::SPOOFED_PROTECTED_CONTROL,
            format!("spoofed protected action kind: {:?}", kind_str),
        ));
    }
    let kind = kind_str
        .and_then(ActionKind::from_kind_str)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_ACTION_INTENT,
                format!("unsupported action kind: {:?}", kind_str),
            )
        })?;

    for k in obj.keys() {
        if !ACTION_INTENT_KEYS.contains(&k.as_str()) {
            return Err(RejectError::new(
                RejectCode::UNKNOWN_FIELD,
                format!("unknown action intent field: {k}"),
            ));
        }
    }

    let surface_id = obj
        .get("surfaceId")
        .and_then(Value::as_str)
        .filter(|s| is_valid_identifier(s))
        .ok_or_else(|| RejectError::new(RejectCode::INVALID_ACTION_INTENT, "invalid surfaceId"))?
        .to_string();

    let action_id = obj
        .get("actionId")
        .and_then(Value::as_str)
        .filter(|s| is_valid_identifier(s))
        .ok_or_else(|| RejectError::new(RejectCode::INVALID_ACTION_INTENT, "invalid actionId"))?
        .to_string();

    let revision = obj
        .get("revision")
        .and_then(is_strict_int)
        .filter(|&r| (1..=2_147_483_647).contains(&r))
        .ok_or_else(|| RejectError::new(RejectCode::INVALID_ACTION_INTENT, "invalid revision"))?;

    let idempotency_key = obj
        .get("idempotencyKey")
        .and_then(Value::as_str)
        .filter(|s| s.len() >= 8 && is_valid_identifier(s))
        .ok_or_else(|| {
            RejectError::new(RejectCode::INVALID_ACTION_INTENT, "invalid idempotencyKey")
        })?
        .to_string();

    let payload = obj
        .get("payload")
        .and_then(Value::as_object)
        .ok_or_else(|| {
            RejectError::new(
                RejectCode::INVALID_ACTION_INTENT,
                "payload must be an object",
            )
        })?
        .clone();

    Ok(ActionIntentV1 {
        surface_id,
        revision,
        action_id,
        kind,
        idempotency_key,
        payload,
    })
}

pub fn validate_action_intent_raw(raw_bytes: &[u8]) -> ValidationResult<ActionIntentV1> {
    let map = match parse_strict_json_object_bytes(raw_bytes) {
        Ok(m) => m,
        Err(e) => return ValidationResult::err(e.code, e.message),
    };
    match validate_action_intent_map(&map) {
        Ok(intent) => ValidationResult::ok(intent),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

pub fn validate_action_intent_str(raw: &str) -> ValidationResult<ActionIntentV1> {
    validate_action_intent_raw(raw.as_bytes())
}

pub fn validate_action_intent_value(val: &Value) -> ValidationResult<ActionIntentV1> {
    let Some(map) = val.as_object() else {
        return ValidationResult::err(
            RejectCode::INVALID_ACTION_INTENT,
            "action intent must be JSON or object",
        );
    };
    match validate_action_intent_map(map) {
        Ok(intent) => ValidationResult::ok(intent),
        Err(e) => ValidationResult::err(e.code, e.message),
    }
}

pub fn validate_action_intent(intent: &ActionIntentV1) -> ValidationResult<ActionIntentV1> {
    match serde_json::to_value(intent) {
        Ok(v) => validate_action_intent_value(&v),
        Err(e) => ValidationResult::err(RejectCode::INVALID_ACTION_INTENT, e.to_string()),
    }
}

#[cfg(test)]
mod r2_perf_and_regression_tests {
    use super::*;
    use crate::v2::{CATALOG_ID_V2, validate_surface_v2};
    use serde_json::json;
    use std::hint::black_box;
    use std::time::Instant;

    fn sample_v1_surface_json(node_count: usize) -> Value {
        let mut children = Vec::with_capacity(node_count.saturating_sub(1));
        let mut nodes = Vec::with_capacity(node_count);
        for i in 1..node_count {
            let id = format!("n{i}");
            children.push(Value::String(id.clone()));
            nodes.push(json!({
                "id": id,
                "kind": if i % 3 == 0 { "Button" } else { "Text" },
                "props": if i % 3 == 0 {
                    json!({ "label": format!("Action {i}"), "actionId": "act_main" })
                } else {
                    json!({ "text": format!("日本語テキスト行 {i} — status ok") })
                }
            }));
        }
        nodes.insert(
            0,
            json!({
                "id": "root",
                "kind": "Column",
                "props": { "gap": "sm" },
                "children": children
            }),
        );
        json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "surf_r2_bench",
            "revision": 1,
            "root": "root",
            "nodes": nodes,
            "actions": [
                { "id": "act_main", "kind": "ReadProjection", "label": "Submit" }
            ],
            "fallbackText": "fallback"
        })
    }

    fn sample_v2_surface_json(node_count: usize) -> Value {
        let mut children = Vec::with_capacity(node_count.saturating_sub(1));
        let mut nodes = Vec::with_capacity(node_count);
        for i in 1..node_count {
            let id = format!("v2n{i}");
            children.push(Value::String(id.clone()));
            nodes.push(json!({
                "id": id,
                "kind": if i % 3 == 0 { "Button" } else { "Text" },
                "props": if i % 3 == 0 {
                    json!({ "label": format!("Run {i}"), "actionId": "act_v2" })
                } else {
                    json!({ "text": format!("Extension v2 node {i} (日本語)") })
                }
            }));
        }
        nodes.insert(
            0,
            json!({
                "id": "root",
                "kind": "Column",
                "props": { "gap": "sm" },
                "children": children
            }),
        );
        json!({
            "schemaVersion": 2,
            "catalog": CATALOG_ID_V2,
            "surfaceId": "surf_v2_r2_bench",
            "revision": 1,
            "root": "root",
            "nodes": nodes,
            "actions": [
                { "id": "act_v2", "kind": "LocalSelect", "label": "Select" }
            ],
            "fallbackText": "fallback"
        })
    }

    #[test]
    fn r2_validator_graph_and_zero_clone_scan_regression() {
        let v1_ok = validate_surface_value(&sample_v1_surface_json(40));
        assert!(v1_ok.valid, "v1 valid surface failed: {:?}", v1_ok.message);
        let v2_ok = validate_surface_v2(&sample_v2_surface_json(40));
        assert!(v2_ok.valid, "v2 valid surface failed: {:?}", v2_ok.message);

        // Cycle detection in v1 & v2.
        let v1_cycle = json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "s_cyc",
            "revision": 1,
            "root": "a",
            "nodes": [
                { "id": "a", "kind": "Column", "props": {}, "children": ["b"] },
                { "id": "b", "kind": "Column", "props": {}, "children": ["a"] }
            ],
            "actions": [],
            "fallbackText": "fb"
        });
        let r = validate_surface_value(&v1_cycle);
        assert!(!r.valid);
        assert_eq!(r.reject_code.unwrap(), RejectCode::CYCLE_DETECTED);

        let v2_cycle = json!({
            "schemaVersion": 2,
            "catalog": CATALOG_ID_V2,
            "surfaceId": "s_cyc_v2",
            "revision": 1,
            "root": "a",
            "nodes": [
                { "id": "a", "kind": "Column", "props": {}, "children": ["b"] },
                { "id": "b", "kind": "Column", "props": {}, "children": ["a"] }
            ],
            "actions": [],
            "fallbackText": "fb"
        });
        let r2 = validate_surface_v2(&v2_cycle);
        assert!(!r2.valid);
        assert_eq!(r2.reject_code.unwrap(), RejectCode::CYCLE_DETECTED);

        // Shared parent (DAG) rejected as SHARED_PARENT_FORBIDDEN.
        let v1_dag = json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "s_dag",
            "revision": 1,
            "root": "root",
            "nodes": [
                { "id": "root", "kind": "Column", "props": {}, "children": ["c1", "c2"] },
                { "id": "c1", "kind": "Column", "props": {}, "children": ["shared"] },
                { "id": "c2", "kind": "Column", "props": {}, "children": ["shared"] },
                { "id": "shared", "kind": "Text", "props": { "text": "x" } }
            ],
            "actions": [],
            "fallbackText": "fb"
        });
        let r_dag = validate_surface_value(&v1_dag);
        assert!(!r_dag.valid);
        assert_eq!(
            r_dag.reject_code.unwrap(),
            RejectCode::SHARED_PARENT_FORBIDDEN
        );

        // Unreachable node rejected as UNREACHABLE_NODE.
        let v1_orphan = json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "s_orphan",
            "revision": 1,
            "root": "root",
            "nodes": [
                { "id": "root", "kind": "Text", "props": { "text": "ok" } },
                { "id": "orphan", "kind": "Text", "props": { "text": "lost" } }
            ],
            "actions": [],
            "fallbackText": "fb"
        });
        let r_orphan = validate_surface_value(&v1_orphan);
        assert!(!r_orphan.valid);
        assert_eq!(r_orphan.reject_code.unwrap(), RejectCode::UNREACHABLE_NODE);

        // Unsafe bidi control char inside nested key rejected by zero-clone scan_map_recursive.
        let mut v1_bidi = sample_v1_surface_json(3);
        v1_bidi["nodes"][1]["props"]["bad\u{202E}key"] = json!("x");
        let r_bidi = validate_surface_value(&v1_bidi);
        assert!(!r_bidi.valid);
        assert_eq!(r_bidi.reject_code.unwrap(), RejectCode::UNSAFE_CONTROL_CHAR);
    }

    #[test]
    #[ignore = "Release micro-benchmark for v1/v2 surface & theme validators; run with: cargo test -p client-ui-model --release bench_validate_surface_v1_v2_and_theme -- --ignored --nocapture"]
    fn bench_validate_surface_v1_v2_and_theme() {
        let v1 = sample_v1_surface_json(40);
        let v2 = sample_v2_surface_json(40);
        let theme: Value = serde_json::from_str(r##"{"schemaVersion": 1, "id": "builtin.dark", "name": "Dark (V8 Default)", "base": "dark", "colors": {"background": "#25262c", "surface": "#202126", "elevated": "#2d2e36", "rail": "#17181c", "hover": "#ffffff08", "selected": "#383941", "border": "#ffffff0d", "text": "#e7e7eb", "muted": "#9b9da8", "accent": "#aaa8fa", "accentSolid": "#7773ce", "onAccent": "#ffffff", "success": "#80c9ab", "warning": "#e1ab69", "danger": "#ef9999", "info": "#82a7da", "focus": "#aaa8fa", "selection": "#7773ce4d"}, "radii": {"none": 0, "badge": 3, "indicator": 4, "control": 6, "chip": 7, "card": 8, "composer": 9, "glyph": 10, "spaceActive": 12, "dialog": 13, "avatar": 13, "threadAvatar": 9, "composerWelcome": 16, "spaceIdle": 18}, "spacing": {"xxs": 2, "xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24, "xxl": 28}, "typography": {"fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif", "baseFontSizePx": 14, "baseLineHeight": 1.65}, "density": "comfortable", "motion": {"reducedMotion": false, "transitionMs": 150, "toastDurationMs": 2400}, "opacity": {"surface": 1.0, "elevated": 1.0, "backdrop": 0.53, "disabled": 0.5}, "assetRefs": {}, "protectedShell": {"minTextContrastRatio": 4.5, "minFocusOutlineWidthPx": 2, "minProtectedButtonFontSizePx": 13, "minProtectedButtonOpacity": 1.0, "allowHideApprovalOrStop": false, "allowMutateLayoutShell": false}}"##).unwrap();

        let measure = |name: &str, iters: usize, f: &dyn Fn()| {
            for _ in 0..50 {
                f();
            }
            let mut times = Vec::with_capacity(iters);
            for _ in 0..iters {
                let t0 = Instant::now();
                f();
                times.push(t0.elapsed().as_nanos() as u64);
            }
            times.sort_unstable();
            let p50 = times[iters / 2] as f64 / 1000.0;
            let p95 = times[(iters * 95) / 100] as f64 / 1000.0;
            let p99 = times[(iters * 99) / 100] as f64 / 1000.0;
            println!("{name}: iters={iters} P50={p50:.2}us P95={p95:.2}us P99={p99:.2}us");
        };

        measure("validate_surface_v1_40nodes", 2000, &|| {
            let res = validate_surface_value(black_box(&v1));
            assert!(res.valid);
            black_box(res);
        });
        measure("validate_surface_v2_40nodes", 2000, &|| {
            let res = validate_surface_v2(black_box(&v2));
            assert!(res.valid);
            black_box(res);
        });
        measure("validate_theme_value", 2000, &|| {
            let res = validate_theme_value(black_box(&theme));
            assert!(res.valid, "theme err: {:?}", res.message);
            black_box(res);
        });
    }
}
