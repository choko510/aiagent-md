use crate::sha256::sha256_hex;
use client_ui_model::{
    contains_external_url, has_reserved_prefix, has_unsafe_control_char, is_hex_color,
    is_opaque_hex_color, is_valid_theme_asset_ref,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Authoritative ADR-044 Theme v2 accessibility & asset limits.
pub const WCAG_AA_TEXT_CONTRAST_MIN: f64 = 4.5;
pub const WCAG_AA_UI_CONTRAST_MIN: f64 = 3.0;
pub const MAX_MOTION_DURATION_MS: u32 = 300;
pub const MAX_REDUCED_MOTION_DURATION_MS: u32 = 120;
pub const MAX_THEME_ASSETS: usize = 16;
pub const MAX_THEME_ASSET_BYTES: usize = 256 * 1024;
pub const MAX_THEME_TOTAL_ASSET_BYTES: usize = 1024 * 1024;
pub const MAX_THEME_IMAGE_DIMENSION: u32 = 2048;
pub const MAX_DECODED_RGBA_DESKTOP_BYTES: usize = 16 * 1024 * 1024;
pub const MAX_DECODED_RGBA_MOBILE_BYTES: usize = 8 * 1024 * 1024;

pub const ALLOWED_THEME_ASSET_MIMES: &[&str] =
    &["image/png", "image/webp", "image/jpeg", "font/woff2"];

const PROTECTED_COMPONENT_PREFIXES: &[&str] = &[
    "protected",
    "trusted_shell",
    "auth",
    "approval",
    "emergency_stop",
    "recovery",
    "permission_badge",
];

const ALLOWED_ELEVATION_SHADOWS: &[&str] = &["none", "sm", "md", "lg"];

const ALLOWED_COMPONENT_OVERRIDE_TARGETS: &[&str] = &[
    "card",
    "button",
    "badge",
    "callout",
    "metric",
    "code_block",
    "list",
    "table",
    "input",
    "tabs",
    "accordion",
];

const ALLOWED_COMPONENT_OVERRIDE_PROPS: &[&str] = &[
    "background",
    "foreground",
    "border",
    "radius",
    "padding",
    "accent",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DensityV2 {
    Compact,
    Comfortable,
    Spacious,
}

impl DensityV2 {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Compact => "compact",
            Self::Comfortable => "comfortable",
            Self::Spacious => "spacious",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IconStyleV2 {
    Outlined,
    Filled,
    Rounded,
}

impl IconStyleV2 {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Outlined => "outlined",
            Self::Filled => "filled",
            Self::Rounded => "rounded",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MotionV2 {
    None,
    Reduced,
    Standard,
}

impl MotionV2 {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Reduced => "reduced",
            Self::Standard => "standard",
        }
    }

    pub fn max_duration_ms(self) -> u32 {
        match self {
            Self::None => 0,
            Self::Reduced => MAX_REDUCED_MOTION_DURATION_MS,
            Self::Standard => MAX_MOTION_DURATION_MS,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ColorSchemeV2 {
    Light,
    Dark,
    Auto,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EffectiveColorScheme {
    Light,
    Dark,
}

impl EffectiveColorScheme {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Light => "light",
            Self::Dark => "dark",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThemeLayer {
    BuiltinDefaults,
    ActiveTheme,
    DeviceOverrides,
    LocalStyles,
    WcagFloor,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeFallbackDiagnostic {
    pub layer: ThemeLayer,
    pub token: String,
    pub reason: String,
    pub fallback_value: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SemanticTokensV2 {
    pub background: String,
    pub foreground: String,
    pub surface: String,
    pub surface_elevated: String,
    pub accent: String,
    pub accent_foreground: String,
    pub border: String,
    pub danger: String,
    pub warning: String,
    pub success: String,
    pub spacing_unit_px: f32,
    pub radius_sm_px: f32,
    pub radius_md_px: f32,
    pub radius_lg_px: f32,
    pub font_family: String,
    pub font_size_base_px: f32,
    pub elevation_shadow: String,
    pub opacity_overlay: f32,
    pub density: DensityV2,
    pub icon_style: IconStyleV2,
    pub motion: MotionV2,
    pub motion_duration_ms: u32,
    pub color_scheme: ColorSchemeV2,
    #[serde(default)]
    pub component_overrides: BTreeMap<String, BTreeMap<String, String>>,
}

impl SemanticTokensV2 {
    pub fn builtin_dark() -> Self {
        Self {
            background: "#0F1117".to_string(),
            foreground: "#F3F4F6".to_string(),
            surface: "#181C24".to_string(),
            surface_elevated: "#222834".to_string(),
            accent: "#2563EB".to_string(),
            accent_foreground: "#FFFFFF".to_string(),
            border: "#6B7280".to_string(),
            danger: "#F87171".to_string(),
            warning: "#FBBF24".to_string(),
            success: "#34D399".to_string(),
            spacing_unit_px: 4.0,
            radius_sm_px: 4.0,
            radius_md_px: 8.0,
            radius_lg_px: 14.0,
            font_family: "Inter, system-ui, sans-serif".to_string(),
            font_size_base_px: 14.0,
            elevation_shadow: "md".to_string(),
            opacity_overlay: 0.6,
            density: DensityV2::Comfortable,
            icon_style: IconStyleV2::Outlined,
            motion: MotionV2::Standard,
            motion_duration_ms: 180,
            color_scheme: ColorSchemeV2::Dark,
            component_overrides: BTreeMap::new(),
        }
    }

    pub fn builtin_light() -> Self {
        Self {
            background: "#FFFFFF".to_string(),
            foreground: "#111827".to_string(),
            surface: "#F8FAFC".to_string(),
            surface_elevated: "#F1F5F9".to_string(),
            accent: "#1D4ED8".to_string(),
            accent_foreground: "#FFFFFF".to_string(),
            border: "#64748B".to_string(),
            danger: "#B91C1C".to_string(),
            warning: "#92400E".to_string(),
            success: "#15803D".to_string(),
            spacing_unit_px: 4.0,
            radius_sm_px: 4.0,
            radius_md_px: 8.0,
            radius_lg_px: 14.0,
            font_family: "Inter, system-ui, sans-serif".to_string(),
            font_size_base_px: 14.0,
            elevation_shadow: "sm".to_string(),
            opacity_overlay: 0.45,
            density: DensityV2::Comfortable,
            icon_style: IconStyleV2::Outlined,
            motion: MotionV2::Standard,
            motion_duration_ms: 180,
            color_scheme: ColorSchemeV2::Light,
            component_overrides: BTreeMap::new(),
        }
    }
}

/// Immutable Protected Shell tokens for auth, approval, emergency stop, recovery,
/// and permission badges. Extensions and themes can NEVER override or obscure these.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProtectedShellTokens {
    pub background: String,
    pub foreground: String,
    pub border: String,
    pub approval_bg: String,
    pub approval_fg: String,
    pub emergency_stop_bg: String,
    pub emergency_stop_fg: String,
    pub recovery_banner_bg: String,
    pub recovery_banner_fg: String,
    pub permission_badge_bg: String,
    pub permission_badge_fg: String,
    pub min_contrast_ratio: f64,
    pub min_focus_outline_px: f32,
    pub min_button_font_size_px: f32,
    pub min_button_opacity: f32,
}

impl ProtectedShellTokens {
    pub fn immutable_default() -> Self {
        Self {
            background: "#0B0F19".to_string(),
            foreground: "#FFFFFF".to_string(),
            border: "#94A3B8".to_string(),
            approval_bg: "#1D4ED8".to_string(),
            approval_fg: "#FFFFFF".to_string(),
            emergency_stop_bg: "#B91C1C".to_string(),
            emergency_stop_fg: "#FFFFFF".to_string(),
            recovery_banner_bg: "#92400E".to_string(),
            recovery_banner_fg: "#FFFFFF".to_string(),
            permission_badge_bg: "#1E293B".to_string(),
            permission_badge_fg: "#F8FAFC".to_string(),
            min_contrast_ratio: WCAG_AA_TEXT_CONTRAST_MIN,
            min_focus_outline_px: 2.0,
            min_button_font_size_px: 14.0,
            min_button_opacity: 1.0,
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeLayerPatchV2 {
    pub background: Option<String>,
    pub foreground: Option<String>,
    pub surface: Option<String>,
    pub surface_elevated: Option<String>,
    pub accent: Option<String>,
    pub accent_foreground: Option<String>,
    pub border: Option<String>,
    pub danger: Option<String>,
    pub warning: Option<String>,
    pub success: Option<String>,
    pub spacing_unit_px: Option<f32>,
    pub radius_sm_px: Option<f32>,
    pub radius_md_px: Option<f32>,
    pub radius_lg_px: Option<f32>,
    pub font_family: Option<String>,
    pub font_size_base_px: Option<f32>,
    pub elevation_shadow: Option<String>,
    pub opacity_overlay: Option<f32>,
    pub density: Option<DensityV2>,
    pub icon_style: Option<IconStyleV2>,
    pub motion: Option<MotionV2>,
    pub motion_duration_ms: Option<u32>,
    pub color_scheme: Option<ColorSchemeV2>,
    #[serde(default)]
    pub component_overrides: BTreeMap<String, BTreeMap<String, String>>,
    #[serde(default)]
    pub unsupported_tokens: BTreeMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ResolvedThemeV2 {
    pub effective_color_scheme: EffectiveColorScheme,
    pub tokens: SemanticTokensV2,
    pub protected_shell: ProtectedShellTokens,
    pub resolved_sha256: String,
}

/// Positive allowlist for font-family strings: `^[A-Za-z0-9 ,'"_-]{1,128}$`.
pub fn is_valid_font_family(font: &str) -> bool {
    if font.is_empty() || font.len() > 128 {
        return false;
    }
    font.bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b' ' | b',' | b'\'' | b'"' | b'_' | b'-'))
}

pub fn parse_hex_rgb(hex: &str) -> Option<(u8, u8, u8)> {
    if !(hex.len() == 7 || hex.len() == 9) || !hex.starts_with('#') {
        return None;
    }
    let r = u8::from_str_radix(&hex[1..3], 16).ok()?;
    let g = u8::from_str_radix(&hex[3..5], 16).ok()?;
    let b = u8::from_str_radix(&hex[5..7], 16).ok()?;
    Some((r, g, b))
}

/// WCAG 2.1 relative luminance for `#RRGGBB` (or `#RRGGBBAA` RGB channels).
pub fn relative_luminance(hex: &str) -> Option<f64> {
    let (r, g, b) = parse_hex_rgb(hex)?;
    let lin = |ch: u8| {
        let c = ch as f64 / 255.0;
        if c <= 0.04045 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        }
    };
    Some(0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b))
}

/// WCAG 2.1 contrast ratio between two hex colors.
pub fn wcag_contrast_ratio(fg_hex: &str, bg_hex: &str) -> Option<f64> {
    let l1 = relative_luminance(fg_hex)?;
    let l2 = relative_luminance(bg_hex)?;
    let (lighter, darker) = if l1 >= l2 { (l1, l2) } else { (l2, l1) };
    Some((lighter + 0.05) / (darker + 0.05))
}

fn is_protected_component_key(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    has_reserved_prefix(&lower)
        || PROTECTED_COMPONENT_PREFIXES.iter().any(|p| {
            lower == *p
                || lower.starts_with(&format!("{p}."))
                || lower.starts_with(&format!("{p}_"))
        })
}

fn is_safe_css_value(val: &str) -> bool {
    if val.is_empty() || val.len() > 160 || has_unsafe_control_char(val) {
        return false;
    }
    let lower = val.to_ascii_lowercase();
    !(lower.contains('<')
        || lower.contains('>')
        || lower.contains(';')
        || lower.contains('{')
        || lower.contains('}')
        || lower.contains("url(")
        || lower.contains("javascript:")
        || lower.contains("expression(")
        || lower.contains("@import"))
}

fn apply_color_token(
    layer: ThemeLayer,
    name: &str,
    target: &mut String,
    candidate: Option<&String>,
    allow_alpha: bool,
    diagnostics: &mut Vec<ThemeFallbackDiagnostic>,
) {
    let Some(val) = candidate else {
        return;
    };
    let valid = if allow_alpha {
        is_hex_color(val)
    } else {
        is_opaque_hex_color(val)
    };
    if valid {
        *target = val.to_ascii_uppercase();
    } else {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer,
            token: name.to_string(),
            reason: format!("invalid hex color '{val}'"),
            fallback_value: target.clone(),
        });
    }
}

fn apply_f32_range(
    layer: ThemeLayer,
    name: &str,
    target: &mut f32,
    candidate: Option<f32>,
    min: f32,
    max: f32,
    diagnostics: &mut Vec<ThemeFallbackDiagnostic>,
) {
    let Some(val) = candidate else {
        return;
    };
    if val.is_finite() && (min..=max).contains(&val) {
        *target = val;
    } else {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer,
            token: name.to_string(),
            reason: format!("value {val} out of allowed bounds [{min}, {max}]"),
            fallback_value: format!("{target}"),
        });
    }
}

fn apply_layer(
    layer: ThemeLayer,
    patch: &ThemeLayerPatchV2,
    tokens: &mut SemanticTokensV2,
    diagnostics: &mut Vec<ThemeFallbackDiagnostic>,
) {
    // Record any explicitly unsupported tokens rather than silently dropping them
    for (k, v) in &patch.unsupported_tokens {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer,
            token: k.clone(),
            reason: format!("unsupported or disallowed theme token '{k}' (value '{v}')"),
            fallback_value: "ignored".to_string(),
        });
    }

    let allow_palette = matches!(layer, ThemeLayer::ActiveTheme);
    let allow_accent = matches!(
        layer,
        ThemeLayer::ActiveTheme | ThemeLayer::DeviceOverrides | ThemeLayer::LocalStyles
    );

    if allow_palette {
        apply_color_token(
            layer,
            "background",
            &mut tokens.background,
            patch.background.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "foreground",
            &mut tokens.foreground,
            patch.foreground.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "surface",
            &mut tokens.surface,
            patch.surface.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "surfaceElevated",
            &mut tokens.surface_elevated,
            patch.surface_elevated.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "border",
            &mut tokens.border,
            patch.border.as_ref(),
            true,
            diagnostics,
        );
        apply_color_token(
            layer,
            "danger",
            &mut tokens.danger,
            patch.danger.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "warning",
            &mut tokens.warning,
            patch.warning.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "success",
            &mut tokens.success,
            patch.success.as_ref(),
            false,
            diagnostics,
        );
    } else {
        for (name, opt, current) in [
            ("background", &patch.background, &tokens.background),
            ("foreground", &patch.foreground, &tokens.foreground),
            ("surface", &patch.surface, &tokens.surface),
            (
                "surfaceElevated",
                &patch.surface_elevated,
                &tokens.surface_elevated,
            ),
            ("border", &patch.border, &tokens.border),
            ("danger", &patch.danger, &tokens.danger),
            ("warning", &patch.warning, &tokens.warning),
            ("success", &patch.success, &tokens.success),
        ] {
            if opt.is_some() {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer,
                    token: name.to_string(),
                    reason: format!(
                        "palette override '{name}' is not permitted at layer {layer:?}"
                    ),
                    fallback_value: current.clone(),
                });
            }
        }
    }

    if allow_accent {
        apply_color_token(
            layer,
            "accent",
            &mut tokens.accent,
            patch.accent.as_ref(),
            false,
            diagnostics,
        );
        apply_color_token(
            layer,
            "accentForeground",
            &mut tokens.accent_foreground,
            patch.accent_foreground.as_ref(),
            false,
            diagnostics,
        );
    }

    apply_f32_range(
        layer,
        "spacingUnitPx",
        &mut tokens.spacing_unit_px,
        patch.spacing_unit_px,
        2.0,
        16.0,
        diagnostics,
    );
    apply_f32_range(
        layer,
        "radiusSmPx",
        &mut tokens.radius_sm_px,
        patch.radius_sm_px,
        0.0,
        24.0,
        diagnostics,
    );
    apply_f32_range(
        layer,
        "radiusMdPx",
        &mut tokens.radius_md_px,
        patch.radius_md_px,
        0.0,
        32.0,
        diagnostics,
    );
    apply_f32_range(
        layer,
        "radiusLgPx",
        &mut tokens.radius_lg_px,
        patch.radius_lg_px,
        0.0,
        48.0,
        diagnostics,
    );
    apply_f32_range(
        layer,
        "fontSizeBasePx",
        &mut tokens.font_size_base_px,
        patch.font_size_base_px,
        12.0,
        24.0,
        diagnostics,
    );
    apply_f32_range(
        layer,
        "opacityOverlay",
        &mut tokens.opacity_overlay,
        patch.opacity_overlay,
        0.0,
        0.95,
        diagnostics,
    );

    if let Some(ref font) = patch.font_family {
        if is_valid_font_family(font) {
            tokens.font_family = font.clone();
        } else {
            diagnostics.push(ThemeFallbackDiagnostic {
                layer,
                token: "fontFamily".to_string(),
                reason: "fontFamily failed positive allowlist ^[A-Za-z0-9 ,'\"_-]{1,128}$"
                    .to_string(),
                fallback_value: tokens.font_family.clone(),
            });
        }
    }

    if let Some(ref shadow) = patch.elevation_shadow {
        if ALLOWED_ELEVATION_SHADOWS.contains(&shadow.as_str()) {
            tokens.elevation_shadow = shadow.clone();
        } else {
            diagnostics.push(ThemeFallbackDiagnostic {
                layer,
                token: "elevationShadow".to_string(),
                reason: format!("unsupported elevationShadow '{shadow}'"),
                fallback_value: tokens.elevation_shadow.clone(),
            });
        }
    }

    if let Some(d) = patch.density {
        tokens.density = d;
    }
    if let Some(i) = patch.icon_style {
        tokens.icon_style = i;
    }
    if let Some(m) = patch.motion {
        tokens.motion = m;
        if tokens.motion_duration_ms > m.max_duration_ms() {
            tokens.motion_duration_ms = m.max_duration_ms();
        }
    }
    if let Some(ms) = patch.motion_duration_ms {
        let cap = tokens.motion.max_duration_ms().min(MAX_MOTION_DURATION_MS);
        if ms <= cap {
            tokens.motion_duration_ms = ms;
        } else {
            let clamped = cap;
            diagnostics.push(ThemeFallbackDiagnostic {
                layer,
                token: "motionDurationMs".to_string(),
                reason: format!("motionDurationMs {ms} exceeds bounded cap {cap}ms"),
                fallback_value: format!("{clamped}"),
            });
            tokens.motion_duration_ms = clamped;
        }
    }
    if let Some(cs) = patch.color_scheme {
        tokens.color_scheme = cs;
    }

    // Component overrides: reject protected shell & unknown targets/props with explicit diagnostic
    for (comp, props) in &patch.component_overrides {
        if is_protected_component_key(comp) {
            diagnostics.push(ThemeFallbackDiagnostic {
                layer,
                token: format!("componentOverrides.{comp}"),
                reason: "protected shell components cannot be overridden".to_string(),
                fallback_value: "protected_shell_immutable".to_string(),
            });
            continue;
        }
        if !ALLOWED_COMPONENT_OVERRIDE_TARGETS.contains(&comp.as_str()) {
            diagnostics.push(ThemeFallbackDiagnostic {
                layer,
                token: format!("componentOverrides.{comp}"),
                reason: format!("unsupported component override target '{comp}'"),
                fallback_value: "ignored".to_string(),
            });
            continue;
        }
        let entry = tokens.component_overrides.entry(comp.clone()).or_default();
        for (prop, val) in props {
            if !ALLOWED_COMPONENT_OVERRIDE_PROPS.contains(&prop.as_str()) {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer,
                    token: format!("componentOverrides.{comp}.{prop}"),
                    reason: format!("unsupported component override property '{prop}'"),
                    fallback_value: "ignored".to_string(),
                });
                continue;
            }
            if !is_safe_css_value(val) {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer,
                    token: format!("componentOverrides.{comp}.{prop}"),
                    reason: "unsafe CSS/script value rejected".to_string(),
                    fallback_value: "ignored".to_string(),
                });
                continue;
            }
            if matches!(prop.as_str(), "background" | "foreground" | "accent")
                && !is_opaque_hex_color(val)
            {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer,
                    token: format!("componentOverrides.{comp}.{prop}"),
                    reason: format!("component color '{prop}' must be opaque #RRGGBB"),
                    fallback_value: "ignored".to_string(),
                });
                continue;
            }
            if prop == "border" && !is_hex_color(val) {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer,
                    token: format!("componentOverrides.{comp}.{prop}"),
                    reason: "component border must be hex color".to_string(),
                    fallback_value: "ignored".to_string(),
                });
                continue;
            }
            if matches!(prop.as_str(), "radius" | "padding") {
                let max_px = if prop == "radius" { 24.0 } else { 32.0 };
                let parsed_px = val
                    .trim()
                    .strip_suffix("px")
                    .and_then(|num| num.trim().parse::<f32>().ok());
                match parsed_px {
                    Some(px) if px.is_finite() && (0.0..=max_px).contains(&px) => {}
                    _ => {
                        diagnostics.push(ThemeFallbackDiagnostic {
                            layer,
                            token: format!("componentOverrides.{comp}.{prop}"),
                            reason: format!(
                                "component '{prop}' must be a finite pixel value in 0..={max_px}px"
                            ),
                            fallback_value: "ignored".to_string(),
                        });
                        continue;
                    }
                }
            }
            entry.insert(prop.clone(), val.clone());
        }
    }
}

