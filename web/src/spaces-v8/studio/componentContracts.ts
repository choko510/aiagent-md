import type { StorageLike } from "../../ui-engine/safeStart";
import type { AccessibilityPreferences, BuiltInThemeId, ThemeResolutionResult } from "../../ui-engine/themes";
import type { StudioPackageKind, StudioReleaseDto, WcagContrastAuditResult } from "./contracts";

export interface PreviewSandboxProps {
  readonly packageKind: StudioPackageKind;
  readonly artifact: Record<string, unknown>;
  readonly baselineArtifact?: Record<string, unknown> | null;
  readonly requestedCapabilities: readonly string[];
  readonly approvedCapabilities?: readonly string[];
  readonly artifactSha256?: string | null;
  readonly repairAttempts?: number;
  readonly errorLog?: readonly string[];
  readonly onContrastAuditChange?: (audit: WcagContrastAuditResult) => void;
}

export interface StudioLkgRecord {
  readonly schemaVersion: 1;
  readonly revocationEpoch: number;
  readonly attemptingReleaseId: string | null;
  readonly attemptingThemeJson: string | null;
  readonly lkgReleaseId: string | null;
  readonly lkgThemeJson: string | null;
  readonly quarantinedReleaseIds: readonly string[];
  readonly lastFaultReason: string | null;
}

export interface ApplyStudioThemeInput {
  readonly studioState: {
    readonly activeThemeRelease: StudioReleaseDto | null;
    readonly lkgThemeRelease: StudioReleaseDto | null;
    readonly revocationEpoch: number;
  };
  readonly builtInFallbackId?: BuiltInThemeId;
  readonly accessibility?: AccessibilityPreferences;
  readonly forceSafeMode?: boolean;
  readonly storage?: StorageLike;
}

export interface ApplyStudioThemeResult {
  readonly safeMode: boolean;
  readonly themeResult: ThemeResolutionResult;
  readonly activeReleaseId: string | null;
  readonly usedFallback: boolean;
  readonly quarantinedReleaseId: string | null;
  readonly faultReason: string | null;
  readonly banner: string | null;
}
