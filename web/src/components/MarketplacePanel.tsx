import { useCallback, useEffect, useState } from "react";
import {
  type ApiClient,
  ApiClientError,
  type ApiStatusResponse,
  makeIdempotencyKey,
  type MarketplaceItem,
  type MarketplaceJob,
  type MarketplaceListResponse,
  type MarketplaceStatusResponse,
  type MarketplaceWarning,
  type McpDiscoverResponse,
  type McpProviderItem,
  type SkillFileEntry,
  type SkillInstallationWire,
  type SkillReceiptWire,
  type SkillReleaseWire,
} from "../api/client";
import ConfirmDialog, { type ConfirmRequest } from "./ConfirmDialog";

type Props = {
  apiFetch: ApiClient;
  apiFetchWithStatus: <T>(path: string, init?: RequestInit) => Promise<ApiStatusResponse<T>>;
  authenticated: boolean;
  onOpenInstalled: () => void;
  onOpenConnectors: () => void;
};

type StageIngestResponse = {
  job?: MarketplaceJob;
  receipt?: SkillReceiptWire;
  release?: SkillReleaseWire;
  scan?: SkillReleaseWire["scan"];
};

function scanBadgeClass(scan: SkillReleaseWire["scan"]): string {
  if (!scan) return "badge danger";
  if (scan.blocking) return "badge danger";
  if (scan.findings.length > 0 || !scan.complete) return "badge warn";
  return "badge ok";
}

function normalizeToolsJson(raw: string): Array<Record<string, unknown>> {
  const parsed = JSON.parse(raw) as unknown;
  if (!Array.isArray(parsed) || parsed.length === 0) {
    throw new Error("ツール定義は1件以上のJSON配列で指定してください。");
  }
  return parsed as Array<Record<string, unknown>>;
}

