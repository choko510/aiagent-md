import { FormEvent, useEffect, useMemo, useState } from "react";
import type {
  ConsentItem,
  ContextPolicyItem,
  MemoryItem,
  MemoryRevisionItem,
  SemanticMemoryStatus,
} from "../api/client";

type Props = {
  authenticated: boolean;
  busy: boolean;
  selectedTaskId: string | null;
  memories: MemoryItem[];
  revisionsByMemory: Record<string, MemoryRevisionItem[]>;
  consents: ConsentItem[];
  contextPolicy: ContextPolicyItem | null;
  semanticStatus: SemanticMemoryStatus | null;
  onRefreshSemanticStatus: () => Promise<boolean>;
  onRequestSemanticReindex: () => Promise<boolean>;
  onCreateMemory?: (payload: {
    text: string;
    recipient: string;
    consentBasis: "user_explicit" | "approved_setting" | "reviewed_import";
    retentionDays: number;
  }) => Promise<boolean>;
  onUpdateMemory?: (
    memoryId: string,
    payload: {
      expectedRevision: number;
      recipient?: string;
      expiresAt?: string;
    },
  ) => Promise<boolean>;
  onRevokeMemory: (memoryId: string) => Promise<boolean>;
  onLoadRevisions: (memoryId: string) => Promise<boolean>;
  onGrantConsent: (recipient: string) => Promise<boolean>;
  onRevokeConsent: (recipient: string) => Promise<boolean>;
  onSaveContextPolicy: (payload: {
    recipient: string;
    model: string;
    enabled: boolean;
    semanticVerifierMode: "HEURISTIC" | "LLM_GATED";
    expectedRecordVersion: string | null;
  }) => Promise<boolean>;
};