fn enforce_wcag_floor(
    tokens: &mut SemanticTokensV2,
    safe_defaults: &SemanticTokensV2,
    diagnostics: &mut Vec<ThemeFallbackDiagnostic>,
) {
    // 1. Normal text contrast >= 4.5:1 on background, surface, surface_elevated
    let bg_ratio = wcag_contrast_ratio(&tokens.foreground, &tokens.background).unwrap_or(0.0);
    if bg_ratio < WCAG_AA_TEXT_CONTRAST_MIN {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer: ThemeLayer::WcagFloor,
            token: "foreground/background".to_string(),
            reason: format!(
                "contrast ratio {bg_ratio:.2}:1 below WCAG AA text floor {WCAG_AA_TEXT_CONTRAST_MIN:.1}:1"
            ),
            fallback_value: format!("{}/{}", safe_defaults.foreground, safe_defaults.background),
        });
        tokens.foreground = safe_defaults.foreground.clone();
        tokens.background = safe_defaults.background.clone();
    }

    let surf_ratio = wcag_contrast_ratio(&tokens.foreground, &tokens.surface).unwrap_or(0.0);
    if surf_ratio < WCAG_AA_TEXT_CONTRAST_MIN {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer: ThemeLayer::WcagFloor,
            token: "foreground/surface".to_string(),
            reason: format!(
                "contrast ratio {surf_ratio:.2}:1 below WCAG AA text floor {WCAG_AA_TEXT_CONTRAST_MIN:.1}:1"
            ),
            fallback_value: format!("{}/{}", safe_defaults.foreground, safe_defaults.surface),
        });
        tokens.surface = safe_defaults.surface.clone();
        if wcag_contrast_ratio(&tokens.foreground, &tokens.surface).unwrap_or(0.0)
            < WCAG_AA_TEXT_CONTRAST_MIN
        {
            tokens.foreground = safe_defaults.foreground.clone();
        }
    }

    let elev_ratio =
        wcag_contrast_ratio(&tokens.foreground, &tokens.surface_elevated).unwrap_or(0.0);
    if elev_ratio < WCAG_AA_TEXT_CONTRAST_MIN {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer: ThemeLayer::WcagFloor,
            token: "foreground/surfaceElevated".to_string(),
            reason: format!(
                "contrast ratio {elev_ratio:.2}:1 below WCAG AA text floor {WCAG_AA_TEXT_CONTRAST_MIN:.1}:1"
            ),
            fallback_value: safe_defaults.surface_elevated.clone(),
        });
        tokens.surface_elevated = safe_defaults.surface_elevated.clone();
    }

    // Re-verify all 3 text/surface pairs after any individual fallback; if any pair still fails
    // WCAG AA >= 4.5:1, reset all 4 tokens cohesively to safe_defaults.
    let final_bg = wcag_contrast_ratio(&tokens.foreground, &tokens.background).unwrap_or(0.0);
    let final_surf = wcag_contrast_ratio(&tokens.foreground, &tokens.surface).unwrap_or(0.0);
    let final_elev =
        wcag_contrast_ratio(&tokens.foreground, &tokens.surface_elevated).unwrap_or(0.0);
    if final_bg < WCAG_AA_TEXT_CONTRAST_MIN
        || final_surf < WCAG_AA_TEXT_CONTRAST_MIN
        || final_elev < WCAG_AA_TEXT_CONTRAST_MIN
    {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer: ThemeLayer::WcagFloor,
            token: "foreground/surfaces".to_string(),
            reason: format!(
                "post-fallback contrast check failed (bg={final_bg:.2}:1, surface={final_surf:.2}:1, elevated={final_elev:.2}:1); resetting to cohesive safe defaults"
            ),
            fallback_value: format!(
                "{}/{}/{}/{}",
                safe_defaults.foreground,
                safe_defaults.background,
                safe_defaults.surface,
                safe_defaults.surface_elevated
            ),
        });
        tokens.foreground = safe_defaults.foreground.clone();
        tokens.background = safe_defaults.background.clone();
        tokens.surface = safe_defaults.surface.clone();
        tokens.surface_elevated = safe_defaults.surface_elevated.clone();
    }

    let acc_ratio = wcag_contrast_ratio(&tokens.accent_foreground, &tokens.accent).unwrap_or(0.0);
    if acc_ratio < WCAG_AA_TEXT_CONTRAST_MIN {
        diagnostics.push(ThemeFallbackDiagnostic {
            layer: ThemeLayer::WcagFloor,
            token: "accentForeground/accent".to_string(),
            reason: format!(
                "contrast ratio {acc_ratio:.2}:1 below WCAG AA text floor {WCAG_AA_TEXT_CONTRAST_MIN:.1}:1"
            ),
            fallback_value: format!(
                "{}/{}",
                safe_defaults.accent_foreground, safe_defaults.accent
            ),
        });
        tokens.accent = safe_defaults.accent.clone();
        tokens.accent_foreground = safe_defaults.accent_foreground.clone();
    }

    // 2. UI/large element contrast >= 3.0:1 on surface
    for (name, val, fallback) in [
        ("border", &mut tokens.border, &safe_defaults.border),
        ("danger", &mut tokens.danger, &safe_defaults.danger),
        ("warning", &mut tokens.warning, &safe_defaults.warning),
        ("success", &mut tokens.success, &safe_defaults.success),
    ] {
        let ratio = wcag_contrast_ratio(val, &tokens.surface).unwrap_or(0.0);
        if ratio < WCAG_AA_UI_CONTRAST_MIN {
            diagnostics.push(ThemeFallbackDiagnostic {
                layer: ThemeLayer::WcagFloor,
                token: name.to_string(),
                reason: format!(
                    "UI contrast ratio {ratio:.2}:1 on surface below WCAG AA floor {WCAG_AA_UI_CONTRAST_MIN:.1}:1"
                ),
                fallback_value: fallback.clone(),
            });
            *val = fallback.clone();
        }
    }

    // 3. Enforce WCAG AA >= 4.5:1 contrast on component_overrides fg/bg pairs
    let resolved_fg = tokens.foreground.clone();
    let resolved_bg = tokens.surface.clone();
    for (comp, props) in &mut tokens.component_overrides {
        let has_fg = props.contains_key("foreground");
        let has_bg = props.contains_key("background");
        if has_fg || has_bg {
            let eff_fg = props
                .get("foreground")
                .map(String::as_str)
                .unwrap_or(resolved_fg.as_str());
            let eff_bg = props
                .get("background")
                .map(String::as_str)
                .unwrap_or(resolved_bg.as_str());
            let ratio = wcag_contrast_ratio(eff_fg, eff_bg).unwrap_or(0.0);
            if ratio < WCAG_AA_TEXT_CONTRAST_MIN {
                diagnostics.push(ThemeFallbackDiagnostic {
                    layer: ThemeLayer::WcagFloor,
                    token: format!("componentOverrides.{comp}.contrast"),
                    reason: format!(
                        "component override contrast {ratio:.2}:1 ({eff_fg} on {eff_bg}) below WCAG AA floor {WCAG_AA_TEXT_CONTRAST_MIN:.1}:1"
                    ),
                    fallback_value: format!("{resolved_fg}/{resolved_bg}"),
                });
                props.remove("foreground");
                props.remove("background");
            }
        }
    }
    tokens
        .component_overrides
        .retain(|_, props| !props.is_empty());
}

