import { type StorageLike } from "../../ui-engine/safeStart";
import {
  DEFAULT_THEME_ID,
  isBuiltInThemeId,
  resolveActiveTheme,
  type ThemeResolutionResult,
  validateThemeManifest,
} from "../../ui-engine/themes";
import type { ThemeManifestV1 } from "../../ui-engine/types";
import { IDENTIFIER_RE, validateSurface } from "../../ui-engine/validator";
import type { ApplyStudioThemeInput, ApplyStudioThemeResult, StudioLkgRecord } from "./componentContracts";
import type { StudioReleaseDto } from "./contracts";

export const STUDIO_LKG_STORAGE_PREFIX = "aiagent.v8.studio.lkg.v1" as const;
export const STUDIO_LKG_STORAGE_KEY = `${STUDIO_LKG_STORAGE_PREFIX}.record` as const;

const MAX_QUARANTINE_IDS = 32;
const MAX_THEME_JSON_LENGTH = 131_072;

export const SECRET_LIKE_KEY_RE =
  /(token|secret|password|passwd|cookie|apikey|api_key|credential|auth|bearer|private_key|privatekey)/i;

const SECRET_LIKE_VALUE_RE =
  /(bearer\s+[a-z0-9._-]+|sk-[a-z0-9]{16,}|ghp_[a-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|password\s*[:=]|api_?key\s*[:=]|secret\s*[:=]|token\s*[:=])/i;

const FORBIDDEN_PROTO_KEYS = new Set(["__proto__", "prototype", "constructor"]);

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
      const probeKey = `${STUDIO_LKG_STORAGE_PREFIX}.probe`;
      ls.setItem(probeKey, "1");
      ls.removeItem(probeKey);
      return ls;
    } catch {
      return MEMORY_STORAGE;
    }
  }
  return MEMORY_STORAGE;
}

function defaultStudioLkgRecord(revocationEpoch = 0): StudioLkgRecord {
  return {
    schemaVersion: 1,
    revocationEpoch,
    attemptingReleaseId: null,
    attemptingThemeJson: null,
    lkgReleaseId: null,
    lkgThemeJson: null,
    quarantinedReleaseIds: [],
    lastFaultReason: null,
  };
}

function sanitizeReleaseId(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || !IDENTIFIER_RE.test(trimmed) || SECRET_LIKE_KEY_RE.test(trimmed)) {
    return null;
  }
  return trimmed;
}

function sanitizeFaultReason(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || SECRET_LIKE_KEY_RE.test(trimmed) || SECRET_LIKE_VALUE_RE.test(trimmed)) {
    return null;
  }
  return trimmed.slice(0, 128);
}

function sanitizeThemeJson(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  if (raw.length === 0 || raw.length > MAX_THEME_JSON_LENGTH) return null;
  if (SECRET_LIKE_VALUE_RE.test(raw)) return null;
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (hasForbiddenPrototypeOrSecretData(parsed)) return null;
    const check = validateThemeManifest(raw);
    if (!check.valid || !check.value) return null;
    return JSON.stringify(check.value);
  } catch {
    return null;
  }
}

function sanitizeQuarantineList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const id = sanitizeReleaseId(item);
    if (id && !seen.has(id)) {
      seen.add(id);
      out.push(id);
      if (out.length >= MAX_QUARANTINE_IDS) break;
    }
  }
  return out;
}

function appendUniqueLimited(list: readonly string[], item: string): string[] {
  const safeId = sanitizeReleaseId(item);
  if (!safeId) return [...list];
  const next = list.filter((x) => x !== safeId);
  next.push(safeId);
  if (next.length > MAX_QUARANTINE_IDS) {
    return next.slice(next.length - MAX_QUARANTINE_IDS);
  }
  return next;
}

export function hasForbiddenPrototypeOrSecretData(value: unknown, depth = 0): boolean {
  if (depth > 32) return true;
  if (value === null || value === undefined || typeof value === "boolean" || typeof value === "number") {
    return false;
  }
  if (typeof value === "string") {
    return SECRET_LIKE_VALUE_RE.test(value);
  }
  if (Array.isArray(value)) {
    return value.some((item) => hasForbiddenPrototypeOrSecretData(item, depth + 1));
  }
  if (typeof value === "object") {
    const keys = Object.getOwnPropertyNames(value);
    for (const key of keys) {
      if (FORBIDDEN_PROTO_KEYS.has(key) || SECRET_LIKE_KEY_RE.test(key)) {
        return true;
      }
      const child = (value as Record<string, unknown>)[key];
      if (hasForbiddenPrototypeOrSecretData(child, depth + 1)) {
        return true;
      }
    }
    return false;
  }
  return true;
}