export default function MemoryAndPolicyPanel({
  authenticated,
  busy,
  selectedTaskId,
  memories,
  revisionsByMemory,
  consents,
  contextPolicy,
  semanticStatus,
  onRefreshSemanticStatus,
  onRequestSemanticReindex,
  onCreateMemory,
  onUpdateMemory,
  onRevokeMemory,
  onLoadRevisions,
  onGrantConsent,
  onRevokeConsent,
  onSaveContextPolicy,
}: Props) {
  const [recipientInput, setRecipientInput] = useState("anthropic");
  const [policyRecipient, setPolicyRecipient] = useState(contextPolicy?.recipient ?? "anthropic");
  const [policyModel, setPolicyModel] = useState(contextPolicy?.model ?? "claude-sonnet-5-5");
  const [policyEnabled, setPolicyEnabled] = useState(contextPolicy?.enabled ?? true);
  const [verifierMode, setVerifierMode] = useState<"HEURISTIC" | "LLM_GATED">(
    contextPolicy?.semanticVerifierMode ?? "HEURISTIC",
  );

  // Explicit user memory save state (never auto-saves unverified guesses)
  const [newMemoryText, setNewMemoryText] = useState("");
  const [newMemoryRecipient, setNewMemoryRecipient] = useState(contextPolicy?.recipient ?? "fake");
  const [newMemoryConsentBasis, setNewMemoryConsentBasis] = useState<
    "user_explicit" | "approved_setting" | "reviewed_import"
  >("user_explicit");
  const [newMemoryRetentionDays, setNewMemoryRetentionDays] = useState(30);
  const [piiExternalAck, setPiiExternalAck] = useState(false);

  // Search / filter state (metadata-only; plaintext stays encrypted inside Model Gateway)
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "active" | "revoked">("all");

  // Inline edit state
  const [editingMemoryId, setEditingMemoryId] = useState<string | null>(null);
  const [editRecipient, setEditRecipient] = useState("");
  const [editExpiresAt, setEditExpiresAt] = useState("");

  useEffect(() => {
    setPolicyRecipient(contextPolicy?.recipient ?? "anthropic");
    setPolicyModel(contextPolicy?.model ?? "claude-sonnet-5-5");
    setPolicyEnabled(contextPolicy?.enabled ?? true);
    setVerifierMode(contextPolicy?.semanticVerifierMode ?? "HEURISTIC");
    if (contextPolicy?.recipient) {
      setNewMemoryRecipient(contextPolicy.recipient);
    }
  }, [selectedTaskId, contextPolicy]);

  useEffect(() => {
    setEditingMemoryId(null);
  }, [selectedTaskId]);

  const filteredMemories = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return memories.filter((m) => {
      if (statusFilter === "active" && m.revoked) return false;
      if (statusFilter === "revoked" && !m.revoked) return false;
      if (!q) return true;
      return (
        m.id.toLowerCase().includes(q) ||
        m.recipient.toLowerCase().includes(q) ||
        m.consentBasis.toLowerCase().includes(q) ||
        m.sourceArtifactRef.toLowerCase().includes(q) ||
        (m.projectionArtifactRef ?? "").toLowerCase().includes(q)
      );
    });
  }, [memories, searchQuery, statusFilter]);

  const isExternalRecipient = newMemoryRecipient.trim() !== "" && !["fake", "local"].includes(newMemoryRecipient.trim());

  async function submitConsent(e: FormEvent) {
    e.preventDefault();
    if (!recipientInput.trim()) return;
    await onGrantConsent(recipientInput.trim());
  }

  async function submitPolicy(e: FormEvent) {
    e.preventDefault();
    if (!selectedTaskId || !policyRecipient.trim() || !policyModel.trim()) return;
    await onSaveContextPolicy({
      recipient: policyRecipient.trim(),
      model: policyModel.trim(),
      enabled: policyEnabled,
      semanticVerifierMode: verifierMode,
      expectedRecordVersion: contextPolicy ? String(contextPolicy.recordVersion) : "0",
    });
  }

  async function submitCreateMemory(e: FormEvent) {
    e.preventDefault();
    if (!onCreateMemory || !selectedTaskId || !newMemoryText.trim() || !newMemoryRecipient.trim()) return;
    if (isExternalRecipient && !piiExternalAck) return;
    const ok = await onCreateMemory({
      text: newMemoryText.trim(),
      recipient: newMemoryRecipient.trim(),
      consentBasis: newMemoryConsentBasis,
      retentionDays: Math.max(1, Math.min(3650, Number(newMemoryRetentionDays) || 30)),
    });
    if (ok) {
      setNewMemoryText("");
      setPiiExternalAck(false);
    }
  }

  function startEditing(m: MemoryItem) {
    setEditingMemoryId(m.id);
    setEditRecipient(m.recipient);
    setEditExpiresAt(m.expiresAt);
  }

  async function submitEditMemory(e: FormEvent, m: MemoryItem) {
    e.preventDefault();
    if (!onUpdateMemory) return;
    const ok = await onUpdateMemory(m.id, {
      expectedRevision: m.revision,
      recipient: editRecipient.trim() || undefined,
      expiresAt: editExpiresAt.trim() || undefined,
    });
    if (ok) {
      setEditingMemoryId(null);
    }
  }

  return (
    <div className="console-grid" data-testid="memory-policy-panel">
      <div className="panel">
        <h2>外部モデル 記憶・利用同意管理</h2>
        <p className="muted">
          平文の記憶は API に保持されず、Model Gateway 内で暗号化保管されます。同意を撤回すると、削除履歴（復元時の再適用防止）によりモデル事業者への送信が直ちに遮断されます。
        </p>
        <form onSubmit={(e) => void submitConsent(e)} className="inline-form">
          <input
            type="text"
            value={recipientInput}
            onChange={(e) => setRecipientInput(e.target.value)}
            placeholder="送信先モデル事業者 (例: anthropic, openai)"
            aria-label="Memory同意送信先"
          />
          <button type="submit" disabled={!authenticated || busy || !recipientInput.trim()}>
            同意付与
          </button>
        </form>

        <ul className="compact-list">
          {consents.map((c) => (
            <li key={c.recipient} className="row-between" data-testid={`consent-${c.recipient}`}>
              <span>
                <strong>{c.recipient}</strong> · {c.granted ? "GRANTED" : "REVOKED"} (v{c.recordVersion})
              </span>
              {c.granted ? (
                <button
                  type="button"
                  className="danger-btn"
                  disabled={!authenticated || busy}
                  onClick={() => void onRevokeConsent(c.recipient)}
                >
                  同意撤回
                </button>
              ) : (
                <button
                  type="button"
                  disabled={!authenticated || busy}
                  onClick={() => void onGrantConsent(c.recipient)}
                >
                  再同意
                </button>
              )}
            </li>
          ))}
        </ul>

        <h3>Semantic Memory (Mem0 OSS) 状態・再インデックス</h3>
        <div className="card-subtle" data-testid="semantic-memory-status">
          <div>
            Semantic 検索:{" "}
            <strong>{semanticStatus?.semanticEnabled ? "ON" : "OFF (default-off)"}</strong> ·{" "}
            {semanticStatus?.availabilityReason ?? "UNLOADED"} · gate={semanticStatus?.productionGate ?? "hard_off"}
          </div>
          <div className="muted">
            Retrieval: <strong>{semanticStatus?.retrievalMode ?? "keyword_fallback"}</strong> · pgvector:{" "}
            {semanticStatus?.pgvectorAvailable ? "available" : "unavailable (keyword fallback)"} · Auto-Save:{" "}
            {semanticStatus?.autoSaveEnabled ? "ON (opt-in)" : "OFF (default-off)"}
          </div>
          <div className="muted">
            Provider/Model: {semanticStatus?.provider ?? "-"} / {semanticStatus?.embeddingModelVersion ?? "-"} · Consent:{" "}
            {semanticStatus?.consentGranted ? "GRANTED" : "REQUIRED/REVOKED"}
          </div>
          {semanticStatus?.reindexRequired && (
            <div className="muted" data-testid="semantic-reindex-required">
              別モデル世代 ({(semanticStatus.previousModelVersions ?? []).join(", ")}) の履歴があるため、現在モデルでの再インデックスが推奨されます。
            </div>
          )}
          {semanticStatus && (
            <div className="muted">
              Index: cursor={semanticStatus.cursor?.status ?? "idle"} · vectors={semanticStatus.indexedVectorCount} ·
              pending={semanticStatus.jobs.pending} · succeeded={semanticStatus.jobs.succeeded} · stale=
              {semanticStatus.jobs.rejectedStale} · failed={semanticStatus.jobs.failed}
              {semanticStatus.latestReceipt
                ? ` · last=${semanticStatus.latestReceipt.outcome}${
                    semanticStatus.latestReceipt.reasonCode ? `(${semanticStatus.latestReceipt.reasonCode})` : ""
                  }`
                : ""}
            </div>
          )}
          <div className="btn-row">
            <button
              type="button"
              disabled={!authenticated || busy}
              onClick={() => void onRefreshSemanticStatus()}
              data-testid="semantic-refresh-btn"
            >
              状態更新
            </button>
            <button
              type="button"
              disabled={!authenticated || busy || !semanticStatus?.semanticEnabled}
              onClick={() => void onRequestSemanticReindex()}
              data-testid="semantic-reindex-btn"
            >
              再インデックス要求
            </button>
          </div>
        </div>

        <h3>タスク別 Context Policy {selectedTaskId ? `(${selectedTaskId.slice(0, 8)})` : ""}</h3>
        {!selectedTaskId ? (
          <p className="muted">Tasks タブでタスクを選択すると Context Policy を編集できます。</p>
        ) : (
          <form onSubmit={(e) => void submitPolicy(e)} className="stack-form">
            {contextPolicy && (
              <p className="muted">
                現行: {contextPolicy.recipient} / {contextPolicy.model} / enabled={String(contextPolicy.enabled)} / mode=
                {contextPolicy.semanticVerifierMode} (v{contextPolicy.recordVersion})
              </p>
            )}
            <input
              type="text"
              value={policyRecipient}
              onChange={(e) => setPolicyRecipient(e.target.value)}
              placeholder="送信先モデル事業者"
              aria-label="Policy送信先"
            />
            <input
              type="text"
              value={policyModel}
              onChange={(e) => setPolicyModel(e.target.value)}
              placeholder="利用モデル名"
              aria-label="Policyモデル"
            />
            <select
              value={verifierMode}
              onChange={(e) => setVerifierMode(e.target.value as "HEURISTIC" | "LLM_GATED")}
              aria-label="Semantic Verifierモード"
            >
              <option value="HEURISTIC">自動判定 (HEURISTIC)</option>
              <option value="LLM_GATED">LLM 二重検証 (LLM_GATED)</option>
            </select>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={policyEnabled}
                onChange={(e) => setPolicyEnabled(e.target.checked)}
              />
              Context 圧縮送信を有効化
            </label>
            <button type="submit" disabled={!authenticated || busy}>
              Context Policy 保存
            </button>
          </form>
        )}
      </div>

      <div className="panel">
        <h2>Task Memory 管理 ({filteredMemories.length} / {memories.length})</h2>
        {!selectedTaskId ? (
          <p className="muted">左の一覧または Tasks タブで対象タスクを選択してください。</p>
        ) : (
          <>
            {onCreateMemory && (
              <form onSubmit={(e) => void submitCreateMemory(e)} className="stack-form" data-testid="memory-create-form">
                <h3>明示保存（暗号化 Memory 登録）</h3>
                <p className="muted">
                  未確認の推測は自動保存しません。ユーザーが明示入力した内容のみ暗号化し、同意済み送信先と保持期限付きで保存します。
                </p>
                <textarea
                  rows={2}
                  value={newMemoryText}
                  onChange={(e) => setNewMemoryText(e.target.value)}
                  placeholder="記憶する内容を入力（APIキー等の秘密は拒否されます）"
                  aria-label="Memory保存本文"
                  data-testid="memory-create-text"
                />
                <div className="inline-form">
                  <input
                    type="text"
                    value={newMemoryRecipient}
                    onChange={(e) => setNewMemoryRecipient(e.target.value)}
                    placeholder="送信先 (例: fake, anthropic, openai)"
                    aria-label="Memory送信先"
                    data-testid="memory-create-recipient"
                  />
                  <select
                    value={newMemoryConsentBasis}
                    onChange={(e) =>
                      setNewMemoryConsentBasis(
                        e.target.value as "user_explicit" | "approved_setting" | "reviewed_import",
                      )
                    }
                    aria-label="同意根拠"
                  >
                    <option value="user_explicit">user_explicit（明示保存）</option>
                    <option value="approved_setting">approved_setting（許可済み設定）</option>
                    <option value="reviewed_import">reviewed_import（確認済み取込）</option>
                  </select>
                  <input
                    type="number"
                    min={1}
                    max={3650}
                    value={newMemoryRetentionDays}
                    onChange={(e) => setNewMemoryRetentionDays(Number(e.target.value))}
                    aria-label="保持日数"
                  />
                </div>
                {isExternalRecipient && (
                  <label className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={piiExternalAck}
                      onChange={(e) => setPiiExternalAck(e.target.checked)}
                      data-testid="memory-external-pii-ack"
                    />
                    個人情報を含む外部送信・外部 embedding には送信先別同意（上記付与）が必要であることを確認しました
                  </label>
                )}
                <button
                  type="submit"
                  disabled={
                    !authenticated ||
                    busy ||
                    !newMemoryText.trim() ||
                    !newMemoryRecipient.trim() ||
                    (isExternalRecipient && !piiExternalAck)
                  }
                  data-testid="memory-create-submit"
                >
                  暗号化して保存
                </button>
              </form>
            )}

            <div className="inline-form" data-testid="memory-filter-bar">
              <input
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="メタデータ検索 (送信先 / 根拠 / 出典Artifact / ID)"
                aria-label="Memoryメタデータ検索"
                data-testid="memory-search-input"
              />
              <select
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value as "all" | "active" | "revoked")}
                aria-label="Memory状態フィルタ"
                data-testid="memory-status-filter"
              >
                <option value="all">すべて</option>
                <option value="active">ACTIVE のみ</option>
                <option value="revoked">REVOKED のみ</option>
              </select>
            </div>

            {filteredMemories.length === 0 ? (
              <p className="muted">条件に一致する Memory はありません。</p>
            ) : (
              <ul className="compact-list">
                {filteredMemories.map((m) => (
                  <li key={m.id} className="card-subtle" data-testid={`memory-${m.id}`}>
                    <div>
                      <strong>{m.recipient}</strong> · rev {m.revision} · {m.revoked ? "REVOKED" : "ACTIVE"} · basis=
                      {m.consentBasis}
                    </div>
                    <div className="muted">
                      source={m.sourceArtifactRef.slice(0, 8)}
                      {m.projectionArtifactRef ? ` · proj=${m.projectionArtifactRef.slice(0, 8)}` : ""} · observed=
                      {m.observedAt} · expires={m.expiresAt}
                    </div>
                    <div className="btn-row">
                      <button
                        type="button"
                        disabled={!authenticated || busy}
                        onClick={() => void onLoadRevisions(m.id)}
                      >
                        履歴表示
                      </button>
                      {onUpdateMemory && !m.revoked && (
                        <button
                          type="button"
                          disabled={!authenticated || busy}
                          onClick={() => startEditing(m)}
                          data-testid={`edit-memory-${m.id}`}
                        >
                          メタデータ編集
                        </button>
                      )}
                      {!m.revoked && (
                        <button
                          type="button"
                          className="danger-btn"
                          disabled={!authenticated || busy}
                          onClick={() => void onRevokeMemory(m.id)}
                          data-testid={`revoke-memory-${m.id}`}
                        >
                          削除（復元時再適用を防止）
                        </button>
                      )}
                    </div>
                    {editingMemoryId === m.id && onUpdateMemory && (
                      <form
                        onSubmit={(e) => void submitEditMemory(e, m)}
                        className="stack-form"
                        data-testid={`edit-form-${m.id}`}
                      >
                        <div className="inline-form">
                          <input
                            type="text"
                            value={editRecipient}
                            onChange={(e) => setEditRecipient(e.target.value)}
                            placeholder="送信先"
                            aria-label="編集後の送信先"
                          />
                          <input
                            type="text"
                            value={editExpiresAt}
                            onChange={(e) => setEditExpiresAt(e.target.value)}
                            placeholder="有効期限 (ISO UTC)"
                            aria-label="編集後の有効期限"
                          />
                        </div>
                        <div className="btn-row">
                          <button type="submit" disabled={!authenticated || busy}>
                            変更を保存 (CAS rev {m.revision})
                          </button>
                          <button type="button" onClick={() => setEditingMemoryId(null)}>
                            キャンセル
                          </button>
                        </div>
                      </form>
                    )}
                    {revisionsByMemory[m.id] && (
                      <ul className="compact-list">
                        {revisionsByMemory[m.id].map((rev) => (
                          <li key={rev.revision}>
                            r{rev.revision} [{rev.changeKind ?? "updated"}]: {rev.recipient}
                            {rev.consentBasis ? ` (${rev.consentBasis})` : ""} · {rev.recordedAt ?? rev.editedAt ?? rev.expiresAt}
                          </li>
                        ))}
                      </ul>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </div>
  );
}