/// 4-layer deterministic Theme v2 resolution:
/// `Built-in Defaults -> Active Theme -> Allowed Device/User Overrides -> Allowed Local Styles`,
/// followed by immutable WCAG AA contrast floor & Protected Shell attachment.
pub fn resolve_theme_v2(
    defaults: &SemanticTokensV2,
    active_theme: Option<&ThemeLayerPatchV2>,
    device_overrides: Option<&ThemeLayerPatchV2>,
    local_styles: Option<&ThemeLayerPatchV2>,
    system_prefers_dark: bool,
) -> (ResolvedThemeV2, Vec<ThemeFallbackDiagnostic>) {
    let mut diagnostics = Vec::new();
    let mut tokens = defaults.clone();

    if let Some(patch) = active_theme {
        apply_layer(
            ThemeLayer::ActiveTheme,
            patch,
            &mut tokens,
            &mut diagnostics,
        );
    }
    if let Some(patch) = device_overrides {
        apply_layer(
            ThemeLayer::DeviceOverrides,
            patch,
            &mut tokens,
            &mut diagnostics,
        );
    }
    if let Some(patch) = local_styles {
        apply_layer(
            ThemeLayer::LocalStyles,
            patch,
            &mut tokens,
            &mut diagnostics,
        );
    }

    let effective_color_scheme = match tokens.color_scheme {
        ColorSchemeV2::Light => EffectiveColorScheme::Light,
        ColorSchemeV2::Dark => EffectiveColorScheme::Dark,
        ColorSchemeV2::Auto => {
            if system_prefers_dark {
                EffectiveColorScheme::Dark
            } else {
                EffectiveColorScheme::Light
            }
        }
    };

    let safe_defaults = match effective_color_scheme {
        EffectiveColorScheme::Dark => SemanticTokensV2::builtin_dark(),
        EffectiveColorScheme::Light => SemanticTokensV2::builtin_light(),
    };
    enforce_wcag_floor(&mut tokens, &safe_defaults, &mut diagnostics);

    let protected_shell = ProtectedShellTokens::immutable_default();
    let canonical = serde_json::to_vec(&(&effective_color_scheme, &tokens, &protected_shell))
        .unwrap_or_default();
    let resolved_sha256 = sha256_hex(&canonical);

    (
        ResolvedThemeV2 {
            effective_color_scheme,
            tokens,
            protected_shell,
            resolved_sha256,
        },
        diagnostics,
    )
}