function writeStudioLkgRecord(next: StudioLkgRecord, storage?: StorageLike): StudioLkgRecord {
  const store = getSafeStorage(storage);
  const safeRecord: StudioLkgRecord = {
    schemaVersion: 1,
    revocationEpoch:
      typeof next.revocationEpoch === "number" && Number.isInteger(next.revocationEpoch) && next.revocationEpoch >= 0
        ? next.revocationEpoch
        : 0,
    attemptingReleaseId: sanitizeReleaseId(next.attemptingReleaseId),
    attemptingThemeJson: sanitizeThemeJson(next.attemptingThemeJson),
    lkgReleaseId: sanitizeReleaseId(next.lkgReleaseId),
    lkgThemeJson: sanitizeThemeJson(next.lkgThemeJson),
    quarantinedReleaseIds: sanitizeQuarantineList(next.quarantinedReleaseIds),
    lastFaultReason: sanitizeFaultReason(next.lastFaultReason),
  };
  const serialized = JSON.stringify(safeRecord);
  try {
    store.setItem(STUDIO_LKG_STORAGE_KEY, serialized);
  } catch {
    MEMORY_STORAGE.setItem(STUDIO_LKG_STORAGE_KEY, serialized);
  }
  return safeRecord;
}

export function readStudioLkgRecord(storage?: StorageLike): StudioLkgRecord {
  const store = getSafeStorage(storage);
  try {
    const raw = store.getItem(STUDIO_LKG_STORAGE_KEY);
    if (!raw) return defaultStudioLkgRecord();
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return defaultStudioLkgRecord();
    }
    const obj = parsed as Record<string, unknown>;
    if (obj.schemaVersion !== 1) {
      return defaultStudioLkgRecord();
    }
    const revocationEpoch =
      typeof obj.revocationEpoch === "number" &&
      Number.isInteger(obj.revocationEpoch) &&
      obj.revocationEpoch >= 0 &&
      obj.revocationEpoch <= 1_000_000_000
        ? obj.revocationEpoch
        : 0;

    return {
      schemaVersion: 1,
      revocationEpoch,
      attemptingReleaseId: sanitizeReleaseId(obj.attemptingReleaseId),
      attemptingThemeJson: sanitizeThemeJson(obj.attemptingThemeJson),
      lkgReleaseId: sanitizeReleaseId(obj.lkgReleaseId),
      lkgThemeJson: sanitizeThemeJson(obj.lkgThemeJson),
      quarantinedReleaseIds: sanitizeQuarantineList(obj.quarantinedReleaseIds),
      lastFaultReason: sanitizeFaultReason(obj.lastFaultReason),
    };
  } catch {
    return defaultStudioLkgRecord();
  }
}

function validateThemeReleaseForActivation(
  release: StudioReleaseDto,
  maxRevocationEpoch: number,
  quarantinedSet: ReadonlySet<string>,
): { valid: true; theme: ThemeManifestV1 } | { valid: false; reason: string; shouldQuarantine: boolean } {
  if (release.status === "REVOKED") {
    return { valid: false, reason: "THEME_REVOKED", shouldQuarantine: false };
  }
  if (release.status === "QUARANTINED" || quarantinedSet.has(release.id)) {
    return { valid: false, reason: "THEME_QUARANTINED", shouldQuarantine: true };
  }
  if (release.revocationEpoch > maxRevocationEpoch) {
    return { valid: false, reason: "REVOCATION_EPOCH_MISMATCH", shouldQuarantine: false };
  }
  if (typeof release.artifactSha256 !== "string" || release.artifactSha256.trim().length === 0) {
    return { valid: false, reason: "MISSING_ARTIFACT_SHA256", shouldQuarantine: true };
  }
  if (hasForbiddenPrototypeOrSecretData(release.artifact)) {
    return { valid: false, reason: "FORBIDDEN_PROTOTYPE_OR_SECRET_KEY", shouldQuarantine: true };
  }
  const check = validateThemeManifest(release.artifact);
  if (!check.valid || !check.value) {
    return {
      valid: false,
      reason: check.rejectCode ?? "THEME_INVALID_MANIFEST",
      shouldQuarantine: true,
    };
  }
  return { valid: true, theme: check.value };
}