export default function MarketplacePanel({
  apiFetch,
  apiFetchWithStatus,
  authenticated,
  onOpenInstalled,
  onOpenConnectors,
}: Props) {
  const [statusInfo, setStatusInfo] = useState<MarketplaceStatusResponse | null>(null);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<"all" | "SKILL" | "MCP">("all");
  const [source, setSource] = useState<"all" | "clawhub" | "mcp">("all");
  const [cursor, setCursor] = useState<string | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [cursorHistory, setCursorHistory] = useState<Array<string | null>>([]);
  const [items, setItems] = useState<MarketplaceItem[]>([]);
  const [warnings, setWarnings] = useState<MarketplaceWarning[]>([]);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [selectedItem, setSelectedItem] = useState<MarketplaceItem | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [activeJob, setActiveJob] = useState<MarketplaceJob | null>(null);
  const [asyncStage] = useState(false);
  const [stagedRelease, setStagedRelease] = useState<SkillReleaseWire | null>(null);
  const [releaseFiles, setReleaseFiles] = useState<SkillFileEntry[]>([]);
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const [previewContent, setPreviewContent] = useState<string | null>(null);
  const [existingInstallations, setExistingInstallations] = useState<SkillInstallationWire[]>([]);
  const [existingCurrentRelease, setExistingCurrentRelease] = useState<SkillReleaseWire | null>(null);

  const [githubLocator, setGithubLocator] = useState("");
  const [githubPubHandle, setGithubPubHandle] = useState("");
  const [zipBusy, setZipBusy] = useState(false);

  const [mcpFormOpen, setMcpFormOpen] = useState(false);
  const [mcpProviderId, setMcpProviderId] = useState("");
  const [mcpDisplayName, setMcpDisplayName] = useState("");
  const [mcpEndpointUrl, setMcpEndpointUrl] = useState("");
  const [mcpVersion, setMcpVersion] = useState("1.0.0");
  const [mcpAuthMode, setMcpAuthMode] = useState<"none" | "bearer" | "api_key_header" | "oauth2">("none");
  const [mcpConnectorId, setMcpConnectorId] = useState("");
  const [mcpCatalogIdentity, setMcpCatalogIdentity] = useState("");
  const [mcpToolsJson, setMcpToolsJson] = useState(
    JSON.stringify(
      [
        {
          name: "search_records",
          description: "Read-only search",
          inputSchema: { type: "object", properties: { q: { type: "string" } } },
          riskClass: "external_irreversible",
          approvalRequired: true,
        },
      ],
      null,
      2,
    ),
  );
  const [stagedMcp, setStagedMcp] = useState<McpProviderItem | null>(null);

  const [confirmReq, setConfirmReq] = useState<ConfirmRequest | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  const loadStatusAndItems = useCallback(
    async (targetCursor: string | null) => {
      if (!authenticated) return;
      setLoading(true);
      setErrorMsg(null);
      try {
        const st = await apiFetch<MarketplaceStatusResponse>("/v1/marketplace/status");
        setStatusInfo(st);
        if (!st.enabled) {
          setItems([]);
          setWarnings([]);
          setNextCursor(null);
          return;
        }
        const params = new URLSearchParams();
        if (query.trim()) params.set("q", query.trim());
        params.set("kind", kind);
        params.set("source", source);
        params.set("limit", "20");
        if (targetCursor) params.set("cursor", targetCursor);
        const res = await apiFetch<MarketplaceListResponse>(`/v1/marketplace/items?${params.toString()}`);
        setItems(res.items ?? []);
        setWarnings(res.warnings ?? []);
        setNextCursor(res.nextCursor ?? null);
        setCursor(targetCursor);
      } catch (err) {
        setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, authenticated, kind, query, source],
  );

  useEffect(() => {
    if (!authenticated) {
      setStatusInfo(null);
      setItems([]);
      return;
    }
    void loadStatusAndItems(null);
    void apiFetch<{ installations: SkillInstallationWire[] }>("/v1/extensions/skills/installations")
      .then((res) => setExistingInstallations(res.installations ?? []))
      .catch(() => setExistingInstallations([]));
  }, [authenticated, apiFetch, loadStatusAndItems]);

  const hydrateReleaseDetails = useCallback(
    async (rel: SkillReleaseWire) => {
      setStagedRelease(rel);
      setPreviewPath(null);
      setPreviewContent(null);
      setExistingCurrentRelease(null);
      try {
        const filesRes = await apiFetch<{ files: SkillFileEntry[] }>(
          `/v1/extensions/skills/releases/${encodeURIComponent(rel.id)}/files`,
        );
        setReleaseFiles(filesRes.files ?? []);
      } catch {
        setReleaseFiles(rel.manifest?.files ?? []);
      }
      const existing = existingInstallations.find(
        (inst) => inst.skillName === rel.manifest.name && inst.effective !== "REMOVED",
      );
      if (existing) {
        try {
          const prev = await apiFetch<{ release: SkillReleaseWire }>(
            `/v1/extensions/skills/releases/${encodeURIComponent(existing.releaseId)}`,
          );
          setExistingCurrentRelease(prev.release);
        } catch {
          setExistingCurrentRelease(null);
        }
      }
    },
    [apiFetch, existingInstallations],
  );

  // Poll non-terminal async job without ever treating 202/queued/running as completed
  useEffect(() => {
    if (!activeJob || !["queued", "running"].includes(activeJob.status)) return;
    const timer = window.setInterval(() => {
      void apiFetch<StageIngestResponse>(`/v1/marketplace/jobs/${encodeURIComponent(activeJob.id)}`)
        .then((res) => {
          if (res.job) setActiveJob(res.job);
          if (res.release && res.job?.status === "succeeded") {
            void hydrateReleaseDetails(res.release);
            setActionMsg("検疫スキャンが完了しました。内容と権限を確認のうえ明示承認してください。");
          }
        })
        .catch((err) => {
          setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
        });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [activeJob, apiFetch, hydrateReleaseDetails]);

  async function openItemDetail(item: MarketplaceItem) {
    setDetailLoading(true);
    setErrorMsg(null);
    setSelectedItem(item);
    try {
      const detail = await apiFetch<MarketplaceItem>(`/v1/marketplace/items/${encodeURIComponent(item.id)}`);
      setSelectedItem(detail);
      if (detail.kind === "MCP") {
        setMcpProviderId(detail.identity.replace(/[^a-z0-9_-]/gi, "_").toLowerCase().slice(0, 64));
        setMcpDisplayName(detail.name);
        setMcpEndpointUrl(detail.endpointUrl ?? "");
        setMcpVersion(detail.version ?? "1.0.0");
        setMcpCatalogIdentity(detail.identity);
      }
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setDetailLoading(false);
    }
  }

  async function stageClawhubItem(item: MarketplaceItem) {
    setErrorMsg(null);
    setActionMsg(null);
    setStagedRelease(null);
    setActionBusy(true);
    try {
      const [ownerHandle, slug] = item.identity.split("/", 2);
      const res = await apiFetchWithStatus<StageIngestResponse>("/v1/marketplace/skills/stage", {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mkt-stage") },
        body: JSON.stringify({
          sourceKind: "clawhub",
          ownerHandle,
          slug,
          version: item.version ?? undefined,
          expectedPublisherId: item.publisherId ?? undefined,
          asyncMode: asyncStage,
        }),
      });
      if (res.data.job) {
        setActiveJob(res.data.job);
      }
      if (res.status === 202 || (res.data.job && ["queued", "running"].includes(res.data.job.status))) {
        setActionMsg("ステージングをキュー投入しました (HTTP 202 / 未完了)。検疫完了を待機中です。");
        return;
      }
      if (res.data.release) {
        await hydrateReleaseDetails(res.data.release);
        setActionMsg("取得と検疫スキャンが完了しました。内容を確認し、明示承認してください。");
      }
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusy(false);
    }
  }

  async function stagePinnedGithub() {
    if (!githubLocator.trim()) return;
    setErrorMsg(null);
    setActionMsg(null);
    setStagedRelease(null);
    setActionBusy(true);
    try {
      const res = await apiFetchWithStatus<StageIngestResponse>("/v1/marketplace/skills/stage", {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mkt-gh") },
        body: JSON.stringify({
          sourceKind: "github",
          locator: githubLocator.trim(),
          expectedPublisherHandle: githubPubHandle.trim() || undefined,
          asyncMode: asyncStage,
        }),
      });
      if (res.data.job) setActiveJob(res.data.job);
      if (res.status === 202 || (res.data.job && ["queued", "running"].includes(res.data.job.status))) {
        setActionMsg("GitHub ソースをキュー投入しました (HTTP 202 / 未完了)。");
        return;
      }
      if (res.data.release) {
        await hydrateReleaseDetails(res.data.release);
        setActionMsg("GitHub ソースの検疫スキャンが完了しました。明示承認へ進めます。");
      }
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusy(false);
    }
  }

  async function uploadZipBundle(file: File | null) {
    if (!file) return;
    setZipBusy(true);
    setErrorMsg(null);
    setActionMsg(null);
    try {
      const buf = await file.arrayBuffer();
      const res = await apiFetch<StageIngestResponse>("/v1/extensions/skills/ingest", {
        method: "POST",
        headers: {
          "Content-Type": "application/zip",
          "Idempotency-Key": makeIdempotencyKey("skill-zip"),
        },
        body: buf,
      });
      let release = res.release;
      if (!release && res.receipt?.releaseId) {
        const fetched = await apiFetch<{ release: SkillReleaseWire }>(
          `/v1/extensions/skills/releases/${encodeURIComponent(res.receipt.releaseId)}`,
        );
        release = fetched.release;
      }
      if (release) {
        await hydrateReleaseDetails(release);
        setActionMsg("ZIP バンドルを検疫ステージへ取り込みました。内容を確認して明示承認してください。");
      }
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setZipBusy(false);
    }
  }

  async function cancelActiveJob() {
    if (!activeJob) return;
    try {
      const res = await apiFetch<{ job: MarketplaceJob }>(
        `/v1/marketplace/jobs/${encodeURIComponent(activeJob.id)}/cancel`,
        { method: "POST" },
      );
      setActiveJob(res.job);
      setActionMsg("ジョブをキャンセルしました。");
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    }
  }

  async function loadFilePreview(relId: string, path: string) {
    try {
      const text = await fetch(`/v1/extensions/skills/releases/${encodeURIComponent(relId)}/files/${path}`, {
        credentials: "include",
      }).then(async (r) => {
        if (!r.ok) throw new ApiClientError(r.status, r.statusText);
        return r.text();
      });
      setPreviewPath(path);
      setPreviewContent(text);
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    }
  }

  function requestSkillApproveAndInstall(rel: SkillReleaseWire, enableAfter: boolean) {
    const reqCaps = rel.manifest.requestedCapabilities;
    const deps = rel.manifest.dependencies.map((d) => `${d.skillName}@${d.range}`);
    const scanLabel = rel.scan
      ? rel.scan.blocking
        ? "BLOCKED"
        : rel.scan.findings.length > 0
          ? `WARNING (${rel.scan.findings.length})`
          : "PASS"
      : "UNKNOWN";
    setConfirmReq({
      title: enableAfter ? "Skill を明示承認してインストール・有効化" : "Skill を明示承認してインストール",
      summary: `${rel.manifest.name} (v${rel.manifest.version}) を承認し、署名済みダイジェストでインストールします。`,
      details: [
        { label: "Content Digest", value: rel.contentDigest },
        { label: "Requested Capabilities", value: reqCaps.join(", ") || "(なし)" },
        { label: "Dependencies", value: deps.join(", ") || "(なし)" },
        { label: "Scan Outcome", value: scanLabel },
      ],
      warning: rel.scan?.limitations,
      confirmLabel: enableAfter ? "承認してインストール・有効化" : "承認してインストール",
      onConfirm: async () => {
        setActionBusy(true);
        try {
          const approveRes = await apiFetch<{ receipt: SkillReceiptWire }>("/v1/extensions/skills/approvals", {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey("skill-app") },
            body: JSON.stringify({
              action: "install",
              releaseId: rel.id,
              expectedContentDigest: rel.contentDigest,
              ttlSeconds: 3600,
            }),
          });
          const approvalId = (approveRes.receipt.result as { approvalId?: string }).approvalId;
          const instRes = await apiFetch<{ receipt: SkillReceiptWire }>(
            `/v1/extensions/skills/releases/${encodeURIComponent(rel.id)}/install`,
            {
              method: "POST",
              headers: { "Idempotency-Key": makeIdempotencyKey("skill-inst") },
              body: JSON.stringify({
                expectedContentDigest: rel.contentDigest,
                approvalId,
              }),
            },
          );
          const installationId = instRes.receipt.installationId;
          const instFromResult = (instRes.receipt.result as { recordVersion?: number })?.recordVersion;
          const expectedRev = typeof instFromResult === "number" ? instFromResult : 1;
          if (enableAfter && installationId) {
            const enApprove = await apiFetch<{ receipt: SkillReceiptWire }>("/v1/extensions/skills/approvals", {
              method: "POST",
              headers: { "Idempotency-Key": makeIdempotencyKey("skill-en-app") },
              body: JSON.stringify({
                action: "enable",
                releaseId: rel.id,
                installationId,
                expectedRevision: expectedRev,
                expectedContentDigest: rel.contentDigest,
                ttlSeconds: 3600,
              }),
            });
            const enAppId = (enApprove.receipt.result as { approvalId?: string }).approvalId;
            await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(installationId)}/enable`, {
              method: "POST",
              headers: { "Idempotency-Key": makeIdempotencyKey("skill-en") },
              body: JSON.stringify({
                expectedRevision: expectedRev,
                expectedContentDigest: rel.contentDigest,
                approvalId: enAppId,
              }),
            });
          }
          setActionMsg(enableAfter ? "Skill をインストールし有効化しました。" : "Skill をインストールしました (無効状態)。");
          setConfirmReq(null);
          await loadStatusAndItems(cursor);
        } finally {
          setActionBusy(false);
        }
      },
    });
  }

  async function discoverMcpEndpointTools() {
    if (!mcpEndpointUrl.trim()) return;
    setErrorMsg(null);
    setActionMsg(null);
    setActionBusy(true);
    try {
      const authForProbe = mcpAuthMode === "bearer" || mcpAuthMode === "api_key_header" ? mcpAuthMode : "none";
      const res = await apiFetch<McpDiscoverResponse>("/v1/mcp/providers/discover", {
        method: "POST",
        body: JSON.stringify({
          endpointUrl: mcpEndpointUrl.trim(),
          providerId: mcpProviderId.trim() || "mcp_discovery_probe",
          authMode: authForProbe,
        }),
      });
      setMcpToolsJson(JSON.stringify(res.tools, null, 2));
      setActionMsg(
        `MCP Discovery 完了 (${res.toolCount}件、非信頼データ / 既定 external_irreversible)。内容を確認して登録・承認してください。`,
      );
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusy(false);
    }
  }

  async function registerMcpDraft() {
    setErrorMsg(null);
    setActionMsg(null);
    setActionBusy(true);
    try {
      const schemas = normalizeToolsJson(mcpToolsJson);
      const allowedTools = schemas.map((t) => String(t.name));
      const res = await apiFetch<{ provider: McpProviderItem }>("/v1/mcp/providers", {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mcp-reg") },
        body: JSON.stringify({
          providerId: mcpProviderId.trim(),
          displayName: mcpDisplayName.trim() || mcpProviderId.trim(),
          sourceKind: mcpCatalogIdentity ? "official_mcp_registry" : "manual",
          catalogIdentity: mcpCatalogIdentity.trim() || undefined,
          sourceUrl: selectedItem?.url || undefined,
          endpointUrl: mcpEndpointUrl.trim(),
          transport: "streamable_http",
          pinnedVersion: mcpVersion.trim() || "1.0.0",
          manifest: { endpointUrl: mcpEndpointUrl.trim(), version: mcpVersion.trim() || "1.0.0" },
          allowedTools,
          toolSchemas: schemas,
          authMode: mcpAuthMode,
          connectorProviderId: mcpConnectorId.trim() || undefined,
          vettingStatus: "vetted",
        }),
      });
      setStagedMcp(res.provider);
      setActionMsg("MCP Provider を未承認・無効状態で登録しました。承認・Pin を進めてください。");
      await loadStatusAndItems(cursor);
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusy(false);
    }
  }

  function requestMcpApprovePinEnable(provider: McpProviderItem) {
    setConfirmReq({
      title: "MCP Provider を明示承認・ツールPin",
      summary: `${provider.displayName} (${provider.providerId}) の manifest / schema digest を承認し、ツールを Pin します。`,
      details: [
        { label: "Endpoint", value: provider.endpointUrl },
        { label: "Manifest Digest", value: provider.manifestDigest },
        { label: "Schema Digest", value: provider.schemaDigest },
        { label: "Auth Mode", value: provider.authMode },
        { label: "Connected (AI-03)", value: provider.connected ? "connected" : `not connected (${provider.authState})` },
      ],
      warning: "外部 MCP metadata の readOnlyHint はリスク緩和に使いません。明示的な riskClass 固定を行います。",
      confirmLabel: "承認して Pin する",
      onConfirm: async () => {
        setActionBusy(true);
        try {
          const appRes = await apiFetch<{ provider: McpProviderItem }>(
            `/v1/mcp/providers/${encodeURIComponent(provider.providerId)}/approve`,
            {
              method: "POST",
              headers: { "Idempotency-Key": makeIdempotencyKey("mcp-app") },
              body: JSON.stringify({
                expectedRecordVersion: provider.recordVersion,
                expectedManifestDigest: provider.manifestDigest,
                expectedSchemaDigest: provider.schemaDigest,
                actorRole: "owner",
              }),
            },
          );
          const schemas = normalizeToolsJson(mcpToolsJson);
          const pinRes = await apiFetch<{ provider: McpProviderItem }>(
            `/v1/mcp/providers/${encodeURIComponent(provider.providerId)}/pin`,
            {
              method: "POST",
              headers: { "Idempotency-Key": makeIdempotencyKey("mcp-pin") },
              body: JSON.stringify({
                expectedRecordVersion: appRes.provider.recordVersion,
                expectedSchemaDigest: appRes.provider.schemaDigest,
                tools: schemas,
              }),
            },
          );
          setStagedMcp(pinRes.provider);
          setConfirmReq(null);
          setActionMsg("MCP Provider の承認とツールPinが完了しました。「追加済み」タブから有効化できます。");
        } finally {
          setActionBusy(false);
        }
      },
    });
  }

  const prevCapabilities = existingCurrentRelease?.manifest.requestedCapabilities;
  const newCapabilities = stagedRelease?.manifest.requestedCapabilities;
  const newDeps = stagedRelease?.manifest.dependencies.map((d) => `${d.skillName}@${d.range}`) ?? [];

  return (
    <div className="panel-stack">
      <div className="card">
        <div className="row-between">
          <div>
            <h2>Extension Marketplace</h2>
            <p className="muted">
              ClawHub / MCP Registry / Pinned GitHub / ローカル ZIP から取得し、検疫スキャン・明示承認後に導入します。
            </p>
          </div>
          <div className="row-gap">
            <button type="button" className="btn-secondary" onClick={() => setMcpFormOpen((v) => !v)}>
              {mcpFormOpen ? "MCP手動登録を閉じる" : "+ MCP手動登録"}
            </button>
            <button type="button" className="btn-secondary" onClick={onOpenInstalled}>
              追加済みを確認
            </button>
          </div>
        </div>

        {!authenticated && <p className="banner warn">ログイン後に Marketplace を利用できます。</p>}
        {authenticated && statusInfo && !statusInfo.enabled && (
          <p className="banner warn">
            Marketplace は現在無効です ({statusInfo.reason} / profile={statusInfo.profile})。開発環境で{" "}
            <code>AIAGENT_MARKETPLACE_ENABLED=1</code> を設定すると有効になります。本番環境では fail-closed で無効です。
          </p>
        )}

        {authenticated && statusInfo?.enabled && (
          <div className="toolbar">
            <input
              type="search"
              aria-label="Marketplace search"
              placeholder="キーワード検索 (MCP / Skill)"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <select aria-label="Kind filter" value={kind} onChange={(e) => setKind(e.target.value as "all" | "SKILL" | "MCP")}>
              <option value="all">すべて (Skill + MCP)</option>
              <option value="SKILL">Skills</option>
              <option value="MCP">MCP</option>
            </select>
            <select
              aria-label="Source filter"
              value={source}
              onChange={(e) => setSource(e.target.value as "all" | "clawhub" | "mcp")}
            >
              <option value="all">全ソース</option>
              <option value="clawhub">ClawHub</option>
              <option value="mcp">Official MCP Registry</option>
            </select>
            <button
              type="button"
              className="btn-primary"
              disabled={loading}
              onClick={() => {
                setCursorHistory([]);
                void loadStatusAndItems(null);
              }}
            >
              {loading ? "検索中..." : "検索"}
            </button>
          </div>
        )}

        {warnings.length > 0 && (
          <div className="banner warn">
            <strong>一部ソースで警告 ({warnings.map((w) => `${w.source}: ${w.code}`).join(", ")})</strong>
            <button type="button" className="btn-inline" onClick={() => void loadStatusAndItems(cursor)}>
              再試行
            </button>
          </div>
        )}
        {errorMsg && (
          <div className="banner danger">
            <span>エラー: {errorMsg}</span>
            <button type="button" className="btn-inline" onClick={() => setErrorMsg(null)}>
              閉じる
            </button>
          </div>
        )}
        {actionMsg && <div className="banner ok">{actionMsg}</div>}
      </div>

      {authenticated && statusInfo?.enabled && (
        <div className="grid-2">
          <div className="card">
            <h3>外部ソース / ローカル ZIP 取り込み</h3>
            <div className="field">
              <label>Pinned GitHub (owner/repo@40桁commitSHA#subpath)</label>
              <input
                type="text"
                placeholder="owner/repo@0123456789abcdef0123456789abcdef01234567#skills/demo"
                value={githubLocator}
                onChange={(e) => setGithubLocator(e.target.value)}
              />
            </div>
            <div className="field">
              <label>Expected Publisher Handle (任意)</label>
              <input
                type="text"
                placeholder="owner-handle"
                value={githubPubHandle}
                onChange={(e) => setGithubPubHandle(e.target.value)}
              />
            </div>
            <div className="row-between">
              <span className="muted">同期検疫モード (完了まで待機して署名付きダイジェストを取得)</span>
              <button
                type="button"
                className="btn-secondary"
                disabled={actionBusy || !githubLocator.trim()}
                onClick={() => void stagePinnedGithub()}
              >
                GitHub ソースを取得・検疫
              </button>
            </div>
            <hr />
            <div className="field">
              <label>ローカル Skill ZIP アップロード</label>
              <input
                type="file"
                accept=".zip,application/zip"
                disabled={zipBusy}
                onChange={(e) => void uploadZipBundle(e.target.files?.[0] ?? null)}
              />
            </div>
          </div>

          {(mcpFormOpen || selectedItem?.kind === "MCP") && (
            <div className="card">
              <h3>MCP Provider 登録 (Remote Streamable HTTP)</h3>
              <div className="field">
                <label>Provider ID</label>
                <input value={mcpProviderId} onChange={(e) => setMcpProviderId(e.target.value)} placeholder="demo_mcp" />
              </div>
              <div className="field">
                <label>表示名</label>
                <input value={mcpDisplayName} onChange={(e) => setMcpDisplayName(e.target.value)} placeholder="Demo MCP" />
              </div>
              <div className="field">
                <label>Endpoint URL (https:// のみ)</label>
                <input
                  value={mcpEndpointUrl}
                  onChange={(e) => setMcpEndpointUrl(e.target.value)}
                  placeholder="https://mcp.example.com/v1"
                />
              </div>
              <div className="row-gap">
                <div className="field">
                  <label>Pinned Version</label>
                  <input value={mcpVersion} onChange={(e) => setMcpVersion(e.target.value)} />
                </div>
                <div className="field">
                  <label>Auth Mode</label>
                  <select
                    value={mcpAuthMode}
                    onChange={(e) =>
                      setMcpAuthMode(e.target.value as "none" | "bearer" | "api_key_header" | "oauth2")
                    }
                  >
                    <option value="none">none (認証不要)</option>
                    <option value="bearer">bearer (AI-03 Connector必要)</option>
                    <option value="api_key_header">api_key_header (AI-03 Connector必要)</option>
                    <option value="oauth2">oauth2 (AI-03 Connector必要)</option>
                  </select>
                </div>
              </div>
              <div className="field">
                <label>AI-03 Connector Provider ID (任意)</label>
                <input
                  value={mcpConnectorId}
                  onChange={(e) => setMcpConnectorId(e.target.value)}
                  placeholder="github / google / linear ..."
                />
              </div>
              <div className="field">
                <label>Pin 対象 Tool Schemas (JSON配列)</label>
                <textarea rows={4} value={mcpToolsJson} onChange={(e) => setMcpToolsJson(e.target.value)} />
              </div>
              <div className="row-gap">
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={actionBusy || !mcpEndpointUrl.trim()}
                  onClick={() => void discoverMcpEndpointTools()}
                >
                  Discover Tools (tools/list)
                </button>
                <button
                  type="button"
                  className="btn-primary"
                  disabled={actionBusy || !mcpProviderId.trim() || !mcpEndpointUrl.trim()}
                  onClick={() => void registerMcpDraft()}
                >
                  登録 (未承認・無効状態)
                </button>
                {stagedMcp && (
                  <button
                    type="button"
                    className="btn-secondary"
                    onClick={() => requestMcpApprovePinEnable(stagedMcp)}
                  >
                    承認・Pin へ進む
                  </button>
                )}
                <button type="button" className="btn-secondary" onClick={onOpenConnectors}>
                  Connectors設定へ (AI-03)
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {activeJob && (
        <div className="card">
          <div className="row-between">
            <div>
              <strong>ステージングジョブ: {activeJob.targetRef}</strong>
              <div className="muted">
                状態: <code>{activeJob.status}</code> / 進捗: {activeJob.progressPct}%{" "}
                {["queued", "running"].includes(activeJob.status) && "(202 Accepted — まだ完了していません)"}
              </div>
              {activeJob.errorCode && <div className="banner danger">失敗: {activeJob.errorCode}</div>}
            </div>
            <div className="row-gap">
              {["queued", "running"].includes(activeJob.status) && (
                <button type="button" className="btn-danger" onClick={() => void cancelActiveJob()}>
                  ジョブをキャンセル
                </button>
              )}
              {activeJob.status === "failed" && selectedItem?.kind === "SKILL" && (
                <button type="button" className="btn-secondary" onClick={() => void stageClawhubItem(selectedItem)}>
                  再試行
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {stagedRelease && (
        <div className="card">
          <div className="row-between">
            <div>
              <h3>
                検疫結果レビュー: {stagedRelease.manifest.name} (v{stagedRelease.manifest.version})
              </h3>
              <div className="muted">
                Digest: <code>{stagedRelease.contentDigest}</code> / State: <code>{stagedRelease.state}</code>
              </div>
            </div>
            <span className={scanBadgeClass(stagedRelease.scan)}>
              {stagedRelease.scan
                ? stagedRelease.scan.blocking
                  ? "SCAN: BLOCKED"
                  : stagedRelease.scan.findings.length > 0
                    ? `SCAN: WARNING (${stagedRelease.scan.findings.length})`
                    : "SCAN: PASS"
                : "SCAN: NONE"}
            </span>
          </div>

          <p className="muted">{stagedRelease.scan?.limitations}</p>

          <div className="grid-2">
            <div>
              <h4>要求権限 {existingCurrentRelease ? "(既存版との差分)" : ""}</h4>
              <ul className="compact-list">
                <li>
                  Requested Capabilities: {newCapabilities?.join(", ") || "なし"}
                  {prevCapabilities && ` (既存: ${prevCapabilities.join(", ") || "なし"})`}
                </li>
                <li>Dependencies: {newDeps.join(", ") || "なし"}</li>
                <li>Entry File: {stagedRelease.manifest.entry}</li>
              </ul>
            </div>
            <div>
              <h4>スキャン検出事項 ({stagedRelease.scan?.findings.length ?? 0}件)</h4>
              {stagedRelease.scan && stagedRelease.scan.findings.length > 0 ? (
                <ul className="compact-list">
                  {stagedRelease.scan.findings.map((f, idx) => (
                    <li key={`${f.ruleId}-${idx}`}>
                      <span className={f.severity === "BLOCKING" ? "badge danger" : "badge warn"}>{f.severity}</span>{" "}
                      <code>
                        {f.ruleId} ({f.path}:{f.line ?? 0})
                      </code>{" "}
                      - {f.rationale}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="muted">重大な検出事項はありません。</p>
              )}
            </div>
          </div>

          <div>
            <h4>バンドル内ファイル ({releaseFiles.length}件)</h4>
            <div className="chip-row">
              {releaseFiles.map((f) => (
                <button
                  key={f.relativePath}
                  type="button"
                  className="btn-inline"
                  onClick={() => void loadFilePreview(stagedRelease.id, f.relativePath)}
                >
                  {f.relativePath} ({f.byteSize}B)
                </button>
              ))}
            </div>
            {previewPath && previewContent !== null && (
              <pre className="code-preview">
                <code>{`# ${previewPath}\n${previewContent}`}</code>
              </pre>
            )}
          </div>

          <div className="row-gap">
            <button
              type="button"
              className="btn-secondary"
              disabled={actionBusy || Boolean(stagedRelease.scan?.blocking)}
              onClick={() => requestSkillApproveAndInstall(stagedRelease, false)}
            >
              明示承認してインストール (無効状態)
            </button>
            <button
              type="button"
              className="btn-primary"
              disabled={actionBusy || Boolean(stagedRelease.scan?.blocking)}
              onClick={() => requestSkillApproveAndInstall(stagedRelease, true)}
            >
              明示承認してインストール＋有効化
            </button>
          </div>
        </div>
      )}

      {authenticated && statusInfo?.enabled && (
        <div className="grid-2">
          <div className="card">
            <h3>カタログ一覧 ({items.length}件)</h3>
            {items.length === 0 && !loading && <p className="muted">該当する項目がありません。</p>}
            <ul className="catalog-list">
              {items.map((item) => (
                <li key={item.id} className="catalog-item">
                  <div className="row-between">
                    <div>
                      <strong>{item.name}</strong>{" "}
                      <span className="badge">{item.kind}</span>{" "}
                      <span className="badge">{item.source}</span>{" "}
                      {item.installed && (
                        <span className={item.enabled ? "badge ok" : "badge warn"}>
                          {item.enabled ? "installed / enabled" : "installed / disabled"}
                        </span>
                      )}
                      {item.kind === "MCP" && item.installed && (
                        <span className={item.connected ? "badge ok" : "badge warn"}>
                          {item.connected ? "connected" : item.authState ?? "auth_required"}
                        </span>
                      )}
                    </div>
                    <button type="button" className="btn-secondary" onClick={() => void openItemDetail(item)}>
                      詳細
                    </button>
                  </div>
                  <div className="muted">
                    Publisher: {item.publisher} / Version: {item.version ?? "-"}
                  </div>
                  <p>{item.summary || item.notice}</p>
                </li>
              ))}
            </ul>
            <div className="row-between">
              <button
                type="button"
                className="btn-secondary"
                disabled={cursorHistory.length === 0 || loading}
                onClick={() => {
                  const prev = cursorHistory[cursorHistory.length - 1] ?? null;
                  setCursorHistory((h) => h.slice(0, -1));
                  void loadStatusAndItems(prev);
                }}
              >
                前のページ
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled={!nextCursor || loading}
                onClick={() => {
                  setCursorHistory((h) => [...h, cursor]);
                  void loadStatusAndItems(nextCursor);
                }}
              >
                次のページ
              </button>
            </div>
          </div>

          <div className="card">
            <h3>詳細・来歴 (Provenance)</h3>
            {detailLoading && <p className="muted">詳細を取得中...</p>}
            {!selectedItem && !detailLoading && <p className="muted">左の一覧から項目を選択してください。</p>}
            {selectedItem && (
              <div className="panel-stack">
                <div>
                  <h4>{selectedItem.name}</h4>
                  <div className="muted">
                    Identity: <code>{selectedItem.identity}</code> / Source: <code>{selectedItem.source}</code>
                  </div>
                </div>
                <p>{selectedItem.summary}</p>
                <div className="banner warn">{selectedItem.notice}</div>
                <dl className="kv-list">
                  <dt>Publisher</dt>
                  <dd>
                    {selectedItem.publisher}
                    {selectedItem.publisherId ? ` (${selectedItem.publisherId})` : ""}
                  </dd>
                  <dt>Version</dt>
                  <dd>{selectedItem.version ?? "-"}</dd>
                  <dt>URL</dt>
                  <dd>
                    <code>{selectedItem.url}</code>
                  </dd>
                  <dt>Catalog Status</dt>
                  <dd>{selectedItem.catalogStatus}</dd>
                  {selectedItem.kind === "MCP" && (
                    <>
                      <dt>Transport / Endpoint</dt>
                      <dd>
                        <code>
                          {selectedItem.transport ?? "-"} / {selectedItem.endpointUrl ?? "-"}
                        </code>
                      </dd>
                    </>
                  )}
                </dl>
                {selectedItem.kind === "SKILL" && (
                  <div className="row-gap">
                    <button
                      type="button"
                      className="btn-primary"
                      disabled={actionBusy}
                      onClick={() => void stageClawhubItem(selectedItem)}
                    >
                      取得して検疫スキャン
                    </button>
                  </div>
                )}
                {selectedItem.kind === "MCP" && (
                  <div className="row-gap">
                    <button
                      type="button"
                      className="btn-primary"
                      disabled={!selectedItem.installable}
                      onClick={() => setMcpFormOpen(true)}
                    >
                      MCP登録フォームへ反映
                    </button>
                    <button type="button" className="btn-secondary" onClick={onOpenConnectors}>
                      Connectors設定 (AI-03)
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      <ConfirmDialog request={confirmReq} busy={actionBusy} onClose={() => setConfirmReq(null)} />
    </div>
  );
}