/// Emits CSP-safe CSSOM custom properties (`--aiagent-*` and `--aiagent-protected-*`)
/// for `document.documentElement.style.setProperty` / `adoptedStyleSheets`.
/// Zero inline `<style>`, zero `url(...)`, zero `javascript:`.
pub fn to_cssom_properties(resolved: &ResolvedThemeV2) -> BTreeMap<String, String> {
    let t = &resolved.tokens;
    let p = &resolved.protected_shell;
    let mut map = BTreeMap::new();

    map.insert(
        "--aiagent-color-scheme".to_string(),
        resolved.effective_color_scheme.as_str().to_string(),
    );
    map.insert("--aiagent-background".to_string(), t.background.clone());
    map.insert("--aiagent-foreground".to_string(), t.foreground.clone());
    map.insert("--aiagent-surface".to_string(), t.surface.clone());
    map.insert(
        "--aiagent-surface-elevated".to_string(),
        t.surface_elevated.clone(),
    );
    map.insert("--aiagent-accent".to_string(), t.accent.clone());
    map.insert(
        "--aiagent-accent-foreground".to_string(),
        t.accent_foreground.clone(),
    );
    map.insert("--aiagent-border".to_string(), t.border.clone());
    map.insert("--aiagent-danger".to_string(), t.danger.clone());
    map.insert("--aiagent-warning".to_string(), t.warning.clone());
    map.insert("--aiagent-success".to_string(), t.success.clone());
    map.insert(
        "--aiagent-spacing-unit".to_string(),
        format!("{}px", t.spacing_unit_px),
    );
    map.insert(
        "--aiagent-radius-sm".to_string(),
        format!("{}px", t.radius_sm_px),
    );
    map.insert(
        "--aiagent-radius-md".to_string(),
        format!("{}px", t.radius_md_px),
    );
    map.insert(
        "--aiagent-radius-lg".to_string(),
        format!("{}px", t.radius_lg_px),
    );
    map.insert("--aiagent-font-family".to_string(), t.font_family.clone());
    map.insert(
        "--aiagent-font-size-base".to_string(),
        format!("{}px", t.font_size_base_px),
    );
    map.insert(
        "--aiagent-elevation-shadow".to_string(),
        t.elevation_shadow.clone(),
    );
    map.insert(
        "--aiagent-opacity-overlay".to_string(),
        format!("{:.2}", t.opacity_overlay),
    );
    map.insert(
        "--aiagent-density".to_string(),
        t.density.as_str().to_string(),
    );
    map.insert(
        "--aiagent-icon-style".to_string(),
        t.icon_style.as_str().to_string(),
    );
    map.insert(
        "--aiagent-motion".to_string(),
        t.motion.as_str().to_string(),
    );
    map.insert(
        "--aiagent-motion-duration".to_string(),
        format!("{}ms", t.motion_duration_ms),
    );

    // Component overrides (already allowlisted & sanitized)
    for (comp, props) in &t.component_overrides {
        for (prop, val) in props {
            if is_safe_css_value(val) {
                map.insert(format!("--aiagent-comp-{comp}-{prop}"), val.clone());
            }
        }
    }

    // Immutable Protected Shell variables
    map.insert("--aiagent-protected-bg".to_string(), p.background.clone());
    map.insert("--aiagent-protected-fg".to_string(), p.foreground.clone());
    map.insert("--aiagent-protected-border".to_string(), p.border.clone());
    map.insert(
        "--aiagent-protected-approval-bg".to_string(),
        p.approval_bg.clone(),
    );
    map.insert(
        "--aiagent-protected-approval-fg".to_string(),
        p.approval_fg.clone(),
    );
    map.insert(
        "--aiagent-protected-stop-bg".to_string(),
        p.emergency_stop_bg.clone(),
    );
    map.insert(
        "--aiagent-protected-stop-fg".to_string(),
        p.emergency_stop_fg.clone(),
    );
    map.insert(
        "--aiagent-protected-recovery-bg".to_string(),
        p.recovery_banner_bg.clone(),
    );
    map.insert(
        "--aiagent-protected-recovery-fg".to_string(),
        p.recovery_banner_fg.clone(),
    );
    map.insert(
        "--aiagent-protected-badge-bg".to_string(),
        p.permission_badge_bg.clone(),
    );
    map.insert(
        "--aiagent-protected-badge-fg".to_string(),
        p.permission_badge_fg.clone(),
    );
    map.insert(
        "--aiagent-protected-focus-outline".to_string(),
        format!("{}px", p.min_focus_outline_px),
    );
    map.insert(
        "--aiagent-protected-btn-font-size".to_string(),
        format!("{}px", p.min_button_font_size_px),
    );
    map.insert(
        "--aiagent-protected-btn-opacity".to_string(),
        format!("{:.2}", p.min_button_opacity),
    );

    map
}