function resolveFallbackTheme(options: {
  lkgRelease: StudioReleaseDto | null;
  storedLkgReleaseId: string | null;
  storedLkgThemeJson: string | null;
  quarantinedSet: ReadonlySet<string>;
  excludedReleaseIds: ReadonlySet<string>;
  revocationEpoch: number;
  builtInFallbackId: ApplyStudioThemeInput["builtInFallbackId"];
  accessibility: ApplyStudioThemeInput["accessibility"];
}): {
  readonly themeResult: ThemeResolutionResult;
  readonly activeReleaseId: string | null;
} {
  const safeBuiltInId = isBuiltInThemeId(options.builtInFallbackId)
    ? options.builtInFallbackId
    : DEFAULT_THEME_ID;

  // 1. Prefer verified server LKG release
  if (
    options.lkgRelease &&
    !options.excludedReleaseIds.has(options.lkgRelease.id) &&
    !options.quarantinedSet.has(options.lkgRelease.id)
  ) {
    const check = validateThemeReleaseForActivation(
      options.lkgRelease,
      options.revocationEpoch,
      options.quarantinedSet,
    );
    if (check.valid) {
      const resolved = resolveActiveTheme({
        builtInId: safeBuiltInId,
        userThemeCandidate: check.theme as unknown as Record<string, unknown>,
        accessibility: options.accessibility,
      });
      if (!resolved.rejectedCandidate) {
        return {
          themeResult: {
            ...resolved,
            source: resolved.source === "user" ? "lkg_fallback" : resolved.source,
          },
          activeReleaseId: options.lkgRelease.id,
        };
      }
    }
  }

  // 2. Fall back to locally persisted LKG JSON if non-quarantined & not excluded
  if (
    options.storedLkgThemeJson &&
    (!options.storedLkgReleaseId ||
      (!options.excludedReleaseIds.has(options.storedLkgReleaseId) &&
        !options.quarantinedSet.has(options.storedLkgReleaseId)))
  ) {
    const localCheck = validateThemeManifest(options.storedLkgThemeJson);
    if (localCheck.valid && localCheck.value && !hasForbiddenPrototypeOrSecretData(localCheck.value)) {
      const resolved = resolveActiveTheme({
        builtInId: safeBuiltInId,
        userThemeCandidate: localCheck.value as unknown as Record<string, unknown>,
        accessibility: options.accessibility,
      });
      if (!resolved.rejectedCandidate) {
        return {
          themeResult: {
            ...resolved,
            source: resolved.source === "user" ? "lkg_fallback" : resolved.source,
          },
          activeReleaseId: options.storedLkgReleaseId,
        };
      }
    }
  }

  // 3. Built-in fallback (builtin.dark)
  const builtInResult = resolveActiveTheme({
    builtInId: safeBuiltInId,
    accessibility: options.accessibility,
  });
  return {
    themeResult: {
      ...builtInResult,
      source:
        builtInResult.source === "builtin" ? "builtin_fallback" : builtInResult.source,
    },
    activeReleaseId: null,
  };
}

