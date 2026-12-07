import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiClientError, type ApiClient } from "../../api/client";
import type { ThemeManifestV1 } from "../../ui-engine/types";
import { PreviewSandbox } from "./PreviewSandbox";
import type {
  StudioExportBundle,
  StudioGenerateResponse,
  StudioGenerationMode,
  StudioPackageKind,
  StudioReleaseDto,
  StudioReleaseKind,
  StudioResolvedGenerationMode,
  StudioSpaceProposalResponse,
  StudioStateResponse,
  StudioUsageDto,
  WcagContrastAuditResult,
} from "./contracts";
import {
  activateStudioRelease,
  approveStudioRelease,
  disableStudioRelease,
  exportStudioRelease,
  generateStudioArtifact,
  generateStudioSpaceProposal,
  installStudioRelease,
  revokeStudioRelease,
  rollbackStudioRelease,
} from "./studioApi";
import "./studio-modal.css";

const STUDIO_CAPABILITIES = [
  { id: "read_channel_summary", label: "read_channel_summary (チャンネル要約参照)" },
  { id: "emit_action_intent", label: "emit_action_intent (宣言的Intent提案)" },
  { id: "persist_view_pref", label: "persist_view_pref (表示設定保存)" },
] as const;

type PreviewState = {
  packageKind: StudioPackageKind;
  artifact: Record<string, unknown>;
  requestedCapabilities: readonly string[];
  approvedCapabilities?: readonly string[];
  artifactSha256?: string | null;
  repairAttempts?: number;
  errorLog?: readonly string[];
  generationMode?: StudioResolvedGenerationMode;
  aiGenerated?: boolean;
  modelUsed?: string | null;
  provider?: string | null;
  usage?: StudioUsageDto | null;
  label: string;
};

function normalizeErrorLog(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((entry) => {
    if (typeof entry === "string") return entry;
    if (entry && typeof entry === "object") {
      const obj = entry as Record<string, unknown>;
      const code = typeof obj.code === "string" ? obj.code : "ERROR";
      const msg = typeof obj.message === "string" ? obj.message : JSON.stringify(obj);
      return `${code}: ${msg}`;
    }
    return String(entry);
  });
}

function statusBadgeClass(status: string): string {
  switch (status) {
    case "ACTIVE":
      return "v8-ir-badge-success";
    case "PREVIEW_READY":
    case "USER_APPROVED":
    case "INSTALLED_DISABLED":
      return "v8-ir-badge-info";
    case "QUARANTINED":
    case "DISABLED":
      return "v8-ir-badge-warning";
    case "REJECTED":
    case "REVOKED":
      return "v8-ir-badge-danger";
    default:
      return "v8-ir-badge-info";
  }
}

export interface CustomizationStudioModalProps {
  readonly open: boolean;
  readonly authenticated: boolean;
  readonly apiFetch: ApiClient;
  readonly studioState: StudioStateResponse | null;
  readonly releases: readonly StudioReleaseDto[];
  readonly currentTheme: ThemeManifestV1;
  readonly safeMode: boolean;
  readonly currentSpaceName?: string | null;
  readonly recentMessages?: ReadonlyArray<{ content: string }>;
  readonly onRefreshStudio: () => Promise<void>;
  readonly onSendEphemeralReply?: (prompt: string, surface: Record<string, unknown>) => Promise<void>;
  readonly onClose: () => void;
}

