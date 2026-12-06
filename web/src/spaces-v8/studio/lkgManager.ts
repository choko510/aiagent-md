import type { StorageLike } from "../../ui-engine/safeStart";
import { DEFAULT_THEME_ID, resolveActiveTheme } from "../../ui-engine/themes";
import type { ApplyStudioThemeInput, ApplyStudioThemeResult, StudioLkgRecord } from "./componentContracts";
import type { StudioReleaseDto } from "./contracts";

export function readStudioLkgRecord(_storage?: StorageLike): StudioLkgRecord {
  return {
    schemaVersion: 1,
    revocationEpoch: 0,
    attemptingReleaseId: null,
    attemptingThemeJson: null,
    lkgReleaseId: null,
    lkgThemeJson: null,
    quarantinedReleaseIds: [],
    lastFaultReason: null,
  };
}

export function reconcileStudioThemeActivation(input: ApplyStudioThemeInput): ApplyStudioThemeResult {
  return {
    safeMode: Boolean(input.forceSafeMode),
    themeResult: resolveActiveTheme({
      builtInId: input.builtInFallbackId ?? DEFAULT_THEME_ID,
      accessibility: input.accessibility,
    }),
    activeReleaseId: null,
    usedFallback: false,
    quarantinedReleaseId: null,
    faultReason: null,
    banner: null,
  };
}

export function evaluateWidgetSurfaceWithQuarantine(
  release: StudioReleaseDto,
  _safeMode: boolean,
  _revocationEpoch: number,
  _storage?: StorageLike,
): { allowed: boolean; reason: string | null; quarantined: boolean } {
  return { allowed: release.status === "ACTIVE", reason: null, quarantined: false };
}

export function markStudioRenderCompleted(_releaseId: string, _storage?: StorageLike): void {
  // replaced by UI3-B
}

export function clearStudioLkgStorage(_storage?: StorageLike): void {
  // replaced by UI3-B
}