export function reconcileStudioThemeActivation(input: ApplyStudioThemeInput): ApplyStudioThemeResult {
  const { studioState, accessibility, forceSafeMode, storage } = input;
  const safeBuiltInId = isBuiltInThemeId(input.builtInFallbackId)
    ? input.builtInFallbackId
    : DEFAULT_THEME_ID;
  const serverEpoch =
    typeof studioState.revocationEpoch === "number" &&
    Number.isInteger(studioState.revocationEpoch) &&
    studioState.revocationEpoch >= 0
      ? studioState.revocationEpoch
      : 0;

  const stored = readStudioLkgRecord(storage);

  // Safe-mode / emergency lock takes top priority
  if (forceSafeMode) {
    if (stored.revocationEpoch > serverEpoch) {
      writeStudioLkgRecord(defaultStudioLkgRecord(serverEpoch), storage);
    } else {
      const epochAdvanced = stored.revocationEpoch < serverEpoch;
      writeStudioLkgRecord(
        {
          ...stored,
          revocationEpoch: Math.max(stored.revocationEpoch, serverEpoch),
          attemptingReleaseId: null,
          attemptingThemeJson: null,
          ...(epochAdvanced ? { lkgReleaseId: null, lkgThemeJson: null } : {}),
        },
        storage,
      );
    }
    const builtInTheme = resolveActiveTheme({
      builtInId: safeBuiltInId,
      accessibility,
    });
    return {
      safeMode: true,
      themeResult: builtInTheme,
      activeReleaseId: null,
      usedFallback: Boolean(studioState.activeThemeRelease),
      quarantinedReleaseId: null,
      faultReason: "SAFE_MODE_ACTIVE",
      banner: "Safe-Start モード有効中のため、組み込みテーマのみを適用しています。",
    };
  }

  // Revocation epoch fencing: stored epoch ahead of server epoch -> discard stale local state immediately
  if (stored.revocationEpoch > serverEpoch) {
    writeStudioLkgRecord(
      {
        ...defaultStudioLkgRecord(serverEpoch),
        lastFaultReason: "REVOCATION_EPOCH_FENCE",
      },
      storage,
    );
    const fallbackBuiltIn = resolveActiveTheme({
      builtInId: safeBuiltInId,
      accessibility,
    });
    return {
      safeMode: false,
      themeResult: {
        ...fallbackBuiltIn,
        source: fallbackBuiltIn.source === "builtin" ? "builtin_fallback" : fallbackBuiltIn.source,
      },
      activeReleaseId: null,
      usedFallback: true,
      quarantinedReleaseId: null,
      faultReason: "REVOCATION_EPOCH_FENCE",
      banner: "古いローカル状態 (revocationEpoch 不整合) を破棄し、組み込みテーマへフォールバックしました。",
    };
  }

  // Server epoch advanced -> invalidate cached theme JSON from pre-revocation epoch
  let workingRecord: StudioLkgRecord =
    stored.revocationEpoch < serverEpoch
      ? {
          ...stored,
          revocationEpoch: serverEpoch,
          attemptingReleaseId: null,
          attemptingThemeJson: null,
          lkgReleaseId: null,
          lkgThemeJson: null,
        }
      : stored;

  const activeRelease = studioState.activeThemeRelease;
  const excludedIds = new Set<string>();

  // Check if activeThemeRelease is REVOKED or QUARANTINED
  if (activeRelease && (activeRelease.status === "REVOKED" || activeRelease.status === "QUARANTINED")) {
    excludedIds.add(activeRelease.id);
    const isQuarantined = activeRelease.status === "QUARANTINED";
    const faultReason = isQuarantined ? "THEME_QUARANTINED" : "THEME_REVOKED";
    const nextQuarantined = isQuarantined
      ? appendUniqueLimited(workingRecord.quarantinedReleaseIds, activeRelease.id)
      : [...workingRecord.quarantinedReleaseIds];
    const nextLkgId = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgReleaseId;
    const nextLkgJson = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgThemeJson;

    workingRecord = writeStudioLkgRecord(
      {
        ...workingRecord,
        revocationEpoch: serverEpoch,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
        lkgReleaseId: nextLkgId,
        lkgThemeJson: nextLkgJson,
        quarantinedReleaseIds: nextQuarantined,
        lastFaultReason: faultReason,
      },
      storage,
    );

    const fallback = resolveFallbackTheme({
      lkgRelease: studioState.lkgThemeRelease,
      storedLkgReleaseId: workingRecord.lkgReleaseId,
      storedLkgThemeJson: workingRecord.lkgThemeJson,
      quarantinedSet: new Set(workingRecord.quarantinedReleaseIds),
      excludedReleaseIds: excludedIds,
      revocationEpoch: serverEpoch,
      builtInFallbackId: safeBuiltInId,
      accessibility,
    });

    return {
      safeMode: false,
      themeResult: fallback.themeResult,
      activeReleaseId: fallback.activeReleaseId,
      usedFallback: true,
      quarantinedReleaseId: isQuarantined ? activeRelease.id : null,
      faultReason,
      banner:
        faultReason === "THEME_REVOKED"
          ? `失効済みテーマ (${activeRelease.id}) を無効化し、安全なテーマへ復旧しました。`
          : `隔離済みテーマ (${activeRelease.id}) の適用を停止し、安全なテーマへ復旧しました。`,
    };
  }

  // Crash-on-previous-attempt detection: attemptingReleaseId matches activeThemeRelease.id
  if (
    workingRecord.attemptingReleaseId !== null &&
    activeRelease &&
    workingRecord.attemptingReleaseId === activeRelease.id
  ) {
    const faultReason = "PREVIOUS_RENDER_CRASH_OR_INCOMPLETE";
    excludedIds.add(activeRelease.id);
    const nextQuarantined = appendUniqueLimited(workingRecord.quarantinedReleaseIds, activeRelease.id);
    const nextLkgId = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgReleaseId;
    const nextLkgJson = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgThemeJson;

    workingRecord = writeStudioLkgRecord(
      {
        ...workingRecord,
        revocationEpoch: serverEpoch,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
        lkgReleaseId: nextLkgId,
        lkgThemeJson: nextLkgJson,
        quarantinedReleaseIds: nextQuarantined,
        lastFaultReason: faultReason,
      },
      storage,
    );

    const fallback = resolveFallbackTheme({
      lkgRelease: studioState.lkgThemeRelease,
      storedLkgReleaseId: workingRecord.lkgReleaseId,
      storedLkgThemeJson: workingRecord.lkgThemeJson,
      quarantinedSet: new Set(workingRecord.quarantinedReleaseIds),
      excludedReleaseIds: excludedIds,
      revocationEpoch: serverEpoch,
      builtInFallbackId: safeBuiltInId,
      accessibility,
    });

    return {
      safeMode: false,
      themeResult: fallback.themeResult,
      activeReleaseId: fallback.activeReleaseId,
      usedFallback: true,
      quarantinedReleaseId: activeRelease.id,
      faultReason,
      banner: `前回マウント未完了/クラッシュを検出したためテーマ '${activeRelease.id}' を自動隔離し、LKG へ復旧しました。`,
    };
  }

  // No active custom theme release -> clear stale attempting pointer and use built-in theme
  if (!activeRelease) {
    if (
      workingRecord.attemptingReleaseId !== null ||
      workingRecord.attemptingThemeJson !== null ||
      workingRecord.revocationEpoch !== stored.revocationEpoch
    ) {
      writeStudioLkgRecord(
        {
          ...workingRecord,
          revocationEpoch: serverEpoch,
          attemptingReleaseId: null,
          attemptingThemeJson: null,
        },
        storage,
      );
    }
    return {
      safeMode: false,
      themeResult: resolveActiveTheme({
        builtInId: safeBuiltInId,
        accessibility,
      }),
      activeReleaseId: null,
      usedFallback: false,
      quarantinedReleaseId: null,
      faultReason: null,
      banner: null,
    };
  }

  // Active release must be in ACTIVE status
  if (activeRelease.status !== "ACTIVE") {
    const faultReason = `THEME_STATUS_${activeRelease.status}`;
    excludedIds.add(activeRelease.id);
    workingRecord = writeStudioLkgRecord(
      {
        ...workingRecord,
        revocationEpoch: serverEpoch,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
        lastFaultReason: faultReason,
      },
      storage,
    );
    const fallback = resolveFallbackTheme({
      lkgRelease: studioState.lkgThemeRelease,
      storedLkgReleaseId: workingRecord.lkgReleaseId,
      storedLkgThemeJson: workingRecord.lkgThemeJson,
      quarantinedSet: new Set(workingRecord.quarantinedReleaseIds),
      excludedReleaseIds: excludedIds,
      revocationEpoch: serverEpoch,
      builtInFallbackId: safeBuiltInId,
      accessibility,
    });
    return {
      safeMode: false,
      themeResult: fallback.themeResult,
      activeReleaseId: fallback.activeReleaseId,
      usedFallback: true,
      quarantinedReleaseId: null,
      faultReason,
      banner: `テーマ '${activeRelease.id}' は ACTIVE 状態ではないため (${activeRelease.status}) フォールバックしました。`,
    };
  }

  const quarantinedSet = new Set(workingRecord.quarantinedReleaseIds);
  const validation = validateThemeReleaseForActivation(activeRelease, serverEpoch, quarantinedSet);

  if (!validation.valid) {
    excludedIds.add(activeRelease.id);
    const nextQuarantined = validation.shouldQuarantine
      ? appendUniqueLimited(workingRecord.quarantinedReleaseIds, activeRelease.id)
      : [...workingRecord.quarantinedReleaseIds];
    const nextLkgId = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgReleaseId;
    const nextLkgJson = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgThemeJson;

    workingRecord = writeStudioLkgRecord(
      {
        ...workingRecord,
        revocationEpoch: serverEpoch,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
        lkgReleaseId: nextLkgId,
        lkgThemeJson: nextLkgJson,
        quarantinedReleaseIds: nextQuarantined,
        lastFaultReason: validation.reason,
      },
      storage,
    );

    const fallback = resolveFallbackTheme({
      lkgRelease: studioState.lkgThemeRelease,
      storedLkgReleaseId: workingRecord.lkgReleaseId,
      storedLkgThemeJson: workingRecord.lkgThemeJson,
      quarantinedSet: new Set(workingRecord.quarantinedReleaseIds),
      excludedReleaseIds: excludedIds,
      revocationEpoch: serverEpoch,
      builtInFallbackId: safeBuiltInId,
      accessibility,
    });

    return {
      safeMode: false,
      themeResult: fallback.themeResult,
      activeReleaseId: fallback.activeReleaseId,
      usedFallback: true,
      quarantinedReleaseId: validation.shouldQuarantine ? activeRelease.id : null,
      faultReason: validation.reason,
      banner: `テーマ '${activeRelease.id}' のクライアント検証に失敗 (${validation.reason}) したため、安全なテーマへフォールバックしました。`,
    };
  }

  // Resolve verified LKG object to pass to resolveActiveTheme as defense-in-depth
  let verifiedLkgTheme: ThemeManifestV1 | null = null;
  if (
    studioState.lkgThemeRelease &&
    studioState.lkgThemeRelease.id !== activeRelease.id &&
    !quarantinedSet.has(studioState.lkgThemeRelease.id)
  ) {
    const lkgValidation = validateThemeReleaseForActivation(
      studioState.lkgThemeRelease,
      serverEpoch,
      quarantinedSet,
    );
    if (lkgValidation.valid) {
      verifiedLkgTheme = lkgValidation.theme;
    }
  }

  const themeResult = resolveActiveTheme({
    builtInId: safeBuiltInId,
    userThemeCandidate: validation.theme as unknown as Record<string, unknown>,
    lkgTheme: verifiedLkgTheme,
    accessibility,
  });

  if (themeResult.rejectedCandidate) {
    const faultReason = String(themeResult.rejectedCandidate.code || "THEME_INVALID_MANIFEST");
    excludedIds.add(activeRelease.id);
    const nextLkgId = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgReleaseId;
    const nextLkgJson = workingRecord.lkgReleaseId === activeRelease.id ? null : workingRecord.lkgThemeJson;
    workingRecord = writeStudioLkgRecord(
      {
        ...workingRecord,
        revocationEpoch: serverEpoch,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
        lkgReleaseId: nextLkgId,
        lkgThemeJson: nextLkgJson,
        quarantinedReleaseIds: appendUniqueLimited(workingRecord.quarantinedReleaseIds, activeRelease.id),
        lastFaultReason: faultReason,
      },
      storage,
    );
    const fallback = resolveFallbackTheme({
      lkgRelease: studioState.lkgThemeRelease,
      storedLkgReleaseId: workingRecord.lkgReleaseId,
      storedLkgThemeJson: workingRecord.lkgThemeJson,
      quarantinedSet: new Set(workingRecord.quarantinedReleaseIds),
      excludedReleaseIds: excludedIds,
      revocationEpoch: serverEpoch,
      builtInFallbackId: safeBuiltInId,
      accessibility,
    });
    return {
      safeMode: false,
      themeResult: fallback.themeResult,
      activeReleaseId: fallback.activeReleaseId,
      usedFallback: true,
      quarantinedReleaseId: activeRelease.id,
      faultReason,
      banner: `テーマ '${activeRelease.id}' が拒否されたため (${faultReason}) フォールバックしました。`,
    };
  }

  // Record attemptingReleaseId before mount completes
  writeStudioLkgRecord(
    {
      ...workingRecord,
      revocationEpoch: serverEpoch,
      attemptingReleaseId: activeRelease.id,
      attemptingThemeJson: JSON.stringify(validation.theme),
      lastFaultReason: null,
    },
    storage,
  );

  return {
    safeMode: false,
    themeResult,
    activeReleaseId: activeRelease.id,
    usedFallback: false,
    quarantinedReleaseId: null,
    faultReason: null,
    banner: null,
  };
}

