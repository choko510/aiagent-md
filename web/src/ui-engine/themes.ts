import validThemesFixture from "../../../ui-shared/fixtures/ir-v1/valid_themes.json";
import tokensV8Fixture from "../../../ui-shared/fixtures/v8/tokens_v8.json";
import { RejectCode, type ThemeManifestV1, type ValidationResult } from "./types";
import { validateTheme } from "./validator";

export type BuiltInThemeId =
  | "builtin.dark"
  | "builtin.light"
  | "builtin.oled"
  | "builtin.high_contrast";

export interface AccessibilityPreferences {
  readonly reducedMotion?: boolean;
  readonly highContrast?: boolean;
  readonly minFontSizePx?: number;
}

export interface ThemeComponentTokens {
  readonly travelSpaceBg: string;
  readonly travelSpaceFg: string;
  readonly travelSpaceActiveBg: string;
  readonly travelSpaceActiveFg: string;
  readonly userAvatarBg: string;
  readonly aiAvatarBg: string;
  readonly avatarFg: string;
  readonly profileBg: string;
  readonly profileFg: string;
  readonly notificationBadgeBg: string;
  readonly notificationBadgeFg: string;
  readonly dialogBackdrop: string;
}

export interface ThemeResolutionResult {
  readonly theme: ThemeManifestV1;
  readonly componentTokens: ThemeComponentTokens;
  readonly source: "builtin" | "user" | "lkg_fallback" | "builtin_fallback" | "accessibility_elevated";
  readonly rejectedCandidate: {
    readonly code: RejectCode | string;
    readonly message: string;
  } | null;
}

export const DEFAULT_THEME_ID: BuiltInThemeId = "builtin.dark";

/**
 * Validate a ThemeManifestV1 string or plain object against canonical IR/theme rules.
 */
export function validateThemeManifest(
  rawOrObj: string | Record<string, unknown>,
): ValidationResult<ThemeManifestV1> {
  return validateTheme(rawOrObj);
}

function buildValidatedBuiltInThemes(): Record<BuiltInThemeId, ThemeManifestV1> {
  const rawThemes = Array.isArray(validThemesFixture.themes) ? validThemesFixture.themes : [];
  const map = new Map<string, ThemeManifestV1>();
  for (const item of rawThemes) {
    const res = validateThemeManifest(item as unknown as Record<string, unknown>);
    if (res.valid && res.value) {
      map.set(res.value.id, res.value);
    }
  }
  const dark = map.get("builtin.dark");
  const light = map.get("builtin.light");
  const oled = map.get("builtin.oled");
  const hc = map.get("builtin.high_contrast");
  if (!dark || !light || !oled || !hc) {
    throw new Error("Built-in theme fixtures failed validation");
  }
  return {
    "builtin.dark": dark,
    "builtin.light": light,
    "builtin.oled": oled,
    "builtin.high_contrast": hc,
  };
}

export const BUILTIN_THEMES: Readonly<Record<BuiltInThemeId, ThemeManifestV1>> =
  buildValidatedBuiltInThemes();

export const BUILTIN_THEME_LIST: readonly ThemeManifestV1[] = [
  BUILTIN_THEMES["builtin.dark"],
  BUILTIN_THEMES["builtin.light"],
  BUILTIN_THEMES["builtin.oled"],
  BUILTIN_THEMES["builtin.high_contrast"],
];

export const V8_LAYOUT_TOKENS = tokensV8Fixture.layout;
export const V8_MOTION_TOKENS = tokensV8Fixture.motion;
export const V8_PROTECTED_INVARIANTS = tokensV8Fixture.protectedShellInvariants;

export function isBuiltInThemeId(id: string | null | undefined): id is BuiltInThemeId {
  return (
    id === "builtin.dark" ||
    id === "builtin.light" ||
    id === "builtin.oled" ||
    id === "builtin.high_contrast"
  );
}

export function getBuiltInTheme(id?: string | null): ThemeManifestV1 {
  if (isBuiltInThemeId(id)) {
    return BUILTIN_THEMES[id];
  }
  return BUILTIN_THEMES[DEFAULT_THEME_ID];
}

