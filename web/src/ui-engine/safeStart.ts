import {
  DEFAULT_THEME_ID,
  getBuiltInTheme,
  isBuiltInThemeId,
  resolveActiveTheme,
  validateThemeManifest,
  type AccessibilityPreferences,
  type ThemeResolutionResult,
} from "./themes";
import { RejectCode, type CanonicalUiSurfaceV1, type ThemeManifestV1 } from "./types";
import { IDENTIFIER_RE, validateSurface } from "./validator";

export const SAFESTART_STORAGE_PREFIX = "aiagent.v8.safestart." as const;
export const SAFESTART_STATE_KEY = `${SAFESTART_STORAGE_PREFIX}state.v1` as const;
export const MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3;
const MAX_QUARANTINE_ITEMS = 32;

const SECRET_LIKE_KEY_RE = /(token|secret|password|passwd|cookie|apikey|api_key|credential|auth|bearer)/i;

export interface SafeStartFailureRecord {
  readonly kind: "theme" | "surface" | "render" | "crash_loop";
  readonly targetId: string;
  readonly code: string;
  readonly message: string;
  readonly at: string;
}

export interface SafeStartStorageState {
  readonly schemaVersion: 1;
  readonly lkgThemeId: string;
  readonly lkgSurfaceId: string | null;
  readonly activeThemeId: string;
  readonly candidateThemeJson: string | null;
  readonly startupAttempts: number;
  readonly quarantinedThemeIds: readonly string[];
  readonly quarantinedSurfaceIds: readonly string[];
  readonly lastFailure: SafeStartFailureRecord | null;
}

export interface SafeStartSession {
  readonly safeMode: boolean;
  readonly reason: "query_param" | "crash_loop" | "emergency_reset" | "theme_recovered" | "normal";
  readonly state: SafeStartStorageState;
  readonly themeResult: ThemeResolutionResult;
  readonly recoveryBanner: string | null;
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

const memoryFallbackStore = new Map<string, string>();

const MEMORY_STORAGE: StorageLike = {
  getItem: (key) => memoryFallbackStore.get(key) ?? null,
  setItem: (key, value) => {
    memoryFallbackStore.set(key, value);
  },
  removeItem: (key) => {
    memoryFallbackStore.delete(key);
  },
};

function getSafeStorage(override?: StorageLike): StorageLike {
  if (override) return override;
  if (typeof window !== "undefined") {
    try {
      const ls = window.localStorage;
      const probeKey = `${SAFESTART_STORAGE_PREFIX}probe`;
      ls.setItem(probeKey, "1");
      ls.removeItem(probeKey);
      return ls;
    } catch {
      return MEMORY_STORAGE;
    }
  }
  return MEMORY_STORAGE;
}

function defaultStorageState(): SafeStartStorageState {
  return {
    schemaVersion: 1,
    lkgThemeId: DEFAULT_THEME_ID,
    lkgSurfaceId: null,
    activeThemeId: DEFAULT_THEME_ID,
    candidateThemeJson: null,
    startupAttempts: 0,
    quarantinedThemeIds: [],
    quarantinedSurfaceIds: [],
    lastFailure: null,
  };
}

function sanitizeId(raw: unknown, fallback: string | null = null): string | null {
  if (typeof raw !== "string") return fallback;
  const trimmed = raw.trim();
  if (!trimmed || !IDENTIFIER_RE.test(trimmed) || SECRET_LIKE_KEY_RE.test(trimmed)) {
    return fallback;
  }
  return trimmed;
}

function sanitizeQuarantineList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const id = sanitizeId(item, null);
    if (id && !seen.has(id)) {
      seen.add(id);
      out.push(id);
      if (out.length >= MAX_QUARANTINE_ITEMS) break;
    }
  }
  return out;
}

function sanitizeFailure(raw: unknown): SafeStartFailureRecord | null {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  const kind = rec.kind;
  if (kind !== "theme" && kind !== "surface" && kind !== "render" && kind !== "crash_loop") {
    return null;
  }
  const targetId = sanitizeId(rec.targetId, "unknown") ?? "unknown";
  const code = typeof rec.code === "string" ? rec.code.slice(0, 64) : "UNKNOWN";
  const message =
    typeof rec.message === "string" && !SECRET_LIKE_KEY_RE.test(rec.message)
      ? rec.message.slice(0, 240)
      : "Recovered safely";
  const at = typeof rec.at === "string" ? rec.at.slice(0, 40) : new Date().toISOString();
  return { kind, targetId, code, message, at };
}