// ---------- Verified Theme Asset Validator (ADR-044) ----------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AssetTargetProfile {
    Desktop,
    Mobile,
}

impl AssetTargetProfile {
    pub fn max_decoded_rgba_bytes(self) -> usize {
        match self {
            Self::Desktop => MAX_DECODED_RGBA_DESKTOP_BYTES,
            Self::Mobile => MAX_DECODED_RGBA_MOBILE_BYTES,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThemeAssetRef {
    pub key: String,
    pub asset_ref: String,
    pub mime_type: String,
    pub byte_size: usize,
    pub width_px: Option<u32>,
    pub height_px: Option<u32>,
    pub sha256: String,
    pub license: String,
    pub provenance: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ThemeAssetError {
    TooManyAssets {
        count: usize,
        max: usize,
    },
    AssetTooLarge {
        key: String,
        bytes: usize,
        max: usize,
    },
    TotalSizeExceeded {
        bytes: usize,
        max: usize,
    },
    InvalidAssetRef {
        key: String,
        reason: String,
    },
    DisallowedMime {
        key: String,
        mime: String,
    },
    InvalidImageDimensions {
        key: String,
        width: u32,
        height: u32,
    },
    DecodedRgbaBudgetExceeded {
        key: String,
        bytes: usize,
        max: usize,
    },
    InvalidSha256 {
        key: String,
    },
    MissingMetadata {
        key: String,
        field: &'static str,
    },
}

fn is_valid_sha256_hex(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit())
}

fn has_forbidden_asset_extension(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    lower.ends_with(".svg")
        || lower.ends_with(".html")
        || lower.ends_with(".htm")
        || lower.ends_with(".js")
        || lower.ends_with(".mjs")
        || lower.ends_with(".css")
        || lower.ends_with(".wasm")
}

/// Validates a theme's static asset set against exact `ADR-044` budgets and security rules.
pub fn validate_theme_assets(
    assets: &[ThemeAssetRef],
    profile: AssetTargetProfile,
) -> Result<(), ThemeAssetError> {
    if assets.len() > MAX_THEME_ASSETS {
        return Err(ThemeAssetError::TooManyAssets {
            count: assets.len(),
            max: MAX_THEME_ASSETS,
        });
    }

    let mut total_bytes = 0usize;
    let mut total_decoded_rgba = 0usize;
    let decoded_cap = profile.max_decoded_rgba_bytes();

    for asset in assets {
        if asset.key.is_empty() || has_unsafe_control_char(&asset.key) {
            return Err(ThemeAssetError::MissingMetadata {
                key: asset.key.clone(),
                field: "key",
            });
        }
        if contains_external_url(&asset.asset_ref)
            || asset.asset_ref.starts_with("//")
            || has_forbidden_asset_extension(&asset.asset_ref)
            || !is_valid_theme_asset_ref(&asset.asset_ref)
        {
            return Err(ThemeAssetError::InvalidAssetRef {
                key: asset.key.clone(),
                reason:
                    "must be opaque builtin:/artifact: ref with no external URL or SVG/HTML/JS/CSS"
                        .to_string(),
            });
        }

        if !ALLOWED_THEME_ASSET_MIMES.contains(&asset.mime_type.as_str()) {
            return Err(ThemeAssetError::DisallowedMime {
                key: asset.key.clone(),
                mime: asset.mime_type.clone(),
            });
        }

        if asset.byte_size == 0 || asset.byte_size > MAX_THEME_ASSET_BYTES {
            return Err(ThemeAssetError::AssetTooLarge {
                key: asset.key.clone(),
                bytes: asset.byte_size,
                max: MAX_THEME_ASSET_BYTES,
            });
        }
        total_bytes = total_bytes.saturating_add(asset.byte_size);
        if total_bytes > MAX_THEME_TOTAL_ASSET_BYTES {
            return Err(ThemeAssetError::TotalSizeExceeded {
                bytes: total_bytes,
                max: MAX_THEME_TOTAL_ASSET_BYTES,
            });
        }

        if asset.mime_type.starts_with("image/") {
            let (Some(w), Some(h)) = (asset.width_px, asset.height_px) else {
                return Err(ThemeAssetError::InvalidImageDimensions {
                    key: asset.key.clone(),
                    width: asset.width_px.unwrap_or(0),
                    height: asset.height_px.unwrap_or(0),
                });
            };
            if w == 0 || h == 0 || w > MAX_THEME_IMAGE_DIMENSION || h > MAX_THEME_IMAGE_DIMENSION {
                return Err(ThemeAssetError::InvalidImageDimensions {
                    key: asset.key.clone(),
                    width: w,
                    height: h,
                });
            }
            let decoded = (w as usize).saturating_mul(h as usize).saturating_mul(4);
            total_decoded_rgba = total_decoded_rgba.saturating_add(decoded);
            if total_decoded_rgba > decoded_cap {
                return Err(ThemeAssetError::DecodedRgbaBudgetExceeded {
                    key: asset.key.clone(),
                    bytes: total_decoded_rgba,
                    max: decoded_cap,
                });
            }
        }

        if !is_valid_sha256_hex(&asset.sha256) {
            return Err(ThemeAssetError::InvalidSha256 {
                key: asset.key.clone(),
            });
        }
        if asset.license.trim().is_empty() || has_unsafe_control_char(&asset.license) {
            return Err(ThemeAssetError::MissingMetadata {
                key: asset.key.clone(),
                field: "license",
            });
        }
        if asset.provenance.trim().is_empty() || has_unsafe_control_char(&asset.provenance) {
            return Err(ThemeAssetError::MissingMetadata {
                key: asset.key.clone(),
                field: "provenance",
            });
        }
    }

    Ok(())
}