export function evaluateWidgetSurfaceWithQuarantine(
  release: StudioReleaseDto,
  safeMode: boolean,
  revocationEpoch: number,
  storage?: StorageLike,
): { allowed: boolean; reason: string | null; quarantined: boolean } {
  if (safeMode) {
    return { allowed: false, reason: "SAFE_MODE_ACTIVE", quarantined: false };
  }

  const record = readStudioLkgRecord(storage);
  if (record.quarantinedReleaseIds.includes(release.id) || release.status === "QUARANTINED") {
    return { allowed: false, reason: "RELEASE_QUARANTINED", quarantined: true };
  }

  if (release.status !== "ACTIVE") {
    return { allowed: false, reason: `RELEASE_STATUS_${release.status}`, quarantined: false };
  }

  if (release.revocationEpoch > revocationEpoch) {
    return { allowed: false, reason: "REVOCATION_EPOCH_EXCEEDED", quarantined: false };
  }

  if (hasForbiddenPrototypeOrSecretData(release.artifact)) {
    const reason = "FORBIDDEN_PROTOTYPE_OR_SECRET_KEY";
    writeStudioLkgRecord(
      {
        ...record,
        quarantinedReleaseIds: appendUniqueLimited(record.quarantinedReleaseIds, release.id),
        lastFaultReason: reason,
      },
      storage,
    );
    return { allowed: false, reason, quarantined: true };
  }

  const validation = validateSurface(release.artifact);
  if (!validation.valid || !validation.value) {
    const reason = validation.rejectCode ?? "INVALID_SURFACE";
    writeStudioLkgRecord(
      {
        ...record,
        quarantinedReleaseIds: appendUniqueLimited(record.quarantinedReleaseIds, release.id),
        lastFaultReason: reason,
      },
      storage,
    );
    return { allowed: false, reason, quarantined: true };
  }

  return { allowed: true, reason: null, quarantined: false };
}