export default function CustomizationStudioModal({
  open,
  authenticated,
  apiFetch,
  studioState,
  releases,
  currentTheme,
  safeMode,
  currentSpaceName = null,
  recentMessages = [],
  onRefreshStudio,
  onSendEphemeralReply,
  onClose,
}: CustomizationStudioModalProps) {
  const [packageKind, setPackageKind] = useState<StudioPackageKind>("client-theme");
  const [generationMode, setGenerationMode] = useState<StudioGenerationMode>("auto");
  const [title, setTitle] = useState("");
  const [prompt, setPrompt] = useState("");
  const [selectedCaps, setSelectedCaps] = useState<string[]>(["read_channel_summary"]);

  const [genResult, setGenResult] = useState<StudioGenerateResponse | null>(null);
  const [previewTarget, setPreviewTarget] = useState<PreviewState | null>(null);
  const [contrastAudit, setContrastAudit] = useState<WcagContrastAuditResult | null>(null);
  const [spaceProposal, setSpaceProposal] = useState<StudioSpaceProposalResponse | null>(null);

  const [rollbackKind, setRollbackKind] = useState<StudioReleaseKind>("client-theme");
  const [rollbackReauth, setRollbackReauth] = useState(false);
  const [exportBundle, setExportBundle] = useState<StudioExportBundle | null>(null);

  const [busy, setBusy] = useState(false);
  const [studioError, setStudioError] = useState<string | null>(null);
  const [studioNotice, setStudioNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  useEffect(() => {
    if (!authenticated) {
      setPackageKind("client-theme");
      setGenerationMode("auto");
      setTitle("");
      setPrompt("");
      setSelectedCaps(["read_channel_summary"]);
      setGenResult(null);
      setPreviewTarget(null);
      setContrastAudit(null);
      setSpaceProposal(null);
      setRollbackKind("client-theme");
      setRollbackReauth(false);
      setExportBundle(null);
      setBusy(false);
      setStudioError(null);
      setStudioNotice(null);
    }
  }, [authenticated]);

  useEffect(() => {
    if (!open) {
      setStudioError(null);
      setStudioNotice(null);
      return;
    }
    if (authenticated) {
      void onRefreshStudio();
    }
  }, [open, authenticated, onRefreshStudio]);

  const toggleCap = useCallback((capId: string) => {
    setSelectedCaps((prev) =>
      prev.includes(capId) ? prev.filter((item) => item !== capId) : [...prev, capId],
    );
  }, []);

  const formatErr = (err: unknown): string => {
    if (err instanceof ApiClientError) {
      return `${err.code} (HTTP ${err.status})`;
    }
    return err instanceof Error ? err.message : String(err);
  };

  const baselineThemeArtifact = useMemo<Record<string, unknown>>(
    () =>
      (studioState?.activeThemeRelease?.artifact as Record<string, unknown> | undefined) ??
      (currentTheme as unknown as Record<string, unknown>),
    [studioState?.activeThemeRelease?.artifact, currentTheme],
  );

  const handleGenerate = async () => {
    if (!authenticated || !prompt.trim() || busy) return;
    setBusy(true);
    setStudioError(null);
    setStudioNotice(null);
    try {
      const res = await generateStudioArtifact(apiFetch, {
        packageKind,
        prompt: prompt.trim(),
        title: title.trim() || undefined,
        requestedCapabilities: selectedCaps.length > 0 ? selectedCaps : undefined,
        generationMode,
      });
      setGenResult(res);
      const normalizedLog = normalizeErrorLog(res.errorLog);
      const hasArtifact = Boolean(res.artifact && Object.keys(res.artifact).length > 0);
      if (res.status === "REJECTED" && !hasArtifact) {
        setPreviewTarget(null);
      } else {
        setPreviewTarget({
          packageKind,
          artifact: res.artifact ?? {},
          requestedCapabilities: res.requestedCapabilities ?? [],
          approvedCapabilities: res.release?.approvedCapabilities ?? [],
          artifactSha256: res.artifactSha256,
          repairAttempts: res.repairAttempts,
          errorLog: normalizedLog,
          generationMode: res.generationMode,
          aiGenerated: res.aiGenerated,
          modelUsed: res.modelUsed,
          provider: res.provider,
          usage: res.usage,
          label: res.release?.title ?? (title.trim() || packageKind),
        });
      }
      setContrastAudit(null);
      await onRefreshStudio();
      const modeTag = res.aiGenerated
        ? `AI LLM (${res.modelUsed ?? "gateway"})`
        : "テンプレート (非LLM)";
      if (res.status === "REJECTED") {
        setStudioError(`生成が拒否されました (${res.status}) · ${modeTag} · repairAttempts=${res.repairAttempts}`);
      } else {
        setStudioNotice(`生成完了 (${res.status}) · ${modeTag} · repairAttempts=${res.repairAttempts}`);
      }
    } catch (err) {
      setStudioError(formatErr(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSpaceProposal = async () => {
    if (!authenticated || busy) return;
    setBusy(true);
    setStudioError(null);
    setStudioNotice(null);
    try {
      const msgSnippets = recentMessages
        .map((m) => m.content.trim())
        .filter(Boolean)
        .slice(-10)
        .map((content) => ({ content }));
      const effectivePrompt =
        prompt.trim() ||
        (msgSnippets.length === 0 ? "現在のワークスペース会話から Space と Channel 構成を提案" : undefined);
      const res = await generateStudioSpaceProposal(apiFetch, {
        prompt: effectivePrompt,
        currentSpaceName: currentSpaceName ?? undefined,
        messages: msgSnippets.length > 0 ? msgSnippets : undefined,
        generationMode,
      });
      setSpaceProposal(res);
      const modeLabel = res.aiGenerated
        ? `AI LLM (${res.modelUsed ?? "gateway"})`
        : "テンプレート (非LLM)";
      setStudioNotice(`読み取り専用 Space Proposal を生成しました (${modeLabel}, mutated: false)`);
    } catch (err) {
      setStudioError(formatErr(err));
    } finally {
      setBusy(false);
    }
  };

  const handlePreviewRelease = (rel: StudioReleaseDto) => {
    setStudioError(null);
    setContrastAudit(null);
    setPreviewTarget({
      packageKind: rel.packageKind as StudioPackageKind,
      artifact: rel.artifact ?? {},
      requestedCapabilities: rel.requestedCapabilities ?? [],
      approvedCapabilities: rel.approvedCapabilities ?? [],
      artifactSha256: rel.artifactSha256,
      repairAttempts: 0,
      errorLog: [],
      label: `${rel.title} (${rel.version})`,
    });
  };

  const runReleaseAction = async (label: string, action: () => Promise<void>) => {
    if (!authenticated || busy) return;
    setBusy(true);
    setStudioError(null);
    setStudioNotice(null);
    try {
      await action();
      await onRefreshStudio();
      setStudioNotice(label);
    } catch (err) {
      setStudioError(formatErr(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRollback = async () => {
    if (!authenticated || busy) return;
    setBusy(true);
    setStudioError(null);
    setStudioNotice(null);
    try {
      await rollbackStudioRelease(apiFetch, {
        packageKind: rollbackKind,
        confirmReauth: rollbackReauth,
      });
      await onRefreshStudio();
      setRollbackReauth(false);
      setStudioNotice(`ロールバック完了 (${rollbackKind})`);
    } catch (err) {
      setStudioError(formatErr(err));
    } finally {
      setBusy(false);
    }
  };

  const handleExport = async (rel: StudioReleaseDto) => {
    if (!authenticated || busy) return;
    setBusy(true);
    setStudioError(null);
    setStudioNotice(null);
    try {
      const bundle = await exportStudioRelease(apiFetch, rel.id);
      setExportBundle(bundle);
      setStudioNotice(`サニタイズ済み Export JSON を取得しました (${rel.extensionId})`);
    } catch (err) {
      setStudioError(formatErr(err));
    } finally {
      setBusy(false);
    }
  };

  if (!open) return null;

  const genErrorLog = genResult ? normalizeErrorLog(genResult.errorLog) : [];
  const genPolicy = studioState?.policy?.generation;
  const llmAvailable = genPolicy?.llmAvailable === true;
  const defaultModel = genPolicy?.defaultModel ?? null;
  const usingLlmMode = llmAvailable && generationMode !== "template";

  return (
    <div
      className="v8-studio-backdrop"
      data-testid="v8-studio-backdrop"
      onClick={onClose}
    >
      <div
        className="v8-studio-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="v8-studio-title-heading"
        data-testid="v8-studio-modal"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="v8-studio-head">
          <div className="v8-studio-title-group">
            <h2 id="v8-studio-title-heading">AI UI カスタマイズ Studio &amp; 拡張ライフサイクル</h2>
            <span
              className="v8-studio-wasm-badge"
              data-testid="v8-studio-wasm-disabled-badge"
            >
              WASM / HTML実行 (Tier 2): Wave 5 対象外のため無効
            </span>
          </div>
          <button
            type="button"
            className="v8-icon-btn"
            aria-label="Studio を閉じる"
            data-testid="v8-studio-close"
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <div className="v8-studio-status-bar">
          <span>
            Active Theme:{" "}
            <strong>{studioState?.activeThemeRelease?.title ?? `${currentTheme.name} (built-in)`}</strong>
          </span>
          <span>
            LKG Theme:{" "}
            <strong>{studioState?.lkgThemeRelease?.title ?? "Built-in LKG"}</strong>
          </span>
          <span>
            Active Widgets: <strong>{studioState?.activeWidgetReleases.length ?? 0}</strong>
          </span>
          <span data-testid="v8-studio-revocation-epoch">
            Revocation Epoch: <strong>{studioState?.revocationEpoch ?? 1}</strong>
          </span>
          {safeMode && (
            <span className="v8-ir-badge v8-ir-badge-warning">SAFE_MODE (カスタム実行抑止中)</span>
          )}
        </div>

        {studioError && (
          <div
            className="v8-panel-banner v8-panel-banner-danger"
            role="alert"
            data-testid="v8-studio-error"
          >
            {studioError}
          </div>
        )}
        {studioNotice && (
          <div
            className="v8-panel-banner v8-panel-banner-ok"
            role="status"
            data-testid="v8-studio-notice"
          >
            {studioNotice}
          </div>
        )}

        <div className="v8-studio-body">
          {/* Section A: AI UI Studio (Tier 0 / Tier 1 Generator) */}
          <section
            className="v8-studio-section"
            aria-label="AI UI Studio 生成"
            data-testid="v8-studio-generator-section"
          >
            <div className="v8-studio-section-head">
              <h3>AI UI Studio (Tier 0 / Tier 1 生成 &amp; サンドボックス検証)</h3>
              <div className="v8-studio-actions-row">
                <span
                  className={`v8-ir-badge ${usingLlmMode ? "v8-ir-badge-success" : "v8-ir-badge-warning"}`}
                  data-testid="v8-studio-generation-mode-badge"
                >
                  {usingLlmMode
                    ? `AI LLM生成 (Model Gateway: ${defaultModel ?? "gateway"})`
                    : llmAvailable
                      ? "テンプレートモード (手動選択 — AI自由生成ではありません)"
                      : "テンプレートモード (モデル未接続 — AI自由生成ではありません)"}
                </span>
                <span className="v8-ir-badge v8-ir-badge-info">宣言的 IR のみ</span>
              </div>
            </div>

            {!llmAvailable && (
              <div className="v8-panel-banner v8-panel-banner-warn" data-testid="v8-studio-llm-unavailable-notice">
                Model Gateway 未接続のため決定的なテンプレート生成で動作します（AI自由生成は利用不可
                {genPolicy?.reason ? `: ${genPolicy.reason}` : ""}）。
              </div>
            )}

            <div className="v8-studio-form-grid">
              <label className="v8-ir-field">
                <span className="v8-ir-field-label">パッケージ種別 (Package Kind)</span>
                <select
                  className="v8-ir-input"
                  data-testid="v8-studio-kind"
                  value={packageKind}
                  disabled={busy}
                  onChange={(e) => setPackageKind(e.target.value as StudioPackageKind)}
                >
                  <option value="client-theme">client-theme (Tier 0 テーマ)</option>
                  <option value="client-ui">client-ui (Tier 1 ウィジェット)</option>
                  <option value="ephemeral-reply">ephemeral-reply (Tier 1 一時的返信UI)</option>
                </select>
              </label>

              <label className="v8-ir-field">
                <span className="v8-ir-field-label">生成モード (Generation Mode)</span>
                <select
                  className="v8-ir-input"
                  data-testid="v8-studio-gen-mode-select"
                  value={generationMode}
                  disabled={busy}
                  onChange={(e) => setGenerationMode(e.target.value as StudioGenerationMode)}
                >
                  <option value="auto">
                    {llmAvailable
                      ? `auto (AI LLM: ${defaultModel ?? "gateway"})`
                      : "auto (モデル未接続 -> テンプレートフォールバック)"}
                  </option>
                  <option value="llm" disabled={!llmAvailable}>
                    {llmAvailable
                      ? `llm (AI LLM 必須: ${defaultModel ?? "gateway"})`
                      : "llm (利用不可: モデル未接続)"}
                  </option>
                  <option value="template">template (決定的テンプレートのみ — 非AI)</option>
                </select>
              </label>
            </div>

            <label className="v8-ir-field">
              <span className="v8-ir-field-label">タイトル (任意)</span>
              <input
                type="text"
                className="v8-ir-input"
                data-testid="v8-studio-title"
                placeholder="例: Ocean Compact"
                value={title}
                disabled={busy}
                onChange={(e) => setTitle(e.target.value)}
              />
            </label>

            <label className="v8-ir-field">
              <span className="v8-ir-field-label">生成プロンプト</span>
              <textarea
                rows={3}
                className="v8-ir-input"
                data-testid="v8-studio-prompt"
                placeholder="例: Ocean dark compact theme with crisp contrast / Progress status widget"
                value={prompt}
                disabled={busy}
                onChange={(e) => setPrompt(e.target.value)}
              />
            </label>

            <div className="v8-studio-caps">
              <span className="v8-ir-field-label">要求ケイパビリティ (Allowlist のみ)</span>
              <div className="v8-studio-cap-row">
                {STUDIO_CAPABILITIES.map((cap) => (
                  <label key={cap.id} className="v8-studio-cap-item">
                    <input
                      type="checkbox"
                      checked={selectedCaps.includes(cap.id)}
                      disabled={busy}
                      data-testid={`v8-studio-cap-${cap.id}`}
                      onChange={() => toggleCap(cap.id)}
                    />
                    <span>{cap.label}</span>
                  </label>
                ))}
              </div>
            </div>

            <div className="v8-studio-actions-row">
              <button
                type="button"
                className="v8-send-btn"
                data-testid="v8-studio-generate-btn"
                disabled={!authenticated || busy || !prompt.trim()}
                onClick={() => void handleGenerate()}
              >
                {busy ? "生成中..." : "生成 & サンドボックス検証"}
              </button>

              <button
                type="button"
                className="v8-pill-btn"
                data-testid="v8-studio-space-proposal-btn"
                disabled={!authenticated || busy}
                onClick={() => void handleSpaceProposal()}
              >
                Space 整理案を提案 (Read-only)
              </button>

              {packageKind === "ephemeral-reply" &&
                genResult?.status === "PREVIEW_READY" &&
                genResult.artifact &&
                onSendEphemeralReply && (
                  <button
                    type="button"
                    className="v8-pill-btn"
                    data-testid="v8-studio-send-ephemeral-btn"
                    disabled={busy}
                    onClick={() =>
                      void runReleaseAction("一時的返信UIを現在チャンネルへ投稿しました", async () => {
                        if (!genResult.artifact) return;
                        await onSendEphemeralReply(
                          prompt.trim() || "Ephemeral UI Reply",
                          genResult.artifact,
                        );
                      })
                    }
                  >
                    チャンネルへ一時的UIを投稿
                  </button>
                )}
            </div>

            {genResult && (
              <div className="v8-studio-repair-box" data-testid="v8-studio-repair-badge">
                <div className="v8-studio-section-head">
                  <strong>生成ステータス: {genResult.status}</strong>
                  <span>
                    Repair Attempts: {genResult.repairAttempts} /{" "}
                    {genResult.budgetUsed?.maxRepairAttempts ?? 3}
                  </span>
                </div>
                <div className="v8-studio-provenance-row" data-testid="v8-studio-result-provenance">
                  <span>
                    生成方式:{" "}
                    <strong>
                      {genResult.aiGenerated
                        ? `AI LLM (${genResult.modelUsed ?? "gateway"} / ${genResult.provider ?? "gateway"})`
                        : "テンプレート生成 (AI自由生成ではありません)"}
                    </strong>
                  </span>
                  <span>mode={genResult.generationMode ?? "template"}</span>
                  {genResult.usage && (
                    <span>
                      tokens={genResult.usage.inputTokens}in/{genResult.usage.outputTokens}out · cost=
                      {genResult.usage.estimatedCostMicroUsd}µUSD · {genResult.usage.durationMs}ms
                    </span>
                  )}
                </div>
                {genResult.artifactSha256 && (
                  <div className="v8-muted">SHA-256: {genResult.artifactSha256.slice(0, 16)}...</div>
                )}
                {genErrorLog.length > 0 && (
                  <ul className="v8-studio-error-list">
                    {genErrorLog.map((line, idx) => (
                      <li key={idx}>{line}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            {previewTarget && (
              <div className="v8-studio-preview-wrap">
                <div className="v8-studio-section-head">
                  <strong>PreviewSandbox: {previewTarget.label}</strong>
                  <div className="v8-studio-actions-row">
                    {previewTarget.generationMode && (
                      <span
                        className={`v8-ir-badge ${previewTarget.aiGenerated ? "v8-ir-badge-success" : "v8-ir-badge-warning"}`}
                        data-testid="v8-studio-preview-provenance-badge"
                      >
                        {previewTarget.aiGenerated
                          ? `AI LLM: ${previewTarget.modelUsed ?? "gateway"}`
                          : "テンプレート (非AI)"}
                      </span>
                    )}
                    {contrastAudit && (
                      <span
                        className={`v8-ir-badge ${contrastAudit.allPassed ? "v8-ir-badge-success" : "v8-ir-badge-danger"}`}
                        data-testid="v8-studio-contrast-summary"
                      >
                        {contrastAudit.allPassed ? "WCAG AA PASS" : "WCAG AA FAIL"}
                      </span>
                    )}
                  </div>
                </div>
                <PreviewSandbox
                  packageKind={previewTarget.packageKind}
                  artifact={previewTarget.artifact}
                  baselineArtifact={
                    previewTarget.packageKind === "client-theme" ? baselineThemeArtifact : null
                  }
                  requestedCapabilities={previewTarget.requestedCapabilities}
                  approvedCapabilities={previewTarget.approvedCapabilities}
                  artifactSha256={previewTarget.artifactSha256}
                  repairAttempts={previewTarget.repairAttempts}
                  errorLog={previewTarget.errorLog}
                  onContrastAuditChange={setContrastAudit}
                />
              </div>
            )}

            {spaceProposal && (
              <div className="v8-studio-proposal-card" data-testid="v8-studio-space-proposal-result">
                <div className="v8-studio-section-head">
                  <strong>
                    {spaceProposal.proposal.suggestedIcon} {spaceProposal.proposal.suggestedSpaceName}
                  </strong>
                  <span
                    className="v8-ir-badge v8-ir-badge-info"
                    data-testid="v8-studio-space-proposal-readonly-badge"
                  >
                    readOnly: {String(spaceProposal.readOnly)} / mutated: {String(spaceProposal.mutated)}
                  </span>
                </div>
                <div className="v8-studio-provenance-row" data-testid="v8-studio-space-proposal-provenance">
                  <span>
                    生成方式:{" "}
                    <strong>
                      {spaceProposal.aiGenerated
                        ? `AI LLM (${spaceProposal.modelUsed ?? "gateway"} / ${spaceProposal.provider ?? "gateway"})`
                        : "テンプレート生成 (AI自由生成ではありません)"}
                    </strong>
                  </span>
                  {typeof spaceProposal.repairAttempts === "number" && (
                    <span>repairs={spaceProposal.repairAttempts}</span>
                  )}
                  {spaceProposal.usage && (
                    <span>
                      tokens={spaceProposal.usage.totalTokens} · cost={spaceProposal.usage.estimatedCostMicroUsd}µUSD
                    </span>
                  )}
                </div>
                <div>{spaceProposal.proposal.suggestedDescription}</div>
                <div className="v8-muted">{spaceProposal.proposal.rationale}</div>
                <div>
                  提案チャンネル:
                  {spaceProposal.proposal.suggestedChannels.map((ch) => (
                    <span key={ch.name} className="v8-proposal-ch-chip" style={{ marginLeft: 6 }}>
                      #{ch.name} ({ch.kind})
                    </span>
                  ))}
                </div>
              </div>
            )}
          </section>

          {/* Section B: Marketplace Releases & Lifecycle */}
          <section
            className="v8-studio-section"
            aria-label="Marketplace リリースとライフサイクル"
            data-testid="v8-studio-marketplace-section"
          >
            <div className="v8-studio-section-head">
              <h3>Marketplace Releases &amp; ライフサイクル管理 ({releases.length})</h3>
              <button
                type="button"
                className="v8-pill-btn"
                disabled={!authenticated || busy}
                data-testid="v8-studio-refresh-btn"
                onClick={() => void onRefreshStudio()}
              >
                再読込
              </button>
            </div>

            <div className="v8-studio-release-list">
              {releases.length === 0 ? (
                <div className="v8-side-card" data-testid="v8-studio-releases-empty">
                  <span className="v8-muted">
                    まだ生成されたリリースはありません。左側の Studio からテーマまたはウィジェットを生成してください。
                  </span>
                </div>
              ) : (
                releases.map((rel) => {
                  const isActive = rel.status === "ACTIVE";
                  const isQuarantined = rel.status === "QUARANTINED";
                  const isRevoked = rel.status === "REVOKED";
                  const canApprove = rel.status === "PREVIEW_READY";
                  const canInstall = rel.status === "USER_APPROVED";
                  const canActivate =
                    rel.status === "INSTALLED_DISABLED" || rel.status === "DISABLED";
                  const canDisable =
                    rel.status === "ACTIVE" || rel.status === "INSTALLED_DISABLED";
                  const canRevoke = !isRevoked;

                  return (
                    <article
                      key={rel.id}
                      className={`v8-studio-release-card ${isActive ? "is-active" : isQuarantined ? "is-quarantined" : isRevoked ? "is-revoked" : ""}`}
                      data-testid={`v8-studio-release-${rel.id}`}
                    >
                      <div className="v8-studio-section-head">
                        <strong>
                          {rel.title} ({rel.version})
                        </strong>
                        <div className="v8-studio-actions-row">
                          {rel.isLkg && (
                            <span className="v8-ir-badge v8-ir-badge-success">LKG</span>
                          )}
                          <span className={`v8-ir-badge ${statusBadgeClass(rel.status)}`}>
                            {rel.status}
                          </span>
                        </div>
                      </div>

                      <div className="v8-studio-release-meta">
                        <span>kind={rel.packageKind}</span>
                        <span>ext={rel.extensionId}</span>
                        <span>sha={rel.artifactSha256 ? rel.artifactSha256.slice(0, 12) : "none"}</span>
                        <span>epoch={rel.revocationEpoch}</span>
                        <span>caps=[{rel.requestedCapabilities.join(", ")}]</span>
                      </div>

                      {rel.quarantineReason && (
                        <div className="v8-panel-banner v8-panel-banner-warn">
                          隔離理由: {rel.quarantineReason} (crashCount={rel.crashCount})
                        </div>
                      )}

                      <div className="v8-studio-release-btns">
                        <button
                          type="button"
                          className="v8-pill-btn"
                          data-testid={`v8-studio-preview-${rel.id}`}
                          onClick={() => handlePreviewRelease(rel)}
                        >
                          Preview
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn"
                          disabled={!canApprove || busy}
                          data-testid={`v8-studio-approve-${rel.id}`}
                          onClick={() =>
                            void runReleaseAction(`承認完了: ${rel.title}`, async () => {
                              await approveStudioRelease(apiFetch, rel.id, {
                                expectedArtifactSha256: rel.artifactSha256 ?? undefined,
                                approvedCapabilities: [...rel.requestedCapabilities],
                              });
                            })
                          }
                        >
                          Approve
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn"
                          disabled={!canInstall || busy}
                          data-testid={`v8-studio-install-${rel.id}`}
                          onClick={() =>
                            void runReleaseAction(`インストール完了: ${rel.title}`, async () => {
                              await installStudioRelease(apiFetch, rel.id, {
                                expectedArtifactSha256: rel.artifactSha256 ?? undefined,
                              });
                            })
                          }
                        >
                          Install
                        </button>
                        <button
                          type="button"
                          className="v8-send-btn"
                          disabled={!canActivate || busy}
                          data-testid={`v8-studio-activate-${rel.id}`}
                          onClick={() =>
                            void runReleaseAction(`有効化完了: ${rel.title}`, async () => {
                              await activateStudioRelease(apiFetch, rel.id, {
                                expectedArtifactSha256: rel.artifactSha256 ?? undefined,
                              });
                            })
                          }
                        >
                          Activate
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn"
                          disabled={!canDisable || busy}
                          data-testid={`v8-studio-disable-${rel.id}`}
                          onClick={() =>
                            void runReleaseAction(`無効化完了: ${rel.title}`, async () => {
                              await disableStudioRelease(apiFetch, rel.id);
                            })
                          }
                        >
                          Disable
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn v8-btn-danger"
                          disabled={!canRevoke || busy}
                          data-testid={`v8-studio-revoke-${rel.id}`}
                          onClick={() =>
                            void runReleaseAction(`失効 (Revoke) 完了: ${rel.title}`, async () => {
                              await revokeStudioRelease(apiFetch, rel.id, {
                                reason: "user_revoked_from_studio",
                              });
                            })
                          }
                        >
                          Revoke
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn"
                          disabled={busy}
                          data-testid={`v8-studio-export-${rel.id}`}
                          onClick={() => void handleExport(rel)}
                        >
                          Export
                        </button>
                      </div>
                    </article>
                  );
                })
              )}
            </div>

            {/* Rollback Panel */}
            <div className="v8-studio-rollback-panel">
              <strong>LKG ロールバック (要再認証確認)</strong>
              <div className="v8-studio-actions-row">
                <select
                  className="v8-ir-input"
                  style={{ width: "auto" }}
                  aria-label="ロールバック対象種別"
                  data-testid="v8-studio-rollback-kind"
                  value={rollbackKind}
                  disabled={busy}
                  onChange={(e) => setRollbackKind(e.target.value as StudioReleaseKind)}
                >
                  <option value="client-theme">client-theme</option>
                  <option value="client-ui">client-ui</option>
                </select>

                <label className="v8-studio-cap-item">
                  <input
                    type="checkbox"
                    checked={rollbackReauth}
                    disabled={busy}
                    data-testid="v8-studio-rollback-reauth"
                    onChange={(e) => setRollbackReauth(e.target.checked)}
                  />
                  <span>再認証を確認する (confirmReauth)</span>
                </label>

                <button
                  type="button"
                  className="v8-protected-control v8-protected-btn"
                  disabled={!authenticated || busy}
                  data-testid="v8-studio-rollback-btn"
                  onClick={() => void handleRollback()}
                >
                  ロールバック実行
                </button>
              </div>
            </div>

            {/* Sanitized Export JSON Viewer */}
            <div className="v8-studio-preview-wrap">
              <strong>Sanitized Export JSON</strong>
              <pre className="v8-studio-export-pre" data-testid="v8-studio-export-output">
                {exportBundle
                  ? JSON.stringify(exportBundle, null, 2)
                  : "各リリースの Export ボタンを押すと、tenantId / workspaceId / secret 等を除去したポータブル JSON を表示します。"}
              </pre>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
