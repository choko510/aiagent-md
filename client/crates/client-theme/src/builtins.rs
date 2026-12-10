use crate::snapshot::{ThemeSnapshot, parse_and_validate_theme};

pub const BUILTIN_DARK_JSON: &str = r##"{
  "schemaVersion": 1,
  "id": "builtin.dark",
  "name": "Dark (V8 Default)",
  "base": "dark",
  "colors": {
    "background": "#25262c",
    "surface": "#202126",
    "elevated": "#2d2e36",
    "rail": "#17181c",
    "hover": "#ffffff08",
    "selected": "#383941",
    "border": "#ffffff0d",
    "text": "#e7e7eb",
    "muted": "#9b9da8",
    "accent": "#aaa8fa",
    "accentSolid": "#7773ce",
    "onAccent": "#ffffff",
    "success": "#80c9ab",
    "warning": "#e1ab69",
    "danger": "#ef9999",
    "info": "#82a7da",
    "focus": "#aaa8fa",
    "selection": "#7773ce4d"
  },
  "radii": {
    "none": 0,
    "badge": 3,
    "indicator": 4,
    "control": 6,
    "chip": 7,
    "card": 8,
    "composer": 9,
    "glyph": 10,
    "spaceActive": 12,
    "dialog": 13,
    "avatar": 13,
    "threadAvatar": 9,
    "composerWelcome": 16,
    "spaceIdle": 18
  },
  "spacing": {
    "xxs": 2,
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 28
  },
  "typography": {
    "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
    "baseFontSizePx": 14,
    "baseLineHeight": 1.65
  },
  "density": "comfortable",
  "motion": {
    "reducedMotion": false,
    "transitionMs": 150,
    "toastDurationMs": 2400
  },
  "opacity": {
    "surface": 1.0,
    "elevated": 1.0,
    "backdrop": 0.53,
    "disabled": 0.5
  },
  "assetRefs": {},
  "protectedShell": {
    "minTextContrastRatio": 4.5,
    "minFocusOutlineWidthPx": 2,
    "minProtectedButtonFontSizePx": 13,
    "minProtectedButtonOpacity": 1.0,
    "allowHideApprovalOrStop": false,
    "allowMutateLayoutShell": false
  }
}"##;

pub const BUILTIN_LIGHT_JSON: &str = r##"{
  "schemaVersion": 1,
  "id": "builtin.light",
  "name": "Light (V8)",
  "base": "light",
  "colors": {
    "background": "#fafafa",
    "surface": "#f0f0f4",
    "elevated": "#ffffff",
    "rail": "#e7e7ed",
    "hover": "#00000006",
    "selected": "#e1e1eb",
    "border": "#00000010",
    "text": "#292932",
    "muted": "#767681",
    "accent": "#6860bb",
    "accentSolid": "#7773ce",
    "onAccent": "#ffffff",
    "success": "#328768",
    "warning": "#9f5f14",
    "danger": "#b83232",
    "info": "#2e5c9a",
    "focus": "#6860bb",
    "selection": "#7773ce33"
  },
  "radii": {
    "none": 0,
    "badge": 3,
    "indicator": 4,
    "control": 6,
    "chip": 7,
    "card": 8,
    "composer": 9,
    "glyph": 10,
    "spaceActive": 12,
    "dialog": 13,
    "avatar": 13,
    "threadAvatar": 9,
    "composerWelcome": 16,
    "spaceIdle": 18
  },
  "spacing": {
    "xxs": 2,
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 28
  },
  "typography": {
    "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
    "baseFontSizePx": 14,
    "baseLineHeight": 1.65
  },
  "density": "comfortable",
  "motion": {
    "reducedMotion": false,
    "transitionMs": 150,
    "toastDurationMs": 2400
  },
  "opacity": {
    "surface": 1.0,
    "elevated": 1.0,
    "backdrop": 0.4,
    "disabled": 0.55
  },
  "assetRefs": {},
  "protectedShell": {
    "minTextContrastRatio": 4.5,
    "minFocusOutlineWidthPx": 2,
    "minProtectedButtonFontSizePx": 13,
    "minProtectedButtonOpacity": 1.0,
    "allowHideApprovalOrStop": false,
    "allowMutateLayoutShell": false
  }
}"##;

