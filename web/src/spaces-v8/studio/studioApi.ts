import type { ApiClient } from "../../api/client";
import type {
  StudioExportBundle,
  StudioGenerateResponse,
  StudioGenerationMode,
  StudioInstallSlotDto,
  StudioPackageKind,
  StudioReleaseDto,
  StudioReleaseKind,
  StudioReleaseStatus,
  StudioSpaceProposalResponse,
  StudioStateResponse,
} from "./contracts";

export async function fetchStudioState(api: ApiClient): Promise<StudioStateResponse> {
  return api<StudioStateResponse>("/v1/ui/studio/state");
}

export async function listStudioReleases(
  api: ApiClient,
  filters?: { packageKind?: StudioReleaseKind; status?: StudioReleaseStatus; extensionId?: string },
): Promise<StudioReleaseDto[]> {
  const qs = new URLSearchParams();
  if (filters?.packageKind) qs.set("packageKind", filters.packageKind);
  if (filters?.status) qs.set("status", filters.status);
  if (filters?.extensionId) qs.set("extensionId", filters.extensionId);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await api<{ items: StudioReleaseDto[] }>(`/v1/ui/studio/releases${suffix}`);
  return res.items ?? [];
}

export async function generateStudioArtifact(
  api: ApiClient,
  body: {
    packageKind: StudioPackageKind | string;
    prompt: string;
    targetScope?: string;
    title?: string;
    extensionId?: string;
    version?: string;
    requestedCapabilities?: string[];
    simulateFailureAttempts?: number;
    options?: Record<string, unknown>;
    generationMode?: StudioGenerationMode;
    model?: string;
  },
): Promise<StudioGenerateResponse> {
  return api<StudioGenerateResponse>("/v1/ui/studio/generate", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function generateStudioSpaceProposal(
  api: ApiClient,
  body: {
    prompt?: string;
    currentSpaceName?: string | null;
    messages?: Array<{ content: string } | string>;
    generationMode?: StudioGenerationMode;
    model?: string;
  },
): Promise<StudioSpaceProposalResponse> {
  return api<StudioSpaceProposalResponse>("/v1/ui/studio/space-proposal", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function approveStudioRelease(
  api: ApiClient,
  releaseId: string,
  body?: { expectedArtifactSha256?: string; approvedCapabilities?: string[] },
): Promise<StudioReleaseDto> {
  const res = await api<{ release: StudioReleaseDto }>(
    `/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/approve`,
    {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    },
  );
  return res.release;
}

export async function installStudioRelease(
  api: ApiClient,
  releaseId: string,
  body?: { expectedArtifactSha256?: string },
): Promise<StudioReleaseDto> {
  const res = await api<{ release: StudioReleaseDto }>(
    `/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/install`,
    {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    },
  );
  return res.release;
}

export async function activateStudioRelease(
  api: ApiClient,
  releaseId: string,
  body?: { expectedArtifactSha256?: string },
): Promise<{ release: StudioReleaseDto; install: StudioInstallSlotDto }> {
  return api<{ release: StudioReleaseDto; install: StudioInstallSlotDto }>(
    `/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/activate`,
    {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    },
  );
}

export async function disableStudioRelease(api: ApiClient, releaseId: string): Promise<StudioReleaseDto> {
  const res = await api<{ release: StudioReleaseDto }>(
    `/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/disable`,
    {
      method: "POST",
      body: JSON.stringify({}),
    },
  );
  return res.release;
}

export async function quarantineStudioRelease(
  api: ApiClient,
  releaseId: string,
  body?: { faultCode?: string; reason?: string },
): Promise<{
  release: StudioReleaseDto;
  restoredRelease: StudioReleaseDto | null;
  fallbackToBuiltin: boolean;
  install?: StudioInstallSlotDto;
}> {
  return api(`/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/quarantine`, {
    method: "POST",
    body: JSON.stringify(body ?? {}),
  });
}

export async function revokeStudioRelease(
  api: ApiClient,
  releaseId: string,
  body?: { reason?: string },
): Promise<{ release: StudioReleaseDto; revocationEpoch: number }> {
  return api(`/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/revoke`, {
    method: "POST",
    body: JSON.stringify(body ?? {}),
  });
}

export async function rollbackStudioRelease(
  api: ApiClient,
  body: {
    packageKind: StudioReleaseKind;
    confirmReauth: boolean;
    targetReleaseId?: string | null;
    expectedArtifactSha256?: string;
  },
): Promise<{ activeRelease: StudioReleaseDto; install: StudioInstallSlotDto }> {
  return api("/v1/ui/studio/rollback", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function exportStudioRelease(api: ApiClient, releaseId: string): Promise<StudioExportBundle> {
  return api<StudioExportBundle>(`/v1/ui/studio/releases/${encodeURIComponent(releaseId)}/export`);
}