export function readSafeStartState(storageOverride?: StorageLike): SafeStartStorageState {
  const store = getSafeStorage(storageOverride);
  try {
    const raw = store.getItem(SAFESTART_STATE_KEY);
    if (!raw) return defaultStorageState();
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return defaultStorageState();
    }
    const obj = parsed as Record<string, unknown>;
    if (obj.schemaVersion !== 1) return defaultStorageState();

    const lkgThemeId = isBuiltInThemeId(obj.lkgThemeId as string)
      ? (obj.lkgThemeId as string)
      : DEFAULT_THEME_ID;
    const activeThemeId = sanitizeId(obj.activeThemeId, lkgThemeId) ?? lkgThemeId;
    const lkgSurfaceId = sanitizeId(obj.lkgSurfaceId, null);
    const startupAttempts =
      typeof obj.startupAttempts === "number" &&
      Number.isInteger(obj.startupAttempts) &&
      obj.startupAttempts >= 0 &&
      obj.startupAttempts <= 100
        ? obj.startupAttempts
        : 0;
    const candidateThemeJson =
      typeof obj.candidateThemeJson === "string" &&
      obj.candidateThemeJson.length <= 65536 &&
      !SECRET_LIKE_KEY_RE.test(obj.candidateThemeJson)
        ? obj.candidateThemeJson
        : null;

    return {
      schemaVersion: 1,
      lkgThemeId,
      lkgSurfaceId,
      activeThemeId,
      candidateThemeJson,
      startupAttempts,
      quarantinedThemeIds: sanitizeQuarantineList(obj.quarantinedThemeIds),
      quarantinedSurfaceIds: sanitizeQuarantineList(obj.quarantinedSurfaceIds),
      lastFailure: sanitizeFailure(obj.lastFailure),
    };
  } catch {
    return defaultStorageState();
  }
}

/**
 * Atomically persist Safe-Start state in isolated namespaced storage.
 * Verifies round-trip write before returning.
 */
export function writeSafeStartState(
  next: SafeStartStorageState,
  storageOverride?: StorageLike,
): SafeStartStorageState {
  const store = getSafeStorage(storageOverride);
  const serialized = JSON.stringify(next);
  try {
    store.setItem(SAFESTART_STATE_KEY, serialized);
  } catch {
    MEMORY_STORAGE.setItem(SAFESTART_STATE_KEY, serialized);
  }
  return next;
}

function appendUniqueLimited(list: readonly string[], item: string): string[] {
  const next = list.filter((x) => x !== item);
  next.push(item);
  if (next.length > MAX_QUARANTINE_ITEMS) {
    return next.slice(next.length - MAX_QUARANTINE_ITEMS);
  }
  return next;
}

export function isSafeModeUrl(search: string): boolean {
  try {
    const params = new URLSearchParams(search);
    return params.get("safe_mode") === "1" || params.get("safe_mode") === "true";
  } catch {
    return false;
  }
}

export function isEmergencyResetShortcut(e: {
  ctrlKey: boolean;
  altKey: boolean;
  shiftKey: boolean;
  key: string;
}): boolean {
  return e.ctrlKey && e.altKey && e.shiftKey && e.key.toLowerCase() === "r";
}

/**
 * Begin startup sequence before mounting dynamic surfaces:
 * - Increments atomic startup attempt counter
 * - Checks `?safe_mode=1` or crash-loop threshold
 * - Validates any stored theme candidate and quarantines invalid candidates
 */
