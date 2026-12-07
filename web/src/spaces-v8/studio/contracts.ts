import type { CanonicalUiSurfaceV1, ThemeManifestV1 } from "../../ui-engine/types";

export type StudioPackageKind = "client-theme" | "client-ui" | "ephemeral-reply";
export type StudioReleaseKind = "client-theme" | "client-ui";
export type StudioGenerationMode = "auto" | "llm" | "template";
export type StudioResolvedGenerationMode = "llm_gateway" | "template";
export type StudioPolicyMode = "llm_gateway" | "template_fallback" | "unavailable";

export interface StudioUsageDto {
  readonly inputTokens: number;
  readonly outputTokens: number;
  readonly totalTokens: number;
  readonly estimatedCostMicroUsd: number;
  readonly durationMs: number;
  readonly provider: string | null;
  readonly model: string | null;
}

export interface StudioGenerationPolicyDto {
  readonly mode: StudioPolicyMode;
  readonly llmAvailable: boolean;
  readonly gatewayConnected: boolean;
  readonly defaultModel: string | null;
  readonly reason: string | null;
  readonly templateFallbackAllowed: boolean;
}

export type StudioReleaseStatus =
  | "DRAFT"
  | "VALIDATING"
  | "REJECTED"
  | "PREVIEW_READY"
  | "USER_APPROVED"
  | "INSTALLED_DISABLED"
  | "ACTIVE"
  | "DISABLED"
  | "QUARANTINED"
  | "REVOKED";

export interface StudioDraftDto {
  readonly id: string;
  readonly packageKind: StudioPackageKind;
  readonly targetScope: string;
  readonly promptText: string;
  readonly status: StudioReleaseStatus;
  readonly repairAttempts: number;
  readonly errorLog: readonly string[];
  readonly candidateArtifact: Record<string, unknown>;
  readonly capabilityRequests?: readonly string[];
  readonly requestedCapabilities?: readonly string[];
  readonly artifactSha256: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface StudioReleaseDto {
  readonly id: string;
  readonly draftId: string | null;
  readonly packageKind: StudioReleaseKind | string;
  readonly extensionId: string;
  readonly version: string;
  readonly title: string;
  readonly status: StudioReleaseStatus;
  readonly artifact: Record<string, unknown>;
  readonly artifactSha256: string | null;
  readonly requestedCapabilities: readonly string[];
  readonly approvedCapabilities: readonly string[];
  readonly isLkg: boolean;
  readonly crashCount: number;
  readonly quarantineReason: string | null;
  readonly revocationEpoch: number;
  readonly approvedAt: string | null;
  readonly activatedAt: string | null;
  readonly revokedAt: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface StudioInstallSlotDto {
  readonly packageKind: StudioReleaseKind | string;
  readonly activeReleaseId: string | null;
  readonly lkgReleaseId: string | null;
  readonly previousReleaseId: string | null;
  readonly revocationEpoch: number;
  readonly revision: number;
  readonly updatedAt: string;
}

export interface StudioQuarantineEventDto {
  readonly releaseId: string;
  readonly extensionId: string;
  readonly packageKind: string;
  readonly crashCount: number;
  readonly reason: string | null;
  readonly updatedAt: string;
}

export interface StudioPolicyDto {
  readonly wasmEnabled: boolean;
  readonly tier2DisabledReason: string;
  readonly generation?: StudioGenerationPolicyDto;
}

export interface StudioStateResponse {
  readonly schemaVersion: "1.0";
  readonly activeThemeRelease: StudioReleaseDto | null;
  readonly activeWidgetReleases: readonly StudioReleaseDto[];
  readonly lkgThemeRelease: StudioReleaseDto | null;
  readonly revocationEpoch: number;
  readonly quarantineEvents: readonly StudioQuarantineEventDto[];
  readonly policy: StudioPolicyDto;
}

export interface StudioGenerateResponse {
  readonly schemaVersion: "1.0";
  readonly status: StudioReleaseStatus;
  readonly draft: StudioDraftDto;
  readonly release: StudioReleaseDto | null;
  readonly artifact: Record<string, unknown> | null;
  readonly artifactSha256: string | null;
  readonly requestedCapabilities: readonly string[];
  readonly repairAttempts: number;
  readonly errorLog: readonly (string | Record<string, unknown>)[];
  readonly generationMode?: StudioResolvedGenerationMode;
  readonly aiGenerated?: boolean;
  readonly modelUsed?: string | null;
  readonly provider?: string | null;
  readonly fallbackReason?: string | null;
  readonly usage?: StudioUsageDto | null;
  readonly budgetUsed: {
    readonly maxRepairAttempts: number;
    readonly attemptsUsed?: number;
    readonly repairAttempts?: number;
    readonly bytes: number;
    readonly maxBytes: number;
    readonly durationMs: number;
    readonly maxDurationMs: number;
  };
}

export interface StudioSpaceProposalChannelDto {
  readonly name: string;
  readonly kind: "main" | "channel";
  readonly description: string;
}

export interface StudioSpaceProposalResponse {
  readonly schemaVersion: "1.0";
  readonly readOnly: true;
  readonly mutated: false;
  readonly generationMode?: StudioResolvedGenerationMode;
  readonly aiGenerated?: boolean;
  readonly modelUsed?: string | null;
  readonly provider?: string | null;
  readonly fallbackReason?: string | null;
  readonly repairAttempts?: number;
  readonly usage?: StudioUsageDto | null;
  readonly proposal: {
    readonly suggestedSpaceName: string;
    readonly suggestedIcon: string;
    readonly suggestedAccent: string;
    readonly suggestedDescription: string;
    readonly suggestedChannels: readonly StudioSpaceProposalChannelDto[];
    readonly rationale: string;
  };
}

export interface StudioExportBundle {
  readonly schemaVersion: number | string;
  readonly packageKind: StudioReleaseKind | string;
  readonly extensionId: string;
  readonly version: string;
  readonly title: string;
  readonly requestedCapabilities: readonly string[];
  readonly artifactSha256: string;
  readonly artifact: Record<string, unknown>;
}

export interface WcagContrastCheckItem {
  readonly pairLabel: string;
  readonly fg: string;
  readonly bg: string;
  readonly ratio: number;
  readonly minRequired: number;
  readonly passed: boolean;
}

export interface WcagContrastAuditResult {
  readonly allPassed: boolean;
  readonly checks: readonly WcagContrastCheckItem[];
}

export type PreviewableArtifact = ThemeManifestV1 | CanonicalUiSurfaceV1 | Record<string, unknown>;
