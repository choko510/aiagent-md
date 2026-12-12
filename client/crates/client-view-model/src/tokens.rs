use client_theme::{ProtectedPalette, RgbaColor, ThemeBase, ThemeDensity, ThemeTokens};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Normalized color scheme for CSS `color-scheme` and native dark/light branching.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ColorScheme {
    Dark,
    Light,
}

/// Numeric RGBA palette tokens for native GPU renderers (e.g., Windows `egui`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct NumericPaletteTokens {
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

/// Immutable numeric colors for the Protected Trusted Shell (cannot be altered by untrusted themes).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct NumericProtectedPaletteTokens {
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

impl From<ProtectedPalette> for NumericProtectedPaletteTokens {
    fn from(p: ProtectedPalette) -> Self {
        Self {
            shell_bg: p.shell_bg,
            shell_border: p.shell_border,
            shell_text: p.shell_text,
            stop_bg: p.stop_bg,
            stop_fg: p.stop_fg,
            approve_bg: p.approve_bg,
            approve_fg: p.approve_fg,
            auth_bg: p.auth_bg,
            auth_fg: p.auth_fg,
            focus_ring: p.focus_ring,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct NumericRadiiTokens {
    pub none: f32,
    pub badge: f32,
    pub indicator: f32,
    pub control: f32,
    pub chip: f32,
    pub card: f32,
    pub composer: f32,
    pub dialog: f32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct NumericSpacingTokens {
    pub xxs: f32,
    pub xs: f32,
    pub sm: f32,
    pub md: f32,
    pub lg: f32,
    pub xl: f32,
    pub xxl: f32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct NumericTypographyTokens {
    pub font_family: String,
    pub base_font_size_px: f32,
    pub base_line_height: f32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct NumericMotionTokens {
    pub reduced_motion: bool,
    pub transition_ms: i64,
    pub toast_duration_ms: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct NumericOpacityTokens {
    pub surface: f32,
    pub elevated: f32,
    pub backdrop: f32,
    pub disabled: f32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct NumericProtectedShellTokens {
    pub min_text_contrast_ratio: f32,
    pub min_focus_outline_width_px: f32,
    pub min_protected_button_font_size_px: f32,
    pub protected_button_opacity: f32,
    pub palette: NumericProtectedPaletteTokens,
}

/// Complete numeric design token bundle for Windows `egui` and native renderers.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct NumericDesignTokens {
    pub base: ThemeBase,
    pub density: ThemeDensity,
    pub colors: NumericPaletteTokens,
    pub radii: NumericRadiiTokens,
    pub spacing: NumericSpacingTokens,
    pub typography: NumericTypographyTokens,
    pub motion: NumericMotionTokens,
    pub opacity: NumericOpacityTokens,
    pub protected_shell: NumericProtectedShellTokens,
}

/// Single-source projection of [`ThemeTokens`] (`client_theme::ThemeSnapshot`) into:
/// 1. CSS Custom Properties (`css_custom_properties` + `to_css_root_block()`) for Web / Android / iOS DOM renderers.
/// 2. Strongly-typed numeric tokens (`numeric`) for Windows `egui` native GPU rendering.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DesignTokensProjection {
    pub theme_id: String,
    pub theme_name: String,
    pub manifest_sha256: String,
    pub color_scheme: ColorScheme,
    pub css_custom_properties: BTreeMap<String, String>,
    pub numeric: NumericDesignTokens,
}

impl DesignTokensProjection {
    /// Projects validated [`ThemeTokens`] into both CSS Custom Properties and numeric tokens.
    pub fn from_theme(tokens: &ThemeTokens) -> Self {
        let color_scheme = match tokens.base {
            ThemeBase::Light => ColorScheme::Light,
            ThemeBase::Dark | ThemeBase::Oled | ThemeBase::HighContrast => ColorScheme::Dark,
        };

        let p = &tokens.palette;
        let r = &tokens.radii;
        let s = &tokens.spacing;
        let ps = &tokens.protected_shell;
        let pp = ProtectedPalette::BUILTIN;

        let mut css = BTreeMap::new();

        // V8 core shorthand custom properties (aligned with ui-shared/fixtures/v8/tokens_v8.json)
        css.insert("--rail".into(), rgba_to_css_hex(p.rail));
        css.insert("--bg".into(), rgba_to_css_hex(p.background));
        css.insert("--side".into(), rgba_to_css_hex(p.surface));
        css.insert("--raised".into(), rgba_to_css_hex(p.elevated));
        css.insert("--hover".into(), rgba_to_css_hex(p.hover));
        css.insert("--selected".into(), rgba_to_css_hex(p.selected));
        css.insert("--line".into(), rgba_to_css_hex(p.border));
        css.insert("--fg".into(), rgba_to_css_hex(p.text));
        css.insert("--muted".into(), rgba_to_css_hex(p.muted));
        css.insert("--accent".into(), rgba_to_css_hex(p.accent));
        css.insert("--solid".into(), rgba_to_css_hex(p.accent_solid));
        css.insert("--green".into(), rgba_to_css_hex(p.success));

        // Full semantic color tokens
        css.insert(
            "--aiagent-color-background".into(),
            rgba_to_css_hex(p.background),
        );
        css.insert("--aiagent-color-surface".into(), rgba_to_css_hex(p.surface));
        css.insert(
            "--aiagent-color-elevated".into(),
            rgba_to_css_hex(p.elevated),
        );
        css.insert("--aiagent-color-rail".into(), rgba_to_css_hex(p.rail));
        css.insert("--aiagent-color-hover".into(), rgba_to_css_hex(p.hover));
        css.insert(
            "--aiagent-color-selected".into(),
            rgba_to_css_hex(p.selected),
        );
        css.insert("--aiagent-color-border".into(), rgba_to_css_hex(p.border));
        css.insert("--aiagent-color-text".into(), rgba_to_css_hex(p.text));
        css.insert("--aiagent-color-muted".into(), rgba_to_css_hex(p.muted));
        css.insert("--aiagent-color-accent".into(), rgba_to_css_hex(p.accent));
        css.insert(
            "--aiagent-color-accent-solid".into(),
            rgba_to_css_hex(p.accent_solid),
        );
        css.insert(
            "--aiagent-color-on-accent".into(),
            rgba_to_css_hex(p.on_accent),
        );
        css.insert("--aiagent-color-success".into(), rgba_to_css_hex(p.success));
        css.insert("--aiagent-color-warning".into(), rgba_to_css_hex(p.warning));
        css.insert("--aiagent-color-danger".into(), rgba_to_css_hex(p.danger));
        css.insert("--aiagent-color-info".into(), rgba_to_css_hex(p.info));
        css.insert("--aiagent-color-focus".into(), rgba_to_css_hex(p.focus));
        css.insert(
            "--aiagent-color-selection".into(),
            rgba_to_css_hex(p.selection),
        );

        // Radii
        css.insert("--aiagent-radius-none".into(), px(r.none));
        css.insert("--aiagent-radius-badge".into(), px(r.badge));
        css.insert("--aiagent-radius-indicator".into(), px(r.indicator));
        css.insert("--aiagent-radius-control".into(), px(r.control));
        css.insert("--aiagent-radius-chip".into(), px(r.chip));
        css.insert("--aiagent-radius-card".into(), px(r.card));
        css.insert("--aiagent-radius-composer".into(), px(r.composer));
        css.insert("--aiagent-radius-dialog".into(), px(r.dialog));

        // Spacing
        css.insert("--aiagent-space-xxs".into(), px(s.xxs));
        css.insert("--aiagent-space-xs".into(), px(s.xs));
        css.insert("--aiagent-space-sm".into(), px(s.sm));
        css.insert("--aiagent-space-md".into(), px(s.md));
        css.insert("--aiagent-space-lg".into(), px(s.lg));
        css.insert("--aiagent-space-xl".into(), px(s.xl));
        css.insert("--aiagent-space-xxl".into(), px(s.xxl));

        // Typography & Motion & Opacity
        css.insert(
            "--aiagent-font-family".into(),
            sanitize_css_value(&tokens.typography.font_family),
        );
        css.insert(
            "--aiagent-font-size-base".into(),
            px(tokens.typography.base_font_size_px as f32),
        );
        css.insert(
            "--aiagent-line-height-base".into(),
            format!("{:.3}", tokens.typography.base_line_height)
                .trim_end_matches('0')
                .trim_end_matches('.')
                .to_string(),
        );
        css.insert(
            "--aiagent-transition-ms".into(),
            format!(
                "{}ms",
                if tokens.motion.reduced_motion {
                    0
                } else {
                    tokens.motion.transition_ms.max(0)
                }
            ),
        );
        css.insert(
            "--aiagent-opacity-surface".into(),
            format_float(tokens.opacity.surface as f32),
        );
        css.insert(
            "--aiagent-opacity-elevated".into(),
            format_float(tokens.opacity.elevated as f32),
        );
        css.insert(
            "--aiagent-opacity-backdrop".into(),
            format_float(tokens.opacity.backdrop as f32),
        );
        css.insert(
            "--aiagent-opacity-disabled".into(),
            format_float(tokens.opacity.disabled as f32),
        );

        // Immutable Protected Shell CSS tokens (always pinned to ProtectedPalette::BUILTIN)
        css.insert(
            "--aiagent-protected-bg".into(),
            rgba_to_css_hex(pp.shell_bg),
        );
        css.insert(
            "--aiagent-protected-border".into(),
            rgba_to_css_hex(pp.shell_border),
        );
        css.insert(
            "--aiagent-protected-text".into(),
            rgba_to_css_hex(pp.shell_text),
        );
        css.insert(
            "--aiagent-protected-stop-bg".into(),
            rgba_to_css_hex(pp.stop_bg),
        );
        css.insert(
            "--aiagent-protected-stop-fg".into(),
            rgba_to_css_hex(pp.stop_fg),
        );
        css.insert(
            "--aiagent-protected-approve-bg".into(),
            rgba_to_css_hex(pp.approve_bg),
        );
        css.insert(
            "--aiagent-protected-approve-fg".into(),
            rgba_to_css_hex(pp.approve_fg),
        );
        css.insert(
            "--aiagent-protected-auth-bg".into(),
            rgba_to_css_hex(pp.auth_bg),
        );
        css.insert(
            "--aiagent-protected-auth-fg".into(),
            rgba_to_css_hex(pp.auth_fg),
        );
        css.insert(
            "--aiagent-protected-focus-ring".into(),
            rgba_to_css_hex(pp.focus_ring),
        );
        css.insert(
            "--aiagent-protected-focus-width".into(),
            px(ps.min_focus_outline_width_px.max(2.0)),
        );
        css.insert(
            "--aiagent-protected-button-font-size".into(),
            px(ps.min_protected_button_font_size_px.max(12.0)),
        );
        css.insert("--aiagent-protected-button-opacity".into(), "1".into());

        let numeric = NumericDesignTokens {
            base: tokens.base,
            density: tokens.density,
            colors: NumericPaletteTokens {
                background: p.background,
                surface: p.surface,
                elevated: p.elevated,
                rail: p.rail,
                hover: p.hover,
                selected: p.selected,
                border: p.border,
                text: p.text,
                muted: p.muted,
                accent: p.accent,
                accent_solid: p.accent_solid,
                on_accent: p.on_accent,
                success: p.success,
                warning: p.warning,
                danger: p.danger,
                info: p.info,
                focus: p.focus,
                selection: p.selection,
            },
            radii: NumericRadiiTokens {
                none: r.none,
                badge: r.badge,
                indicator: r.indicator,
                control: r.control,
                chip: r.chip,
                card: r.card,
                composer: r.composer,
                dialog: r.dialog,
            },
            spacing: NumericSpacingTokens {
                xxs: s.xxs,
                xs: s.xs,
                sm: s.sm,
                md: s.md,
                lg: s.lg,
                xl: s.xl,
                xxl: s.xxl,
            },
            typography: NumericTypographyTokens {
                font_family: tokens.typography.font_family.clone(),
                base_font_size_px: tokens.typography.base_font_size_px as f32,
                base_line_height: tokens.typography.base_line_height as f32,
            },
            motion: NumericMotionTokens {
                reduced_motion: tokens.motion.reduced_motion,
                transition_ms: tokens.motion.transition_ms,
                toast_duration_ms: tokens.motion.toast_duration_ms,
            },
            opacity: NumericOpacityTokens {
                surface: tokens.opacity.surface as f32,
                elevated: tokens.opacity.elevated as f32,
                backdrop: tokens.opacity.backdrop as f32,
                disabled: tokens.opacity.disabled as f32,
            },
            protected_shell: NumericProtectedShellTokens {
                min_text_contrast_ratio: ps.min_text_contrast_ratio.max(4.5),
                min_focus_outline_width_px: ps.min_focus_outline_width_px.max(2.0),
                min_protected_button_font_size_px: ps.min_protected_button_font_size_px.max(12.0),
                protected_button_opacity: 1.0,
                palette: NumericProtectedPaletteTokens::from(pp),
            },
        };

        Self {
            theme_id: tokens.id.clone(),
            theme_name: tokens.name.clone(),
            manifest_sha256: tokens.manifest_sha256.clone(),
            color_scheme,
            css_custom_properties: css,
            numeric,
        }
    }

    /// Renders a deterministic CSS `:root { ... }` block suitable for Web / Mobile WebView DOM injection.
    pub fn to_css_root_block(&self) -> String {
        let mut out = String::with_capacity(64 + self.css_custom_properties.len() * 44);
        out.push_str(":root {\n  color-scheme: ");
        out.push_str(match self.color_scheme {
            ColorScheme::Dark => "dark",
            ColorScheme::Light => "light",
        });
        out.push_str(";\n");
        for (k, v) in &self.css_custom_properties {
            out.push_str("  ");
            out.push_str(k);
            out.push_str(": ");
            write_sanitized_css_value(&mut out, v);
            out.push_str(";\n");
        }
        out.push_str("}\n");
        out
    }
}

pub fn rgba_to_css_hex(c: RgbaColor) -> String {
    if c.a == 0xff {
        format!("#{:02x}{:02x}{:02x}", c.r, c.g, c.b)
    } else {
        format!("#{:02x}{:02x}{:02x}{:02x}", c.r, c.g, c.b, c.a)
    }
}

fn px(v: f32) -> String {
    let mut s = format_float(v);
    s.push_str("px");
    s
}

fn format_float(v: f32) -> String {
    if (v - v.round()).abs() < 1e-4 {
        format!("{}", v.round() as i64)
    } else {
        format!("{v:.3}")
            .trim_end_matches('0')
            .trim_end_matches('.')
            .to_string()
    }
}

fn write_sanitized_css_value(out: &mut String, raw: &str) {
    if !raw
        .bytes()
        .any(|b| matches!(b, b';' | b'{' | b'}' | b'\n' | b'\r' | b'\0'))
    {
        out.push_str(raw);
        return;
    }
    for c in raw.chars() {
        if !matches!(c, ';' | '{' | '}' | '\n' | '\r' | '\0') {
            out.push(c);
        }
    }
}

fn sanitize_css_value(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    write_sanitized_css_value(&mut out, raw);
    out
}

#[cfg(test)]
mod r2_tokens_tests {
    use super::*;
    use client_theme::builtin_dark;
    use std::hint::black_box;
    use std::time::Instant;

    #[test]
    fn tokens_css_root_block_sanitization_and_parity() {
        let mut theme = builtin_dark();
        theme.typography.font_family = "Inter; } body { display:none\r\n\0, sans-serif".to_string();
        let proj = DesignTokensProjection::from_theme(&theme);
        let css = proj.to_css_root_block();
        assert!(css.starts_with(":root {\n"));
        assert!(css.ends_with("}\n"));
        assert!(!css.contains("display:none\r"));
        assert!(!css.contains('\0'));
        assert!(css.contains("  --aiagent-font-family: Inter  body  display:none, sans-serif;\n"));
        assert!(css.contains("  --aiagent-radius-card: "));
    }

    #[test]
    #[ignore = "Release micro-benchmark for DesignTokensProjection::to_css_root_block; run with: cargo test -p client-view-model --release bench_tokens_css_root_block -- --ignored --nocapture"]
    fn bench_tokens_css_root_block() {
        let theme = builtin_dark();
        let proj = DesignTokensProjection::from_theme(&theme);
        let iters = 5000usize;
        for _ in 0..100 {
            black_box(proj.to_css_root_block());
        }
        let mut times = Vec::with_capacity(iters);
        for _ in 0..iters {
            let t0 = Instant::now();
            black_box(proj.to_css_root_block());
            times.push(t0.elapsed().as_nanos() as u64);
        }
        times.sort_unstable();
        println!(
            "to_css_root_block: iters={iters} P50={:.2}us P95={:.2}us P99={:.2}us",
            times[iters / 2] as f64 / 1000.0,
            times[(iters * 95) / 100] as f64 / 1000.0,
            times[(iters * 99) / 100] as f64 / 1000.0
        );
    }
}