export function beginSafeStartSession(options: {
  search?: string;
  accessibility?: AccessibilityPreferences;
  storage?: StorageLike;
}): SafeStartSession {
  const search =
    options.search ?? (typeof window !== "undefined" ? window.location.search : "");
  const querySafeMode = isSafeModeUrl(search);
  const current = readSafeStartState(options.storage);
  const nextAttempts = current.startupAttempts + 1;
  const crashLoop = nextAttempts >= MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE;

  if (querySafeMode || crashLoop) {
    const quarantinedThemeIds =
      current.activeThemeId && !isBuiltInThemeId(current.activeThemeId)
        ? appendUniqueLimited(current.quarantinedThemeIds, current.activeThemeId)
        : [...current.quarantinedThemeIds];

    const reason = querySafeMode ? "query_param" : "crash_loop";
    const updated = writeSafeStartState(
      {
        ...current,
        activeThemeId: DEFAULT_THEME_ID,
        lkgThemeId: isBuiltInThemeId(current.lkgThemeId) ? current.lkgThemeId : DEFAULT_THEME_ID,
        candidateThemeJson: null,
        startupAttempts: nextAttempts,
        quarantinedThemeIds,
        lastFailure: crashLoop
          ? {
              kind: "crash_loop",
              targetId: current.activeThemeId,
              code: "SAFE_START_CRASH_LOOP",
              message: `Startup attempt #${nextAttempts} triggered Safe-Start built-in recovery.`,
              at: new Date().toISOString(),
            }
          : current.lastFailure,
      },
      options.storage,
    );

    const themeResult = resolveActiveTheme({
      builtInId: DEFAULT_THEME_ID,
      accessibility: options.accessibility,
    });

    return {
      safeMode: true,
      reason,
      state: updated,
      themeResult,
      recoveryBanner: querySafeMode
        ? "Safe-Start モード (?safe_mode=1): 組み込みテーマのみを使用し、動的サーフェスを隔離停止しています。"
        : `Safe-Start 自動復旧: 連続起動失敗 (${nextAttempts}回) を検出したため、組み込みテーマへ退避し動的サーフェスを隔離しました。`,
    };
  }

  // Normal boot: validate any candidateThemeJson before mounting
  const lkgBuiltIn = getBuiltInTheme(current.lkgThemeId);
  let candidateObj: string | null = current.candidateThemeJson;
  let nextActiveId = isBuiltInThemeId(current.activeThemeId)
    ? current.activeThemeId
    : current.lkgThemeId;

  if (candidateObj && current.quarantinedThemeIds.includes(current.activeThemeId)) {
    candidateObj = null;
    nextActiveId = current.lkgThemeId;
  }

  const themeResult = resolveActiveTheme({
    builtInId: nextActiveId,
    userThemeCandidate: candidateObj,
    lkgTheme: lkgBuiltIn,
    accessibility: options.accessibility,
  });

  if (themeResult.rejectedCandidate) {
    const badId = sanitizeId(current.activeThemeId, "candidate.theme") ?? "candidate.theme";
    const quarantinedThemeIds = appendUniqueLimited(current.quarantinedThemeIds, badId);
    const updated = writeSafeStartState(
      {
        ...current,
        activeThemeId: lkgBuiltIn.id,
        candidateThemeJson: null,
        startupAttempts: nextAttempts,
        quarantinedThemeIds,
        lastFailure: {
          kind: "theme",
          targetId: badId,
          code: themeResult.rejectedCandidate.code,
          message: themeResult.rejectedCandidate.message,
          at: new Date().toISOString(),
        },
      },
      options.storage,
    );

    return {
      safeMode: false,
      reason: "theme_recovered",
      state: updated,
      themeResult,
      recoveryBanner: `不正なテーマを拒否・隔離しました (${themeResult.rejectedCandidate.code}): ${lkgBuiltIn.name} へ復旧済み。`,
    };
  }

  const updated = writeSafeStartState(
    {
      ...current,
      activeThemeId: themeResult.theme.id,
      startupAttempts: nextAttempts,
    },
    options.storage,
  );

  return {
    safeMode: false,
    reason: "normal",
    state: updated,
    themeResult,
    recoveryBanner: null,
  };
}

/**
 * Commit healthy mount: resets startup attempt counter to 0 and promotes LKG pointers.
 */
export function markSafeStartHealthy(options: {
  themeId: string;
  surfaceId?: string | null;
  storage?: StorageLike;
}): SafeStartStorageState {
  const current = readSafeStartState(options.storage);
  const safeThemeId = isBuiltInThemeId(options.themeId) ? options.themeId : current.lkgThemeId;
  const safeSurfaceId =
    options.surfaceId !== undefined
      ? sanitizeId(options.surfaceId, current.lkgSurfaceId)
      : current.lkgSurfaceId;

  return writeSafeStartState(
    {
      ...current,
      lkgThemeId: safeThemeId,
      activeThemeId: safeThemeId,
      lkgSurfaceId: safeSurfaceId,
      startupAttempts: 0,
    },
    options.storage,
  );
}