export function getComponentTokensForBase(base: ThemeManifestV1["base"]): ThemeComponentTokens {
  const byBase = tokensV8Fixture.themes[base] ?? tokensV8Fixture.themes.dark;
  const c = byBase.components;
  return {
    travelSpaceBg: c.travelSpaceBg,
    travelSpaceFg: c.travelSpaceFg,
    travelSpaceActiveBg: c.travelSpaceActiveBg,
    travelSpaceActiveFg: c.travelSpaceActiveFg,
    userAvatarBg: c.userAvatarBg,
    aiAvatarBg: c.aiAvatarBg,
    avatarFg: c.avatarFg,
    profileBg: c.profileBg,
    profileFg: c.profileFg,
    notificationBadgeBg: c.notificationBadgeBg,
    notificationBadgeFg: c.notificationBadgeFg,
    dialogBackdrop: c.dialogBackdrop,
  };
}

/**
 * Deterministic theme precedence:
 *   1. built-in base (Dark / Light / OLED / HighContrast)
 *   2. validated user theme candidate (rejected -> LKG or built-in fallback; no partial overrides)
 *   3. user accessibility preferences (highContrast / reducedMotion / minFontSizePx)
 *   4. protected trusted controls invariants (opaque, >=13px, min 2px focus outline, no shell mutation)
 */
export function resolveActiveTheme(options: {
  builtInId?: string | null;
  userThemeCandidate?: string | Record<string, unknown> | null;
  lkgTheme?: ThemeManifestV1 | null;
  preferredFallbackBase?: "dark" | "light";
  accessibility?: AccessibilityPreferences;
}): ThemeResolutionResult {
  const fallbackBuiltIn =
    options.preferredFallbackBase === "light"
      ? BUILTIN_THEMES["builtin.light"]
      : BUILTIN_THEMES["builtin.dark"];

  let active: ThemeManifestV1 = isBuiltInThemeId(options.builtInId)
    ? BUILTIN_THEMES[options.builtInId]
    : fallbackBuiltIn;
  let source: ThemeResolutionResult["source"] = "builtin";
  let rejectedCandidate: ThemeResolutionResult["rejectedCandidate"] = null;

  if (options.userThemeCandidate !== undefined && options.userThemeCandidate !== null) {
    const validation = validateThemeManifest(options.userThemeCandidate);
    if (validation.valid && validation.value) {
      active = validation.value;
      source = "user";
    } else {
      rejectedCandidate = {
        code: validation.rejectCode ?? RejectCode.THEME_INVALID_MANIFEST,
        message: validation.message ?? "Theme manifest rejected",
      };
      if (options.lkgTheme) {
        const lkgCheck = validateThemeManifest(options.lkgTheme as unknown as Record<string, unknown>);
        if (lkgCheck.valid && lkgCheck.value) {
          active = lkgCheck.value;
          source = "lkg_fallback";
        } else {
          active = fallbackBuiltIn;
          source = "builtin_fallback";
        }
      } else {
        active = fallbackBuiltIn;
        source = "builtin_fallback";
      }
    }
  }

  // Layer 3: User accessibility preference overrides
  const a11y = options.accessibility;
  if (a11y?.highContrast && active.base !== "high_contrast") {
    active = BUILTIN_THEMES["builtin.high_contrast"];
    if (source === "builtin" || source === "user") {
      source = "accessibility_elevated";
    }
  }

  const reducedMotion = Boolean(a11y?.reducedMotion) || active.motion.reducedMotion;
  const clampedFontSize = Math.min(
    24,
    Math.max(active.typography.baseFontSizePx, a11y?.minFontSizePx ?? 14),
  );

  // Layer 4: Enforce non-overridable protected trusted control invariants
  const enforcedTheme: ThemeManifestV1 = {
    ...active,
    typography: {
      ...active.typography,
      baseFontSizePx: clampedFontSize,
    },
    motion: {
      ...active.motion,
      reducedMotion,
      transitionMs: reducedMotion ? 0 : active.motion.transitionMs,
    },
    protectedShell: {
      minTextContrastRatio: Math.max(4.5, active.protectedShell.minTextContrastRatio),
      minFocusOutlineWidthPx: Math.max(2, active.protectedShell.minFocusOutlineWidthPx),
      minProtectedButtonFontSizePx: Math.max(13, active.protectedShell.minProtectedButtonFontSizePx),
      minProtectedButtonOpacity: 1,
      allowHideApprovalOrStop: false,
      allowMutateLayoutShell: false,
    },
  };

  return {
    theme: enforcedTheme,
    componentTokens: getComponentTokensForBase(enforcedTheme.base),
    source,
    rejectedCandidate,
  };
}