export function markStudioRenderCompleted(releaseId: string, storage?: StorageLike): void {
  const safeId = sanitizeReleaseId(releaseId);
  if (!safeId) return;
  const record = readStudioLkgRecord(storage);
  if (record.attemptingReleaseId !== safeId) {
    return;
  }
  const verifiedThemeJson = sanitizeThemeJson(record.attemptingThemeJson);
  if (!verifiedThemeJson) {
    writeStudioLkgRecord(
      {
        ...record,
        attemptingReleaseId: null,
        attemptingThemeJson: null,
      },
      storage,
    );
    return;
  }
  writeStudioLkgRecord(
    {
      ...record,
      lkgReleaseId: safeId,
      lkgThemeJson: verifiedThemeJson,
      attemptingReleaseId: null,
      attemptingThemeJson: null,
      lastFaultReason: null,
    },
    storage,
  );
}

export function clearStudioLkgStorage(storage?: StorageLike): void {
  const store = getSafeStorage(storage);
  try {
    store.removeItem(STUDIO_LKG_STORAGE_KEY);
    store.removeItem(STUDIO_LKG_STORAGE_PREFIX);
  } catch {
    // ignore storage removal errors
  }
  if (!storage && typeof window !== "undefined") {
    try {
      const ls = window.localStorage;
      const toRemove: string[] = [];
      for (let i = 0; i < ls.length; i++) {
        const key = ls.key(i);
        if (key && key.startsWith(STUDIO_LKG_STORAGE_PREFIX)) {
          toRemove.push(key);
        }
      }
      for (const key of toRemove) {
        ls.removeItem(key);
      }
    } catch {
      // ignore
    }
  }
  for (const key of Array.from(memoryFallbackStore.keys())) {
    if (key.startsWith(STUDIO_LKG_STORAGE_PREFIX)) {
      memoryFallbackStore.delete(key);
    }
  }
}
