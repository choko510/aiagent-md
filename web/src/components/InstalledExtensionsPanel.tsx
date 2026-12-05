import { useCallback, useEffect, useState } from "react";
import {
  type ApiClient,
  ApiClientError,
  makeIdempotencyKey,
  type McpDiscoverResponse,
  type McpProviderItem,
  type SkillInstallationWire,
  type SkillReceiptWire,
  type SkillReleaseWire,
} from "../api/client";
import ConfirmDialog, { type ConfirmRequest } from "./ConfirmDialog";

type Props = {
  apiFetch: ApiClient;
  authenticated: boolean;
  onOpenConnectors: () => void;
  onOpenMarketplace: () => void;
};

export default function InstalledExtensionsPanel({
  apiFetch,
  authenticated,
  onOpenConnectors,
  onOpenMarketplace,
}: Props) {
  const [installations, setInstallations] = useState<SkillInstallationWire[]>([]);
  const [releaseMap, setReleaseMap] = useState<Record<string, SkillReleaseWire>>({});
  const [historyMap, setHistoryMap] = useState<Record<string, SkillReleaseWire[]>>({});
  const [mcpProviders, setMcpProviders] = useState<McpProviderItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmReq, setConfirmReq] = useState<ConfirmRequest | null>(null);

  const [updateTargetId, setUpdateTargetId] = useState<Record<string, string>>({});
  const [upgradeTarget, setUpgradeTarget] = useState<McpProviderItem | null>(null);
  const [upgradeEndpoint, setUpgradeEndpoint] = useState("");
  const [upgradeVersion, setUpgradeVersion] = useState("");
  const [upgradeToolsJson, setUpgradeToolsJson] = useState("");
  const [pinTarget, setPinTarget] = useState<McpProviderItem | null>(null);
  const [pinToolsJson, setPinToolsJson] = useState("");
  const [mcpSecrets, setMcpSecrets] = useState<Record<string, string>>({});
  const [mcpHeaders, setMcpHeaders] = useState<Record<string, string>>({});

  const refresh = useCallback(async () => {
    if (!authenticated) return;
    setLoading(true);
    setErrorMsg(null);
    const errs: string[] = [];
    try {
      const skillRes = await apiFetch<{ installations: SkillInstallationWire[] }>("/v1/extensions/skills/installations");
      const list = skillRes.installations ?? [];
      setInstallations(list);
      const rels: Record<string, SkillReleaseWire> = {};
      await Promise.all(
        list.map(async (inst) => {
          try {
            const detail = await apiFetch<{ release: SkillReleaseWire }>(
              `/v1/extensions/skills/releases/${encodeURIComponent(inst.releaseId)}`,
            );
            rels[inst.releaseId] = detail.release;
          } catch {
            // keep partial
          }
        }),
      );
      setReleaseMap(rels);
    } catch (err) {
      if (!(err instanceof ApiClientError && (err.status === 503 || err.status === 404))) {
        errs.push(err instanceof ApiClientError ? `Skills: ${err.code}` : String(err));
      }
      setInstallations([]);
    }
    try {
      const mcpRes = await apiFetch<{ providers: McpProviderItem[] }>("/v1/mcp/providers");
      setMcpProviders(mcpRes.providers ?? []);
    } catch (err) {
      if (!(err instanceof ApiClientError && err.status === 503)) {
        errs.push(err instanceof ApiClientError ? `MCP: ${err.code}` : String(err));
      }
      setMcpProviders([]);
    }
    if (errs.length > 0) setErrorMsg(errs.join(" / "));
    setLoading(false);
  }, [apiFetch, authenticated]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function loadHistory(installationId: string) {
    try {
      const res = await apiFetch<{ releases: SkillReleaseWire[] }>(
        `/v1/extensions/skills/installations/${encodeURIComponent(installationId)}/history`,
      );
      setHistoryMap((prev) => ({ ...prev, [installationId]: res.releases ?? [] }));
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    }
  }

  function confirmSkillEnable(inst: SkillInstallationWire, rel: SkillReleaseWire) {
    setConfirmReq({
      title: "Skill を明示承認して有効化",
      summary: `${rel.manifest.name} (v${rel.manifest.version}) を有効化します。`,
      details: [
        { label: "Release Digest", value: rel.contentDigest },
        { label: "Requested Capabilities", value: rel.manifest.requestedCapabilities.join(", ") || "(なし)" },
        { label: "Revision", value: String(inst.recordVersion) },
      ],
      warning: rel.scan?.limitations,
      confirmLabel: "承認して有効化",
      onConfirm: async () => {
        setBusy(true);
        try {
          const appRes = await apiFetch<{ receipt: SkillReceiptWire }>("/v1/extensions/skills/approvals", {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey("skill-en-app") },
            body: JSON.stringify({
              action: "enable",
              releaseId: rel.id,
              installationId: inst.id,
              expectedRevision: inst.recordVersion,
              expectedContentDigest: rel.contentDigest,
              ttlSeconds: 3600,
            }),
          });
          const approvalId = (appRes.receipt.result as { approvalId?: string }).approvalId;
          await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(inst.id)}/enable`, {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey("skill-en") },
            body: JSON.stringify({
              expectedRevision: inst.recordVersion,
              expectedContentDigest: rel.contentDigest,
              approvalId,
            }),
          });
          setConfirmReq(null);
          setActionMsg(`${inst.skillName} を有効化しました。`);
          await refresh();
        } finally {
          setBusy(false);
        }
      },
    });
  }

  async function disableSkill(inst: SkillInstallationWire) {
    setBusy(true);
    setErrorMsg(null);
    try {
      await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(inst.id)}/disable`, {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("skill-dis") },
        body: JSON.stringify({ expectedRevision: inst.recordVersion }),
      });
      setActionMsg(`${inst.skillName} を無効化しました。`);
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  function confirmSkillUpdate(inst: SkillInstallationWire) {
    const targetId = (updateTargetId[inst.id] ?? "").trim();
    if (!targetId) return;
    setBusy(true);
    void apiFetch<{ release: SkillReleaseWire }>(`/v1/extensions/skills/releases/${encodeURIComponent(targetId)}`)
      .then((res) => {
        const targetRel = res.release;
        const curRel = releaseMap[inst.releaseId];
        setConfirmReq({
          title: "Skill を新しいリリースへ更新 (明示承認)",
          summary: `${inst.skillName} を v${curRel?.manifest.version ?? inst.releaseId} から v${targetRel.manifest.version} へ更新します。`,
          details: [
            { label: "Target Release", value: `${targetRel.id} (v${targetRel.manifest.version})` },
            { label: "Target Digest", value: targetRel.contentDigest },
            {
              label: "Capabilities Diff",
              value: `${curRel?.manifest.requestedCapabilities.join(",") || "なし"} -> ${targetRel.manifest.requestedCapabilities.join(",") || "なし"}`,
            },
          ],
          confirmLabel: "承認して更新",
          onConfirm: async () => {
            setBusy(true);
            try {
              const appRes = await apiFetch<{ receipt: SkillReceiptWire }>("/v1/extensions/skills/approvals", {
                method: "POST",
                headers: { "Idempotency-Key": makeIdempotencyKey("skill-upd-app") },
                body: JSON.stringify({
                  action: "update",
                  releaseId: targetRel.id,
                  targetReleaseId: targetRel.id,
                  installationId: inst.id,
                  expectedRevision: inst.recordVersion,
                  expectedContentDigest: targetRel.contentDigest,
                  ttlSeconds: 3600,
                }),
              });
              const approvalId = (appRes.receipt.result as { approvalId?: string }).approvalId;
              await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(inst.id)}/update`, {
                method: "POST",
                headers: { "Idempotency-Key": makeIdempotencyKey("skill-upd") },
                body: JSON.stringify({
                  targetReleaseId: targetRel.id,
                  expectedRevision: inst.recordVersion,
                  expectedContentDigest: targetRel.contentDigest,
                  enableAfter: false,
                  approvalId,
                }),
              });
              setConfirmReq(null);
              setActionMsg(
                `${inst.skillName} を v${targetRel.manifest.version} へ更新しました (再有効化は明示操作が必要です)。`,
              );
              await refresh();
            } finally {
              setBusy(false);
            }
          },
        });
      })
      .catch((err) => {
        setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      })
      .finally(() => setBusy(false));
  }

  function confirmSkillRollback(inst: SkillInstallationWire, targetRelId: string) {
    setBusy(true);
    void apiFetch<{ release: SkillReleaseWire }>(`/v1/extensions/skills/releases/${encodeURIComponent(targetRelId)}`)
      .then((res) => {
        const targetRel = res.release;
        setConfirmReq({
          title: "Skill をロールバック (明示承認)",
          summary: `${inst.skillName} を v${targetRel.manifest.version} (${targetRel.id}) へロールバックします。`,
          details: [
            { label: "Target Digest", value: targetRel.contentDigest },
            { label: "Revision", value: String(inst.recordVersion) },
          ],
          confirmLabel: "承認してロールバック",
          onConfirm: async () => {
            setBusy(true);
            try {
              const appRes = await apiFetch<{ receipt: SkillReceiptWire }>("/v1/extensions/skills/approvals", {
                method: "POST",
                headers: { "Idempotency-Key": makeIdempotencyKey("skill-rb-app") },
                body: JSON.stringify({
                  action: "rollback",
                  releaseId: targetRel.id,
                  targetReleaseId: targetRel.id,
                  installationId: inst.id,
                  expectedRevision: inst.recordVersion,
                  expectedContentDigest: targetRel.contentDigest,
                  ttlSeconds: 3600,
                }),
              });
              const approvalId = (appRes.receipt.result as { approvalId?: string }).approvalId;
              await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(inst.id)}/rollback`, {
                method: "POST",
                headers: { "Idempotency-Key": makeIdempotencyKey("skill-rb") },
                body: JSON.stringify({
                  targetReleaseId: targetRel.id,
                  expectedRevision: inst.recordVersion,
                  expectedContentDigest: targetRel.contentDigest,
                  reenable: false,
                  approvalId,
                }),
              });
              setConfirmReq(null);
              setActionMsg(`${inst.skillName} を v${targetRel.manifest.version} へロールバックしました。`);
              await refresh();
            } finally {
              setBusy(false);
            }
          },
        });
      })
      .catch((err) => setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err)))
      .finally(() => setBusy(false));
  }

  function confirmSkillRemoveOrRevoke(inst: SkillInstallationWire, mode: "remove" | "revoke") {
    setConfirmReq({
      title: mode === "revoke" ? "Skill を失効 (Revoke)" : "Skill を削除 (Remove)",
      summary:
        mode === "revoke"
          ? `${inst.skillName} を恒久的に失効します。進行中Runでも再有効化できません。`
          : `${inst.skillName} のインストールを削除します。`,
      confirmLabel: mode === "revoke" ? "失効する" : "削除する",
      danger: true,
      onConfirm: async () => {
        setBusy(true);
        try {
          await apiFetch(`/v1/extensions/skills/installations/${encodeURIComponent(inst.id)}/${mode}`, {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey(`skill-${mode}`) },
            body: mode === "remove" ? JSON.stringify({ expectedRevision: inst.recordVersion }) : undefined,
          });
          setConfirmReq(null);
          setActionMsg(`${inst.skillName} を ${mode === "revoke" ? "失効" : "削除"} しました。`);
          await refresh();
        } finally {
          setBusy(false);
        }
      },
    });
  }

  function confirmMcpApprove(p: McpProviderItem) {
    setConfirmReq({
      title: "MCP Provider を明示承認",
      summary: `${p.displayName} (${p.providerId} v${p.pinnedVersion}) を承認します。`,
      details: [
        { label: "Endpoint", value: p.endpointUrl },
        { label: "Manifest Digest", value: p.manifestDigest },
        { label: "Schema Digest", value: p.schemaDigest },
        { label: "Allowed Tools", value: p.allowedTools.join(", ") || "(なし)" },
      ],
      confirmLabel: "承認する",
      onConfirm: async () => {
        setBusy(true);
        try {
          await apiFetch(`/v1/mcp/providers/${encodeURIComponent(p.providerId)}/approve`, {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey("mcp-app") },
            body: JSON.stringify({
              expectedRecordVersion: p.recordVersion,
              expectedManifestDigest: p.manifestDigest,
              expectedSchemaDigest: p.schemaDigest,
              actorRole: "owner",
            }),
          });
          setConfirmReq(null);
          setActionMsg(`${p.providerId} を承認しました。次にツール Pin と有効化を実行してください。`);
          await refresh();
        } finally {
          setBusy(false);
        }
      },
    });
  }

  async function submitMcpPin() {
    if (!pinTarget) return;
    setBusy(true);
    setErrorMsg(null);
    try {
      const tools = JSON.parse(pinToolsJson) as unknown;
      if (!Array.isArray(tools) || tools.length === 0) {
        throw new Error("tools JSON配列を指定してください。");
      }
      await apiFetch(`/v1/mcp/providers/${encodeURIComponent(pinTarget.providerId)}/pin`, {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mcp-pin") },
        body: JSON.stringify({
          expectedRecordVersion: pinTarget.recordVersion,
          expectedSchemaDigest: pinTarget.schemaDigest,
          tools,
        }),
      });
      setPinTarget(null);
      setActionMsg(`${pinTarget.providerId} のツールを Pin しました。`);
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function mcpAction(p: McpProviderItem, action: "enable" | "disable" | "revoke") {
    setBusy(true);
    setErrorMsg(null);
    try {
      const body =
        action === "enable"
          ? JSON.stringify({
              expectedRecordVersion: p.recordVersion,
              expectedManifestDigest: p.manifestDigest,
              expectedSchemaDigest: p.schemaDigest,
            })
          : action === "disable"
            ? JSON.stringify({ expectedRecordVersion: p.recordVersion })
            : undefined;
      await apiFetch(`/v1/mcp/providers/${encodeURIComponent(p.providerId)}/${action}`, {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey(`mcp-${action}`) },
        body,
      });
      setActionMsg(`${p.providerId} を ${action} しました。`);
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function discoverAndVerifyMcp(p: McpProviderItem) {
    setBusy(true);
    setErrorMsg(null);
    try {
      const res = await apiFetch<McpDiscoverResponse>(
        `/v1/mcp/providers/${encodeURIComponent(p.providerId)}/discover`,
        { method: "POST" },
      );
      if (p.approvalStatus === "approved" && !p.pinnedTools.length) {
        setPinTarget(p);
        setPinToolsJson(JSON.stringify(res.tools, null, 2));
      }
      setActionMsg(
        `${p.providerId}: Discovery 完了 (${res.toolCount}件) / pinnedSchema一致=${String(res.matchesPinnedSchema)}`,
      );
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function bindMcpSecret(p: McpProviderItem) {
    const rawSecret = (mcpSecrets[p.providerId] ?? "").trim();
    if (!rawSecret) return;
    setBusy(true);
    setErrorMsg(null);
    try {
      const hdr = (mcpHeaders[p.providerId] ?? "").trim();
      await apiFetch(`/v1/mcp/providers/${encodeURIComponent(p.providerId)}/credentials`, {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mcp-cred") },
        body: JSON.stringify({
          secret: rawSecret,
          headerName: hdr || undefined,
        }),
      });
      setMcpSecrets((prev) => ({ ...prev, [p.providerId]: "" }));
      setActionMsg(`${p.providerId} の資格情報を Vault に暗号化保存しました。有効化を実行してください。`);
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function submitMcpUpgrade() {
    if (!upgradeTarget) return;
    setBusy(true);
    setErrorMsg(null);
    try {
      const schemas = JSON.parse(upgradeToolsJson) as Array<Record<string, unknown>>;
      await apiFetch(`/v1/mcp/providers/${encodeURIComponent(upgradeTarget.providerId)}/upgrade`, {
        method: "POST",
        headers: { "Idempotency-Key": makeIdempotencyKey("mcp-upg") },
        body: JSON.stringify({
          expectedRecordVersion: upgradeTarget.recordVersion,
          endpointUrl: upgradeEndpoint.trim(),
          pinnedVersion: upgradeVersion.trim(),
          manifest: { endpointUrl: upgradeEndpoint.trim(), version: upgradeVersion.trim() },
          allowedTools: schemas.map((t) => String(t.name)),
          toolSchemas: schemas,
        }),
      });
      setUpgradeTarget(null);
      setActionMsg(`${upgradeTarget.providerId} をアップグレードしました。再承認と再Pinが必要です。`);
      await refresh();
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel-stack">
      <div className="card">
        <div className="row-between">
          <div>
            <h2>追加済み Extensions (Skills / MCP Providers)</h2>
            <p className="muted">
              インストール済み拡張の状態 (installed / enabled / connected)・承認・更新・ロールバック・失効を管理します。
            </p>
          </div>
          <div className="row-gap">
            <button type="button" className="btn-secondary" onClick={onOpenMarketplace}>
              Marketplace へ戻る
            </button>
            <button type="button" className="btn-secondary" onClick={onOpenConnectors}>
              Connectors (AI-03)
            </button>
            <button type="button" className="btn-primary" disabled={loading} onClick={() => void refresh()}>
              {loading ? "更新中..." : "再読込"}
            </button>
          </div>
        </div>
        {!authenticated && <p className="banner warn">ログイン後に追加済み拡張を確認できます。</p>}
        {errorMsg && <div className="banner danger">{errorMsg}</div>}
        {actionMsg && <div className="banner ok">{actionMsg}</div>}
      </div>

      {authenticated && (
        <>
          <div className="card">
            <h3>Skills ({installations.length}件)</h3>
            {installations.length === 0 && <p className="muted">追加済みの Skill はありません。</p>}
            <ul className="catalog-list">
              {installations.map((inst) => {
                const rel = releaseMap[inst.releaseId];
                const hist = historyMap[inst.id] ?? [];
                const prevHist = hist.find((h) => h.id !== inst.releaseId);
                return (
                  <li key={inst.id} className="catalog-item">
                    <div className="row-between">
                      <div>
                        <strong>{rel?.manifest.name ?? inst.skillName}</strong>{" "}
                        <span className="badge">{inst.skillName}</span>{" "}
                        <span className={inst.effective === "ENABLED" ? "badge ok" : "badge warn"}>
                          {inst.effective}
                        </span>
                        <div className="muted">
                          Release: <code>{inst.releaseId}</code> (v{rel?.manifest.version ?? "?"}) / rev=
                          {inst.recordVersion}
                        </div>
                      </div>
                      <div className="row-gap">
                        {inst.effective !== "ENABLED" && inst.effective !== "REVOKED" && rel && (
                          <button
                            type="button"
                            className="btn-primary"
                            disabled={busy}
                            onClick={() => confirmSkillEnable(inst, rel)}
                          >
                            有効化 (要承認)
                          </button>
                        )}
                        {inst.effective === "ENABLED" && (
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={busy}
                            onClick={() => void disableSkill(inst)}
                          >
                            無効化
                          </button>
                        )}
                        {prevHist && inst.effective !== "REVOKED" && (
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={busy}
                            onClick={() => confirmSkillRollback(inst, prevHist.id)}
                          >
                            前版へロールバック
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={busy}
                          onClick={() => void loadHistory(inst.id)}
                        >
                          履歴
                        </button>
                        {inst.effective !== "REVOKED" && (
                          <>
                            <button
                              type="button"
                              className="btn-danger"
                              disabled={busy}
                              onClick={() => confirmSkillRemoveOrRevoke(inst, "revoke")}
                            >
                              失効 (Revoke)
                            </button>
                            <button
                              type="button"
                              className="btn-secondary"
                              disabled={busy}
                              onClick={() => confirmSkillRemoveOrRevoke(inst, "remove")}
                            >
                              削除
                            </button>
                          </>
                        )}
                      </div>
                    </div>

                    {inst.effective !== "REVOKED" && (
                      <div className="row-gap">
                        <input
                          type="text"
                          placeholder="更新先 Release ID (UUIDv7)"
                          value={updateTargetId[inst.id] ?? ""}
                          onChange={(e) => setUpdateTargetId((m) => ({ ...m, [inst.id]: e.target.value }))}
                        />
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={busy || !(updateTargetId[inst.id] ?? "").trim()}
                          onClick={() => confirmSkillUpdate(inst)}
                        >
                          指定Releaseへ更新 (差分確認)
                        </button>
                      </div>
                    )}

                    {hist.length > 0 && (
                      <div className="muted">
                        履歴:{" "}
                        {hist.map((h) => (
                          <button
                            key={h.id}
                            type="button"
                            className="btn-inline"
                            onClick={() => confirmSkillRollback(inst, h.id)}
                          >
                            v{h.manifest.version} ({h.state}) へロールバック
                          </button>
                        ))}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          </div>

          <div className="card">
            <h3>MCP Providers ({mcpProviders.length}件)</h3>
            {mcpProviders.length === 0 && <p className="muted">登録済みの MCP Provider はありません。</p>}
            <ul className="catalog-list">
              {mcpProviders.map((p) => (
                <li key={p.id} className="catalog-item">
                  <div className="row-between">
                    <div>
                      <strong>{p.displayName}</strong> <code>{p.providerId}</code>{" "}
                      <span className="badge">{p.pinnedVersion}</span>{" "}
                      <span className={p.installed ? "badge ok" : "badge danger"}>
                        {p.installed ? "installed" : "revoked"}
                      </span>{" "}
                      <span className={p.enabled ? "badge ok" : "badge warn"}>{p.effectiveState}</span>{" "}
                      {p.executionReadiness && (
                        <span className={p.executionReadiness === "ready" ? "badge ok" : "badge warn"}>
                          readiness:{p.executionReadiness}
                        </span>
                      )}{" "}
                      <span className={p.connected ? "badge ok" : "badge warn"}>
                        {p.connected ? "connected" : p.authState}
                      </span>
                      <div className="muted">
                        Endpoint: <code>{p.endpointUrl}</code> / Approval: <code>{p.approvalStatus}</code> / rev=
                        {p.recordVersion} / epoch={p.revocationEpoch}
                      </div>
                    </div>
                    <div className="row-gap">
                      {p.authMode !== "none" && !p.connected && (
                        <button type="button" className="btn-secondary" onClick={onOpenConnectors}>
                          Connectors設定へ (AI-03)
                        </button>
                      )}
                      {p.approvalStatus === "pending" && p.effectiveState !== "revoked" && (
                        <button
                          type="button"
                          className="btn-primary"
                          disabled={busy}
                          onClick={() => confirmMcpApprove(p)}
                        >
                          承認
                        </button>
                      )}
                      {p.approvalStatus === "approved" && p.effectiveState !== "revoked" && (
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={busy}
                          onClick={() => {
                            setPinTarget(p);
                            setPinToolsJson(
                              JSON.stringify(
                                p.allowedTools.map((name) => ({
                                  name,
                                  description: "MCP tool",
                                  inputSchema: { type: "object" },
                                  riskClass: "external_irreversible",
                                  approvalRequired: true,
                                })),
                                null,
                                2,
                              ),
                            );
                          }}
                        >
                          ツール Pin
                        </button>
                      )}
                      {p.approvalStatus === "approved" && p.pinnedTools.length > 0 && !p.enabled && p.installed && (
                        <button
                          type="button"
                          className="btn-primary"
                          disabled={busy}
                          onClick={() => void mcpAction(p, "enable")}
                        >
                          有効化
                        </button>
                      )}
                      {p.installed && (
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={busy}
                          onClick={() => void discoverAndVerifyMcp(p)}
                        >
                          Discover / Verify
                        </button>
                      )}
                      {p.enabled && (
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={busy}
                          onClick={() => void mcpAction(p, "disable")}
                        >
                          無効化
                        </button>
                      )}
                      {p.installed && (
                        <>
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={busy}
                            onClick={() => {
                              setUpgradeTarget(p);
                              setUpgradeEndpoint(p.endpointUrl);
                              setUpgradeVersion(p.pinnedVersion);
                              setUpgradeToolsJson(
                                JSON.stringify(
                                  p.allowedTools.map((name) => ({
                                    name,
                                    description: "Upgraded tool",
                                    inputSchema: { type: "object" },
                                    riskClass: "external_irreversible",
                                    approvalRequired: true,
                                  })),
                                  null,
                                  2,
                                ),
                              );
                            }}
                          >
                            アップグレード
                          </button>
                          <button
                            type="button"
                            className="btn-danger"
                            disabled={busy}
                            onClick={() =>
                              setConfirmReq({
                                title: "MCP Provider を失効 (Revoke)",
                                summary: `${p.displayName} (${p.providerId}) を失効します。`,
                                confirmLabel: "失効する",
                                danger: true,
                                onConfirm: async () => {
                                  setConfirmReq(null);
                                  await mcpAction(p, "revoke");
                                },
                              })
                            }
                          >
                            失効 (Revoke)
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                  {p.pinnedTools.length > 0 && (
                    <div className="muted">
                      Pinned Tools: {p.pinnedTools.map((t) => `${t.alias} [${t.riskClass}]`).join(", ")}
                    </div>
                  )}
                  {(p.authMode === "bearer" || p.authMode === "api_key_header") && p.installed && (
                    <form
                      className="inline-form"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void bindMcpSecret(p);
                      }}
                    >
                      <input
                        type="password"
                        autoComplete="off"
                        placeholder={`MCP ${p.authMode} secret (Vault暗号化保存)`}
                        value={mcpSecrets[p.providerId] ?? ""}
                        onChange={(e) =>
                          setMcpSecrets((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                        }
                      />
                      {p.authMode === "api_key_header" && (
                        <input
                          type="text"
                          placeholder="Header (e.g. X-Api-Key)"
                          value={mcpHeaders[p.providerId] ?? "X-Api-Key"}
                          onChange={(e) =>
                            setMcpHeaders((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                          }
                        />
                      )}
                      <button type="submit" disabled={busy || !(mcpSecrets[p.providerId] ?? "").trim()}>
                        Bind MCP Secret (Vault)
                      </button>
                    </form>
                  )}
                </li>
              ))}
            </ul>
          </div>
        </>
      )}

      {pinTarget && (
        <div className="card">
          <h3>ツール Pin: {pinTarget.providerId}</h3>
          <textarea rows={6} value={pinToolsJson} onChange={(e) => setPinToolsJson(e.target.value)} />
          <div className="row-gap">
            <button type="button" className="btn-primary" disabled={busy} onClick={() => void submitMcpPin()}>
              Pin 確定
            </button>
            <button type="button" className="btn-secondary" onClick={() => setPinTarget(null)}>
              キャンセル
            </button>
          </div>
        </div>
      )}

      {upgradeTarget && (
        <div className="card">
          <h3>MCP Provider アップグレード: {upgradeTarget.providerId} (承認・Pin はリセットされます)</h3>
          <div className="field">
            <label>Endpoint URL</label>
            <input value={upgradeEndpoint} onChange={(e) => setUpgradeEndpoint(e.target.value)} />
          </div>
          <div className="field">
            <label>Pinned Version</label>
            <input value={upgradeVersion} onChange={(e) => setUpgradeVersion(e.target.value)} />
          </div>
          <div className="field">
            <label>Tool Schemas (JSON配列)</label>
            <textarea rows={5} value={upgradeToolsJson} onChange={(e) => setUpgradeToolsJson(e.target.value)} />
          </div>
          <div className="row-gap">
            <button type="button" className="btn-primary" disabled={busy} onClick={() => void submitMcpUpgrade()}>
              アップグレード反映 (未承認へ戻る)
            </button>
            <button type="button" className="btn-secondary" onClick={() => setUpgradeTarget(null)}>
              キャンセル
            </button>
          </div>
        </div>
      )}

      <ConfirmDialog request={confirmReq} busy={busy} onClose={() => setConfirmReq(null)} />
    </div>
  );
}