export function readSystemAccessibilityPreferences(): AccessibilityPreferences {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return {};
  }
  try {
    return {
      reducedMotion: window.matchMedia("(prefers-reduced-motion: reduce)").matches,
      highContrast: window.matchMedia("(prefers-contrast: more)").matches,
    };
  } catch {
    return {};
  }
}

export function themeToCssVars(
  theme: ThemeManifestV1,
  componentTokens: ThemeComponentTokens,
): Record<string, string> {
  return {
    "--v8-bg": theme.colors.background,
    "--v8-surface": theme.colors.surface,
    "--v8-elevated": theme.colors.elevated,
    "--v8-rail": theme.colors.rail,
    "--v8-hover": theme.colors.hover,
    "--v8-selected": theme.colors.selected,
    "--v8-border": theme.colors.border,
    "--v8-text": theme.colors.text,
    "--v8-muted": theme.colors.muted,
    "--v8-accent": theme.colors.accent,
    "--v8-accent-solid": theme.colors.accentSolid,
    "--v8-on-accent": theme.colors.onAccent,
    "--v8-success": theme.colors.success,
    "--v8-warning": theme.colors.warning,
    "--v8-danger": theme.colors.danger,
    "--v8-info": theme.colors.info,
    "--v8-focus": theme.colors.focus,
    "--v8-selection": theme.colors.selection,
    "--v8-font-family": theme.typography.fontFamily,
    "--v8-font-size": `${theme.typography.baseFontSizePx}px`,
    "--v8-line-height": String(theme.typography.baseLineHeight),
    "--v8-transition-ms": `${theme.motion.reducedMotion ? 0 : theme.motion.transitionMs}ms`,
    "--v8-radius-control": `${theme.radii.control}px`,
    "--v8-radius-card": `${theme.radii.card}px`,
    "--v8-radius-dialog": `${theme.radii.dialog}px`,
    "--v8-radius-composer": `${theme.radii.composer}px`,
    "--v8-radius-space-idle": `${theme.radii.spaceIdle ?? 18}px`,
    "--v8-radius-space-active": `${theme.radii.spaceActive ?? 12}px`,
    "--v8-focus-width": `${Math.max(2, theme.protectedShell.minFocusOutlineWidthPx)}px`,
    "--v8-protected-btn-font-size": `${Math.max(13, theme.protectedShell.minProtectedButtonFontSizePx)}px`,
    "--v8-protected-btn-opacity": "1",
    "--v8-travel-bg": componentTokens.travelSpaceBg,
    "--v8-travel-fg": componentTokens.travelSpaceFg,
    "--v8-travel-active-bg": componentTokens.travelSpaceActiveBg,
    "--v8-travel-active-fg": componentTokens.travelSpaceActiveFg,
    "--v8-user-avatar-bg": componentTokens.userAvatarBg,
    "--v8-ai-avatar-bg": componentTokens.aiAvatarBg,
    "--v8-avatar-fg": componentTokens.avatarFg,
    "--v8-profile-bg": componentTokens.profileBg,
    "--v8-profile-fg": componentTokens.profileFg,
    "--v8-notif-bg": componentTokens.notificationBadgeBg,
    "--v8-notif-fg": componentTokens.notificationBadgeFg,
    "--v8-dialog-backdrop": componentTokens.dialogBackdrop,
    "colorScheme": theme.base === "light" ? "light" : "dark",
  };
}