pub const BUILTIN_OLED_JSON: &str = r##"{
  "schemaVersion": 1,
  "id": "builtin.oled",
  "name": "OLED True Black",
  "base": "oled",
  "colors": {
    "background": "#000000",
    "surface": "#0a0a0d",
    "elevated": "#14151a",
    "rail": "#000000",
    "hover": "#ffffff0c",
    "selected": "#20222b",
    "border": "#ffffff18",
    "text": "#f0f0f5",
    "muted": "#a2a5b2",
    "accent": "#b5b3ff",
    "accentSolid": "#7773ce",
    "onAccent": "#ffffff",
    "success": "#80c9ab",
    "warning": "#e6b373",
    "danger": "#f29d9d",
    "info": "#8ab0e3",
    "focus": "#b5b3ff",
    "selection": "#7773ce59"
  },
  "radii": {
    "none": 0,
    "badge": 3,
    "indicator": 4,
    "control": 6,
    "chip": 7,
    "card": 8,
    "composer": 9,
    "glyph": 10,
    "spaceActive": 12,
    "dialog": 13,
    "avatar": 13,
    "threadAvatar": 9,
    "composerWelcome": 16,
    "spaceIdle": 18
  },
  "spacing": {
    "xxs": 2,
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 28
  },
  "typography": {
    "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
    "baseFontSizePx": 14,
    "baseLineHeight": 1.65
  },
  "density": "comfortable",
  "motion": {
    "reducedMotion": false,
    "transitionMs": 150,
    "toastDurationMs": 2400
  },
  "opacity": {
    "surface": 1.0,
    "elevated": 1.0,
    "backdrop": 0.7,
    "disabled": 0.5
  },
  "assetRefs": {},
  "protectedShell": {
    "minTextContrastRatio": 4.5,
    "minFocusOutlineWidthPx": 2,
    "minProtectedButtonFontSizePx": 13,
    "minProtectedButtonOpacity": 1.0,
    "allowHideApprovalOrStop": false,
    "allowMutateLayoutShell": false
  }
}"##;

pub const BUILTIN_HIGH_CONTRAST_JSON: &str = r##"{
  "schemaVersion": 1,
  "id": "builtin.high_contrast",
  "name": "High Contrast (Accessibility)",
  "base": "high_contrast",
  "colors": {
    "background": "#000000",
    "surface": "#000000",
    "elevated": "#0f0f12",
    "rail": "#000000",
    "hover": "#ffffff1f",
    "selected": "#1f2438",
    "border": "#ffffff80",
    "text": "#ffffff",
    "muted": "#d4d4dc",
    "accent": "#ffe066",
    "accentSolid": "#524dc2",
    "onAccent": "#ffffff",
    "success": "#6ee7b7",
    "warning": "#ffd479",
    "danger": "#ff9e9e",
    "info": "#9ec5ff",
    "focus": "#ffe066",
    "selection": "#ffe0664d"
  },
  "radii": {
    "none": 0,
    "badge": 3,
    "indicator": 4,
    "control": 6,
    "chip": 7,
    "card": 8,
    "composer": 9,
    "glyph": 10,
    "spaceActive": 12,
    "dialog": 13,
    "avatar": 13,
    "threadAvatar": 9,
    "composerWelcome": 16,
    "spaceIdle": 18
  },
  "spacing": {
    "xxs": 2,
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 28
  },
  "typography": {
    "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
    "baseFontSizePx": 15,
    "baseLineHeight": 1.7
  },
  "density": "spacious",
  "motion": {
    "reducedMotion": true,
    "transitionMs": 0,
    "toastDurationMs": 3200
  },
  "opacity": {
    "surface": 1.0,
    "elevated": 1.0,
    "backdrop": 0.8,
    "disabled": 0.65
  },
  "assetRefs": {},
  "protectedShell": {
    "minTextContrastRatio": 7.0,
    "minFocusOutlineWidthPx": 3,
    "minProtectedButtonFontSizePx": 14,
    "minProtectedButtonOpacity": 1.0,
    "allowHideApprovalOrStop": false,
    "allowMutateLayoutShell": false
  }
}"##;

pub fn builtin_dark() -> ThemeSnapshot {
    parse_and_validate_theme(BUILTIN_DARK_JSON).expect("builtin.dark must be valid")
}

pub fn builtin_light() -> ThemeSnapshot {
    parse_and_validate_theme(BUILTIN_LIGHT_JSON).expect("builtin.light must be valid")
}

pub fn builtin_oled() -> ThemeSnapshot {
    parse_and_validate_theme(BUILTIN_OLED_JSON).expect("builtin.oled must be valid")
}

pub fn builtin_high_contrast() -> ThemeSnapshot {
    parse_and_validate_theme(BUILTIN_HIGH_CONTRAST_JSON)
        .expect("builtin.high_contrast must be valid")
}

pub fn builtin_snapshots() -> [ThemeSnapshot; 4] {
    [
        builtin_dark(),
        builtin_light(),
        builtin_oled(),
        builtin_high_contrast(),
    ]
}

pub fn builtin_by_id(id: &str) -> Option<ThemeSnapshot> {
    match id {
        "builtin.dark" => Some(builtin_dark()),
        "builtin.light" => Some(builtin_light()),
        "builtin.oled" => Some(builtin_oled()),
        "builtin.high_contrast" => Some(builtin_high_contrast()),
        _ => None,
    }
}