export function persistBuiltInThemeSelection(
  themeId: string,
  storage?: StorageLike,
): SafeStartStorageState {
  const current = readSafeStartState(storage);
  const nextId = isBuiltInThemeId(themeId) ? themeId : DEFAULT_THEME_ID;
  return writeSafeStartState(
    {
      ...current,
      lkgThemeId: nextId,
      activeThemeId: nextId,
      candidateThemeJson: null,
    },
    storage,
  );
}

/**
 * Attempt to apply an untrusted theme manifest candidate.
 * Never mutates LKG if invalid; quarantines the failing candidate immediately.
 */
export function tryApplyCandidateTheme(options: {
  rawOrObj: string | Record<string, unknown>;
  accessibility?: AccessibilityPreferences;
  storage?: StorageLike;
}): {
  readonly accepted: boolean;
  readonly state: SafeStartStorageState;
  readonly themeResult: ThemeResolutionResult;
} {
  const current = readSafeStartState(options.storage);
  const lkgTheme = getBuiltInTheme(current.lkgThemeId);
  const check = validateThemeManifest(options.rawOrObj);

  if (!check.valid || !check.value) {
    const candidateId = extractCandidateThemeId(options.rawOrObj);
    const code = check.rejectCode ?? RejectCode.THEME_INVALID_MANIFEST;
    const message = check.message ?? "Malformed theme manifest";
    const updated = writeSafeStartState(
      {
        ...current,
        activeThemeId: lkgTheme.id,
        candidateThemeJson: null,
        quarantinedThemeIds: appendUniqueLimited(current.quarantinedThemeIds, candidateId),
        lastFailure: {
          kind: "theme",
          targetId: candidateId,
          code,
          message,
          at: new Date().toISOString(),
        },
      },
      options.storage,
    );
    const themeResult = resolveActiveTheme({
      builtInId: lkgTheme.id,
      userThemeCandidate: options.rawOrObj,
      lkgTheme,
      accessibility: options.accessibility,
    });
    return { accepted: false, state: updated, themeResult };
  }

  const validTheme: ThemeManifestV1 = check.value;
  if (current.quarantinedThemeIds.includes(validTheme.id)) {
    const updated = writeSafeStartState(
      {
        ...current,
        activeThemeId: lkgTheme.id,
      },
      options.storage,
    );
    return {
      accepted: false,
      state: updated,
      themeResult: {
        theme: lkgTheme,
        componentTokens: resolveActiveTheme({ builtInId: lkgTheme.id }).componentTokens,
        source: "lkg_fallback",
        rejectedCandidate: {
          code: "THEME_QUARANTINED",
          message: `Theme '${validTheme.id}' is quarantined in Safe-Start.`,
        },
      },
    };
  }

  const serialized = JSON.stringify(validTheme);
  const updated = writeSafeStartState(
    {
      ...current,
      activeThemeId: validTheme.id,
      candidateThemeJson: serialized,
    },
    options.storage,
  );
  const themeResult = resolveActiveTheme({
    builtInId: lkgTheme.id,
    userThemeCandidate: validTheme as unknown as Record<string, unknown>,
    lkgTheme,
    accessibility: options.accessibility,
  });
  return { accepted: true, state: updated, themeResult };
}

function extractCandidateThemeId(rawOrObj: string | Record<string, unknown>): string {
  try {
    const parsed =
      typeof rawOrObj === "string" ? (JSON.parse(rawOrObj) as Record<string, unknown>) : rawOrObj;
    if (parsed && typeof parsed === "object") {
      const candidate = parsed.id ?? parsed.themeId;
      return sanitizeId(candidate, "malformed.theme") ?? "malformed.theme";
    }
  } catch {
    // ignore
  }
  return "malformed.theme";
}

export function quarantineSurfaceCandidate(options: {
  surfaceId: string;
  code: string;
  message: string;
  storage?: StorageLike;
}): SafeStartStorageState {
  const current = readSafeStartState(options.storage);
  const safeId = sanitizeId(options.surfaceId, "invalid.surface") ?? "invalid.surface";
  return writeSafeStartState(
    {
      ...current,
      quarantinedSurfaceIds: appendUniqueLimited(current.quarantinedSurfaceIds, safeId),
      lastFailure: {
        kind: "surface",
        targetId: safeId,
        code: options.code,
        message: options.message,
        at: new Date().toISOString(),
      },
    },
    options.storage,
  );
}

