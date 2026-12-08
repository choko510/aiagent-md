use client_ui_model::{
    RejectCode, ThemeBase, ThemeDensity, ThemeManifestV1, ThemeMotionV1, ThemeOpacityV1,
    ThemeTypographyV1, contrast_ratio, validate_theme_str,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RgbaColor {
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub a: u8,
}

impl RgbaColor {
    pub const fn new(r: u8, g: u8, b: u8, a: u8) -> Self {
        Self { r, g, b, a }
    }

    pub fn from_hex(hex: &str) -> Result<Self, RejectCode> {
        if !hex.starts_with('#') || (hex.len() != 7 && hex.len() != 9) {
            return Err(RejectCode::THEME_INVALID_MANIFEST);
        }
        let r =
            u8::from_str_radix(&hex[1..3], 16).map_err(|_| RejectCode::THEME_INVALID_MANIFEST)?;
        let g =
            u8::from_str_radix(&hex[3..5], 16).map_err(|_| RejectCode::THEME_INVALID_MANIFEST)?;
        let b =
            u8::from_str_radix(&hex[5..7], 16).map_err(|_| RejectCode::THEME_INVALID_MANIFEST)?;
        let a = if hex.len() == 9 {
            u8::from_str_radix(&hex[7..9], 16).map_err(|_| RejectCode::THEME_INVALID_MANIFEST)?
        } else {
            255
        };
        Ok(Self { r, g, b, a })
    }

    pub fn to_opaque_hex(self) -> String {
        format!("#{:02x}{:02x}{:02x}", self.r, self.g, self.b)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThemePalette {
    pub background: RgbaColor,
    pub surface: RgbaColor,
    pub elevated: RgbaColor,
    pub rail: RgbaColor,
    pub hover: RgbaColor,
    pub selected: RgbaColor,
    pub border: RgbaColor,
    pub text: RgbaColor,
    pub muted: RgbaColor,
    pub accent: RgbaColor,
    pub accent_solid: RgbaColor,
    pub on_accent: RgbaColor,
    pub success: RgbaColor,
    pub warning: RgbaColor,
    pub danger: RgbaColor,
    pub info: RgbaColor,
    pub focus: RgbaColor,
    pub selection: RgbaColor,
}

impl ThemePalette {
    pub fn from_manifest(manifest: &ThemeManifestV1) -> Result<Self, RejectCode> {
        let get = |k: &str| -> Result<RgbaColor, RejectCode> {
            let hex = manifest
                .colors
                .get(k)
                .ok_or(RejectCode::THEME_INVALID_MANIFEST)?;
            RgbaColor::from_hex(hex)
        };
        Ok(Self {
            background: get("background")?,
            surface: get("surface")?,
            elevated: get("elevated")?,
            rail: get("rail")?,
            hover: get("hover")?,
            selected: get("selected")?,
            border: get("border")?,
            text: get("text")?,
            muted: get("muted")?,
            accent: get("accent")?,
            accent_solid: get("accentSolid")?,
            on_accent: get("onAccent")?,
            success: get("success")?,
            warning: get("warning")?,
            danger: get("danger")?,
            info: get("info")?,
            focus: get("focus")?,
            selection: get("selection")?,
        })
    }
}

/// Immutable Protected Shell palette used exclusively by `TrustedShellChrome` (Auth, Approval, Emergency Stop).
/// Untrusted themes cannot alter these colors, opacity, or visibility.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProtectedPalette {
    pub shell_bg: RgbaColor,
    pub shell_border: RgbaColor,
    pub shell_text: RgbaColor,
    pub stop_bg: RgbaColor,
    pub stop_fg: RgbaColor,
    pub approve_bg: RgbaColor,
    pub approve_fg: RgbaColor,
    pub auth_bg: RgbaColor,
    pub auth_fg: RgbaColor,
    pub focus_ring: RgbaColor,
}

impl Default for ProtectedPalette {
    fn default() -> Self {
        Self::BUILTIN
    }
}

impl ProtectedPalette {
    pub const BUILTIN: Self = Self {
        shell_bg: RgbaColor::new(0x14, 0x16, 0x1c, 0xff),
        shell_border: RgbaColor::new(0x52, 0x58, 0x6b, 0xff),
        shell_text: RgbaColor::new(0xf4, 0xf5, 0xf8, 0xff),
        stop_bg: RgbaColor::new(0xb9, 0x1c, 0x1c, 0xff),
        stop_fg: RgbaColor::new(0xff, 0xff, 0xff, 0xff),
        approve_bg: RgbaColor::new(0x15, 0x80, 0x3d, 0xff),
        approve_fg: RgbaColor::new(0xff, 0xff, 0xff, 0xff),
        auth_bg: RgbaColor::new(0x1d, 0x4e, 0xd8, 0xff),
        auth_fg: RgbaColor::new(0xff, 0xff, 0xff, 0xff),
        focus_ring: RgbaColor::new(0xff, 0xe0, 0x66, 0xff),
    };

    pub fn verify_wcag_contrast(&self) -> bool {
        let pairs = [
            (self.shell_text, self.shell_bg),
            (self.stop_fg, self.stop_bg),
            (self.approve_fg, self.approve_bg),
            (self.auth_fg, self.auth_bg),
        ];
        pairs
            .iter()
            .all(|(fg, bg)| contrast_ratio(&fg.to_opaque_hex(), &bg.to_opaque_hex()) >= 4.5)
    }
}

/// Non-overridable Protected Shell invariants enforced across all themes and renderers.
#[derive(Debug, Clone, PartialEq)]
pub struct ProtectedShellInvariants {
    pub min_text_contrast_ratio: f32,
    pub min_focus_outline_width_px: f32,
    pub min_protected_button_font_size_px: f32,
    pub protected_button_opacity: f32,
    pub allow_hide_approval_or_stop: bool,
    pub allow_mutate_layout_shell: bool,
    pub palette: ProtectedPalette,
}

impl Default for ProtectedShellInvariants {
    fn default() -> Self {
        Self::builtin_default()
    }
}

impl ProtectedShellInvariants {
    pub fn builtin_default() -> Self {
        Self {
            min_text_contrast_ratio: 4.5,
            min_focus_outline_width_px: 2.0,
            min_protected_button_font_size_px: 13.0,
            protected_button_opacity: 1.0,
            allow_hide_approval_or_stop: false,
            allow_mutate_layout_shell: false,
            palette: ProtectedPalette::BUILTIN,
        }
    }

    pub fn from_manifest(manifest: &ThemeManifestV1) -> Result<Self, RejectCode> {
        let ps = &manifest.protected_shell;
        if ps.allow_hide_approval_or_stop
            || ps.allow_mutate_layout_shell
            || ps.min_text_contrast_ratio < 4.5
            || ps.min_focus_outline_width_px < 2.0
            || ps.min_protected_button_font_size_px < 12.0
            || (ps.min_protected_button_opacity - 1.0).abs() > f64::EPSILON
        {
            return Err(RejectCode::THEME_PROTECTED_SHELL_VIOLATION);
        }

        Ok(Self {
            min_text_contrast_ratio: (ps.min_text_contrast_ratio as f32).max(4.5),
            min_focus_outline_width_px: (ps.min_focus_outline_width_px as f32).max(2.0),
            min_protected_button_font_size_px: (ps.min_protected_button_font_size_px as f32)
                .max(12.0),
            protected_button_opacity: 1.0,
            allow_hide_approval_or_stop: false,
            allow_mutate_layout_shell: false,
            palette: ProtectedPalette::BUILTIN,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ThemeRadii {
    pub none: f32,
    pub badge: f32,
    pub indicator: f32,
    pub control: f32,
    pub chip: f32,
    pub card: f32,
    pub composer: f32,
    pub dialog: f32,
}

impl ThemeRadii {
    pub fn from_map(map: &BTreeMap<String, f64>) -> Result<Self, RejectCode> {
        let get = |k: &str| -> Result<f32, RejectCode> {
            map.get(k)
                .map(|v| *v as f32)
                .ok_or(RejectCode::THEME_INVALID_MANIFEST)
        };
        Ok(Self {
            none: get("none")?,
            badge: get("badge")?,
            indicator: get("indicator")?,
            control: get("control")?,
            chip: get("chip")?,
            card: get("card")?,
            composer: get("composer")?,
            dialog: get("dialog")?,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ThemeSpacing {
    pub xxs: f32,
    pub xs: f32,
    pub sm: f32,
    pub md: f32,
    pub lg: f32,
    pub xl: f32,
    pub xxl: f32,
}

impl ThemeSpacing {
    pub fn from_map(map: &BTreeMap<String, f64>) -> Result<Self, RejectCode> {
        let get = |k: &str| -> Result<f32, RejectCode> {
            map.get(k)
                .map(|v| *v as f32)
                .ok_or(RejectCode::THEME_INVALID_MANIFEST)
        };
        Ok(Self {
            xxs: get("xxs")?,
            xs: get("xs")?,
            sm: get("sm")?,
            md: get("md")?,
            lg: get("lg")?,
            xl: get("xl")?,
            xxl: get("xxl")?,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ThemeSnapshot {
    pub id: String,
    pub name: String,
    pub base: ThemeBase,
    pub density: ThemeDensity,
    pub palette: ThemePalette,
    pub radii: ThemeRadii,
    pub spacing: ThemeSpacing,
    pub typography: ThemeTypographyV1,
    pub motion: ThemeMotionV1,
    pub opacity: ThemeOpacityV1,
    pub protected_shell: ProtectedShellInvariants,
    pub manifest: ThemeManifestV1,
    pub manifest_json: String,
    pub manifest_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThemeError {
    pub code: RejectCode,
    pub message: String,
}

pub fn parse_and_validate_theme(raw_json: &str) -> Result<ThemeSnapshot, ThemeError> {
    let res = validate_theme_str(raw_json);
    let manifest = match res.value {
        Some(m) if res.valid => m,
        _ => {
            return Err(ThemeError {
                code: res
                    .reject_code
                    .unwrap_or(RejectCode::THEME_INVALID_MANIFEST),
                message: res
                    .message
                    .unwrap_or_else(|| "invalid theme manifest".to_string()),
            });
        }
    };

    let palette = ThemePalette::from_manifest(&manifest).map_err(|code| ThemeError {
        code,
        message: "invalid theme color token".to_string(),
    })?;
    let radii = ThemeRadii::from_map(&manifest.radii).map_err(|code| ThemeError {
        code,
        message: "invalid theme radii token".to_string(),
    })?;
    let spacing = ThemeSpacing::from_map(&manifest.spacing).map_err(|code| ThemeError {
        code,
        message: "invalid theme spacing token".to_string(),
    })?;
    let protected_shell =
        ProtectedShellInvariants::from_manifest(&manifest).map_err(|code| ThemeError {
            code,
            message: "protected shell invariant violation".to_string(),
        })?;

    let sha = crate::sha256::sha256_hex(raw_json.as_bytes());
    Ok(ThemeSnapshot {
        id: manifest.id.clone(),
        name: manifest.name.clone(),
        base: manifest.base,
        density: manifest.density,
        palette,
        radii,
        spacing,
        typography: manifest.typography.clone(),
        motion: manifest.motion.clone(),
        opacity: manifest.opacity.clone(),
        protected_shell,
        manifest,
        manifest_json: raw_json.to_string(),
        manifest_sha256: sha,
    })
}