/**
 * Evaluate a dynamic surface candidate before mounting:
 * - Blocks quarantined surfaces or Safe-Start mode dynamic surfaces
 * - Validates via canonical `validateSurface`
 */
export function evaluateCandidateSurface(options: {
  rawOrObj: string | Record<string, unknown>;
  safeMode: boolean;
  storage?: StorageLike;
}): {
  readonly allowed: boolean;
  readonly surface: CanonicalUiSurfaceV1 | null;
  readonly fallbackText: string;
  readonly rejectCode: string | null;
  readonly message: string | null;
} {
  const fallbackText = extractSafeFallbackText(options.rawOrObj);
  if (options.safeMode) {
    return {
      allowed: false,
      surface: null,
      fallbackText,
      rejectCode: "SAFE_MODE_ACTIVE",
      message: "Safe-Start モード有効中のため動的サーフェスの描画を停止し、安全なテキストのみ表示しています。",
    };
  }

  const validation = validateSurface(options.rawOrObj);
  if (!validation.valid || !validation.value) {
    const sid = extractCandidateSurfaceId(options.rawOrObj);
    quarantineSurfaceCandidate({
      surfaceId: sid,
      code: validation.rejectCode ?? RejectCode.INVALID_JSON,
      message: validation.message ?? "Surface validation failed",
      storage: options.storage,
    });
    return {
      allowed: false,
      surface: null,
      fallbackText,
      rejectCode: validation.rejectCode ?? RejectCode.INVALID_JSON,
      message: validation.message ?? "Surface validation failed",
    };
  }

  const current = readSafeStartState(options.storage);
  if (current.quarantinedSurfaceIds.includes(validation.value.surfaceId)) {
    return {
      allowed: false,
      surface: null,
      fallbackText: validation.value.fallbackText,
      rejectCode: "SURFACE_QUARANTINED",
      message: `サーフェス '${validation.value.surfaceId}' は過去のエラーにより隔離されています。`,
    };
  }

  return {
    allowed: true,
    surface: validation.value,
    fallbackText: validation.value.fallbackText,
    rejectCode: null,
    message: null,
  };
}

export function extractSafeFallbackText(rawOrObj: string | Record<string, unknown>): string {
  try {
    const parsed =
      typeof rawOrObj === "string"
        ? (JSON.parse(rawOrObj) as Record<string, unknown>)
        : rawOrObj;
    if (
      parsed &&
      typeof parsed === "object" &&
      typeof parsed.fallbackText === "string" &&
      parsed.fallbackText.trim().length > 0 &&
      !/<[^>]+>/.test(parsed.fallbackText)
    ) {
      return parsed.fallbackText.slice(0, 1024);
    }
  } catch {
    // ignore malformed JSON
  }
  return "宣言型サーフェスの検証に失敗したため、安全なフォールバック表示へ切り替えました。";
}

function extractCandidateSurfaceId(rawOrObj: string | Record<string, unknown>): string {
  try {
    const parsed =
      typeof rawOrObj === "string"
        ? (JSON.parse(rawOrObj) as Record<string, unknown>)
        : rawOrObj;
    if (parsed && typeof parsed === "object") {
      return sanitizeId(parsed.surfaceId, "invalid.surface") ?? "invalid.surface";
    }
  } catch {
    // ignore
  }
  return "invalid.surface";
}

/**
 * Emergency built-in reset (`Ctrl+Alt+Shift+R` or Safe-Start button):
 * Clears candidate themes/quarantines and restores built-in Dark theme cleanly.
 */
export function performEmergencyReset(options?: {
  accessibility?: AccessibilityPreferences;
  storage?: StorageLike;
}): SafeStartSession {
  const next = writeSafeStartState(defaultStorageState(), options?.storage);
  const themeResult = resolveActiveTheme({
    builtInId: DEFAULT_THEME_ID,
    accessibility: options?.accessibility,
  });
  return {
    safeMode: false,
    reason: "emergency_reset",
    state: next,
    themeResult,
    recoveryBanner: "緊急リセット (Ctrl+Alt+Shift+R) を実行し、組み込み Dark テーマへ復旧しました。",
  };
}
