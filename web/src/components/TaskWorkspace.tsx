import { FormEvent, lazy, Suspense, useMemo, useState } from "react";
import {
  ApiClientError,
  makeIdempotencyKey,
  registerObjectUrl,
  revokeObjectUrl,
  type ApprovalRow,
  type BrowserSessionItem,
  type FullTaskView,
  type ModelCatalogItem,
  type ResourceProjection,
  type TaskSummary,
} from "../api/client";
import ApprovalPanel from "./ApprovalPanel";
import SafeMarkdown from "./SafeMarkdown";

const BrowserLiveObservationPanel = lazy(() => import("./BrowserLiveObservationPanel"));

export type TaskTimelineItem = {
  offset: number;
  kind: string;
  occurredAt: string | null;
  summary: string;
  tool?: string | null;
  status?: string | null;
  evidenceUrl?: string | null;
  observedAt?: string | null;
  verified?: boolean | null;
  artifactId?: string | null;
};

export type TaskSubmitOutcome =
  | { ok: true; taskId: string }
  | {
      ok: false;
      retryable: boolean;
      unknownAck?: boolean;
      retryAfterSeconds?: number | null;
      code: string;
      status?: number;
    };

export type SseConnectionState = "IDLE" | "LIVE" | "RECONNECTING" | "DISCONNECTED" | "PAUSED" | "ENDED";

type AttachedArtifact = {
  artifactId: string;
  displayName: string;
  format: string;
  sha256: string;
  byteLength: number;
};

type Props = {
  authenticated: boolean;
  busy: boolean;
  tasks: TaskSummary[];
  taskTotal?: number;
  taskHasMore?: boolean;
  taskSearch?: string;
  taskStateFilter?: string;
  taskPageOffset?: number;
  models?: ModelCatalogItem[];
  modelsGatewayConnected?: boolean;
  resourceStatus?: ResourceProjection | null;
  selectedTaskId: string | null;
  taskDetail: FullTaskView | null;
  detailMatchesSelected: boolean;
  eventsText: string;
  timelineEvents?: TaskTimelineItem[];
  streamPreviewText?: string;
  sseStatus?: SseConnectionState;
  ssePaused?: boolean;
  sseTruncatedCount?: number;
  browserSessions?: BrowserSessionItem[];
  apiFetch?: <T>(path: string, init?: RequestInit) => Promise<T>;
  onOpenTakeover?: (sessionId: string) => void;
  onCreateTask: (
    goal: string,
    profile: "default" | "browser" | "sandbox" | "anthropic",
    model?: string | null,
  ) => Promise<boolean>;
  onCreateTaskWithOptions?: (opts: {
    goal: string;
    profile: "default" | "browser" | "sandbox" | "anthropic";
    model?: string | null;
    deadlineAt?: string | null;
    idempotencyKey: string;
  }) => Promise<TaskSubmitOutcome>;
  onSearchTasks?: (q: string, state: string, offset: number) => void;
  onSelectTask: (taskId: string) => void;
  onControlTask: (action: "pause" | "resume" | "cancel") => Promise<boolean>;
  onSteerTask: (newGoal: string) => Promise<boolean>;
  onDecideApproval: (approval: ApprovalRow, decision: "APPROVED" | "REJECTED") => Promise<boolean>;
  onToggleSsePause?: () => void;
  onReconnectSse?: () => void;
  onRefreshTask?: () => void;
};

const TERMINAL_STATES = new Set(["SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "BUDGET_EXHAUSTED"]);
const CHUNK_SIZE = 512 * 1024;
const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;

function hexDigest(buffer: ArrayBuffer): string {
  return Array.from(new Uint8Array(buffer))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function taskStateLabel(state: string): { text: string; badgeClass: string } {
  switch (state) {
    case "SUCCEEDED":
      return { text: "完了 (SUCCEEDED)", badgeClass: "badge badge-ok" };
    case "PARTIAL":
      return { text: "一部完了 (PARTIAL)", badgeClass: "badge badge-warn" };
    case "RUNNING":
    case "CLAIMED":
      return { text: `実行中 (${state})`, badgeClass: "badge badge-info" };
    case "QUEUED":
    case "CREATED":
      return { text: `受付済み・待機中 (${state})`, badgeClass: "badge badge-info" };
    case "WAITING_APPROVAL":
    case "WAITING_INPUT":
    case "WAITING_RECONCILIATION":
      return { text: `確認・操作待ち (${state})`, badgeClass: "badge badge-warn" };
    case "PAUSED":
      return { text: "一時停止中 (PAUSED)", badgeClass: "badge badge-info" };
    case "CANCELLING":
      return { text: "停止処理中 (CANCELLING)", badgeClass: "badge badge-warn" };
    case "CANCELLED":
    case "FAILED":
    case "EXPIRED":
    case "BUDGET_EXHAUSTED":
      return { text: `終了 (${state})`, badgeClass: "badge badge-warn" };
    default:
      return { text: state, badgeClass: "badge badge-info" };
  }
}

function safeHttpHref(raw: string | null | undefined): string | null {
  if (!raw) return null;
  try {
    const u = new URL(raw.trim());
    return u.protocol === "https:" || u.protocol === "http:" ? u.toString() : null;
  } catch {
    return null;
  }
}

export default function TaskWorkspace({
  authenticated,
  busy,
  tasks,
  taskTotal,
  taskHasMore = false,
  taskSearch = "",
  taskStateFilter = "",
  taskPageOffset = 0,
  models = [],
  modelsGatewayConnected = false,
  resourceStatus = null,
  selectedTaskId,
  taskDetail,
  detailMatchesSelected,
  eventsText,
  timelineEvents = [],
  streamPreviewText = "",
  sseStatus = "IDLE",
  ssePaused = false,
  sseTruncatedCount = 0,
  browserSessions = [],
  apiFetch,
  onOpenTakeover,
  onCreateTask,
  onCreateTaskWithOptions,
  onSearchTasks,
  onSelectTask,
  onControlTask,
  onSteerTask,
  onDecideApproval,
  onToggleSsePause,
  onReconnectSse,
  onRefreshTask,
}: Props) {
  const [goal, setGoal] = useState("");
  const [profile, setProfile] = useState<"default" | "browser" | "sandbox" | "anthropic">("default");
  const [selectedModel, setSelectedModel] = useState<string>("");
  const [deadlineLocal, setDeadlineLocal] = useState("");
  const [constraintsNote, setConstraintsNote] = useState("");
  const [attachments, setAttachments] = useState<AttachedArtifact[]>([]);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [pendingSubmit, setPendingSubmit] = useState<{
    key: string;
    fingerprint: string;
    phase: "idle" | "submitting" | "unknown_ack" | "retryable_error" | "validation_error";
    message?: string;
    retryAfterSeconds?: number | null;
  } | null>(null);

  const [steerGoal, setSteerGoal] = useState("");
  const [localSearch, setLocalSearch] = useState(taskSearch);
  const [localStateFilter, setLocalStateFilter] = useState(taskStateFilter);

  const effectiveGoal = useMemo(() => {
    const parts: string[] = [];
    const base = goal.trim();
    if (base) parts.push(base);
    if (constraintsNote.trim()) {
      parts.push(`[制約・前提] ${constraintsNote.trim()}`);
    }
    for (const att of attachments) {
      parts.push(
        `[添付Artifact参照: artifactId=${att.artifactId}, name=${att.displayName}, format=${att.format}, sha256=${att.sha256.slice(0, 16)}]`,
      );
    }
    return parts.join("\n");
  }, [goal, constraintsNote, attachments]);

  const deadlineIso = useMemo(() => {
    if (!deadlineLocal) return null;
    const ms = Date.parse(deadlineLocal);
    return Number.isFinite(ms) ? new Date(ms).toISOString() : null;
  }, [deadlineLocal]);

  const draftFingerprint = useMemo(
    () =>
      JSON.stringify({
        goal: effectiveGoal,
        profile,
        model: selectedModel || null,
        deadlineAt: deadlineIso,
      }),
    [effectiveGoal, profile, selectedModel, deadlineIso],
  );

  async function executeSubmit(reuseKey?: string) {
    if (!goal.trim()) return;
    if (pendingSubmit?.phase === "submitting") return;

    const idemKey =
      reuseKey ??
      (pendingSubmit &&
      pendingSubmit.fingerprint === draftFingerprint &&
      (pendingSubmit.phase === "unknown_ack" || pendingSubmit.phase === "retryable_error")
        ? pendingSubmit.key
        : makeIdempotencyKey("task"));

    setPendingSubmit({ key: idemKey, fingerprint: draftFingerprint, phase: "submitting" });

    if (onCreateTaskWithOptions) {
      const res = await onCreateTaskWithOptions({
        goal: effectiveGoal,
        profile,
        model: selectedModel || null,
        deadlineAt: deadlineIso,
        idempotencyKey: idemKey,
      });
      if (res.ok) {
        setGoal("");
        setDeadlineLocal("");
        setConstraintsNote("");
        setAttachments([]);
        setPendingSubmit(null);
      } else {
        setPendingSubmit({
          key: idemKey,
          fingerprint: draftFingerprint,
          phase: res.unknownAck ? "unknown_ack" : res.retryable ? "retryable_error" : "validation_error",
          message: res.code,
          retryAfterSeconds: res.retryAfterSeconds ?? null,
        });
      }
      return;
    }

    const ok = await onCreateTask(effectiveGoal, profile, selectedModel || null);
    if (ok) {
      setGoal("");
      setDeadlineLocal("");
      setConstraintsNote("");
      setAttachments([]);
      setPendingSubmit(null);
    } else {
      setPendingSubmit({
        key: idemKey,
        fingerprint: draftFingerprint,
        phase: "validation_error",
      });
    }
  }

  async function submitGoal(e: FormEvent) {
    e.preventDefault();
    await executeSubmit();
  }

  async function handleAttachFile(file: File | null) {
    if (!file || !apiFetch) return;
    setUploadError(null);
    if (file.size <= 0 || file.size > MAX_UPLOAD_BYTES) {
      setUploadError("ファイルサイズは 1B〜20MiB の範囲で指定してください。");
      return;
    }
    setUploadBusy(true);
    try {
      const bytes = await file.arrayBuffer();
      const digest = hexDigest(await crypto.subtle.digest("SHA-256", bytes));
      const started = await apiFetch<{ uploadId: string }>("/v1/multimodal/uploads", {
        method: "POST",
        body: JSON.stringify({
          fileName: file.name,
          declaredMediaType: file.type || "application/octet-stream",
          byteLength: file.size,
          sha256: digest,
          idempotencyKey: `composer-${digest.slice(0, 32)}`,
        }),
      });
      for (let offset = 0, idx = 0; offset < file.size; offset += CHUNK_SIZE, idx += 1) {
        const part = bytes.slice(offset, Math.min(offset + CHUNK_SIZE, file.size));
        await apiFetch(`/v1/multimodal/uploads/${encodeURIComponent(started.uploadId)}/chunks/${idx}`, {
          method: "PUT",
          headers: {
            "Content-Type": "application/octet-stream",
            "X-Chunk-Sha256": hexDigest(await crypto.subtle.digest("SHA-256", part)),
          },
          body: part,
        });
      }
      const completed = await apiFetch<AttachedArtifact>(
        `/v1/multimodal/uploads/${encodeURIComponent(started.uploadId)}/complete`,
        { method: "POST", body: "{}" },
      );
      setAttachments((prev) =>
        prev.some((x) => x.artifactId === completed.artifactId) ? prev : [...prev, completed],
      );
    } catch (err) {
      setUploadError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setUploadBusy(false);
    }
  }

  async function submitSteer(e: FormEvent) {
    e.preventDefault();
    if (!steerGoal.trim()) return;
    if (await onSteerTask(steerGoal.trim())) {
      setSteerGoal("");
    }
  }

  async function downloadReferencedArtifact(artifactId: string) {
    try {
      const res = await fetch(`/v1/artifacts/generated/${encodeURIComponent(artifactId)}/download`, {
        credentials: "include",
      });
      if (!res.ok) return;
      const blob = await res.blob();
      const objUrl = registerObjectUrl(URL.createObjectURL(blob));
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = `artifact-${artifactId.slice(0, 8)}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => revokeObjectUrl(objUrl), 5000);
    } catch {
      // handled safely
    }
  }

  const hasUnknownEffect = Boolean(
    detailMatchesSelected && taskDetail?.effects.some((ef) => ef.status === "UNKNOWN"),
  );
  const taskTerminal = Boolean(detailMatchesSelected && taskDetail && TERMINAL_STATES.has(taskDetail.state));
  const taskPaused = Boolean(detailMatchesSelected && taskDetail?.state === "PAUSED");
  const hasBrowserForTask = Boolean(
    detailMatchesSelected && taskDetail && browserSessions.some((s) => s.taskId === taskDetail.id),
  );
  const evidenceItems = useMemo(() => {
    const out: Array<{ url: string; observedAt: string | null; verified: boolean | null; label: string }> = [];
    const seen = new Set<string>();
    for (const ev of timelineEvents) {
      const safe = safeHttpHref(ev.evidenceUrl);
      if (safe && !seen.has(safe)) {
        seen.add(safe);
        out.push({
          url: safe,
          observedAt: ev.observedAt ?? ev.occurredAt,
          verified: ev.verified ?? null,
          label: ev.kind,
        });
      }
    }
    return out;
  }, [timelineEvents]);

  const artifactRefs = useMemo(() => {
    const ids = new Set<string>();
    for (const ev of timelineEvents) {
      if (ev.artifactId) ids.add(ev.artifactId);
    }
    return Array.from(ids);
  }, [timelineEvents]);

  const filteredTasks = useMemo(() => {
    if (onSearchTasks) return tasks;
    const q = localSearch.trim().toLowerCase();
    return tasks.filter((t) => {
      if (localStateFilter && t.state !== localStateFilter) return false;
      if (!q) return true;
      return (t.goalSummary ?? "").toLowerCase().includes(q) || t.id.toLowerCase().includes(q);
    });
  }, [tasks, onSearchTasks, localSearch, localStateFilter]);

  const pressureBlocked = Boolean(resourceStatus && (resourceStatus.blocked || resourceStatus.draining));

  return (
    <div className="console-grid" data-testid="task-workspace">
      <div className="panel">
        <h2>新しい Task / チャット投入</h2>
        {pressureBlocked && resourceStatus && (
          <div className="banner banner-error" role="alert" data-testid="resource-pressure-banner">
            資源ガバナンス警告: {resourceStatus.pressureLevel}
            {resourceStatus.blockReason ? ` (${resourceStatus.blockReason})` : ""}。
            {resourceStatus.recovery?.retryAfterSeconds
              ? `約 ${resourceStatus.recovery.retryAfterSeconds} 秒後に再試行してください。`
              : ""}
          </div>
        )}
        <form onSubmit={(e) => void submitGoal(e)} className="stack-form">
          <textarea
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="達成したい目標や調査・依頼内容を入力..."
            aria-label="新しいTask目標"
            rows={3}
            maxLength={20000}
            className="composer-textarea"
          />
          <div className="composer-row">
            <select
              value={profile}
              onChange={(e) => setProfile(e.target.value as typeof profile)}
              aria-label="実行プロファイル"
            >
              <option value="default">default</option>
              <option value="browser">browser</option>
              <option value="sandbox">sandbox</option>
              <option value="anthropic">anthropic</option>
            </select>
            <select
              value={selectedModel}
              onChange={(e) => setSelectedModel(e.target.value)}
              aria-label="使用モデル"
              data-testid="task-model-select"
            >
              <option value="">プロファイル既定モデル</option>
              {models.map((m) => (
                <option key={m.model} value={m.model} disabled={!m.selectable}>
                  {m.model} [{m.status}
                  {m.capabilities?.tools ? ", tools" : ""}
                  {!m.selectable ? `: ${m.reason}` : ""}]
                </option>
              ))}
            </select>
          </div>
          {models.length > 0 && !modelsGatewayConnected && (
            <div className="muted">Model Gateway 未接続のためプロファイル既定のみ使用します。</div>
          )}

          <details className="composer-options">
            <summary>制約・期限・ファイル添付（任意）</summary>
            <div className="stack-form" style={{ marginTop: 8 }}>
              <label className="field">
                <span>期限 (Deadline UTC 変換)</span>
                <input
                  type="datetime-local"
                  value={deadlineLocal}
                  onChange={(e) => setDeadlineLocal(e.target.value)}
                  aria-label="Task期限"
                />
              </label>
              <label className="field">
                <span>制約・タイムゾーン・予算メモ</span>
                <input
                  type="text"
                  value={constraintsNote}
                  onChange={(e) => setConstraintsNote(e.target.value)}
                  placeholder="例: Asia/Tokyo、一次ソースURL必須、予算上限内"
                  aria-label="制約条件"
                  maxLength={500}
                />
              </label>
              {apiFetch && (
                <div className="field">
                  <label htmlFor="composer-attachment-input">検疫付きファイル添付（既存 Artifact Upload）</label>
                  <input
                    id="composer-attachment-input"
                    type="file"
                    disabled={!authenticated || busy || uploadBusy}
                    onChange={(e) => {
                      const f = e.target.files?.[0] ?? null;
                      void handleAttachFile(f);
                      e.target.value = "";
                    }}
                  />
                  {uploadBusy && <span className="muted">検疫アップロード中...</span>}
                  {uploadError && (
                    <span className="text-danger" role="alert">
                      添付失敗: {uploadError}
                    </span>
                  )}
                  {attachments.length > 0 && (
                    <ul className="compact-list">
                      {attachments.map((att) => (
                        <li key={att.artifactId} className="row-between">
                          <span>
                            {att.displayName} ({att.format}, {att.byteLength}B) [{att.artifactId.slice(0, 8)}]
                          </span>
                          <button
                            type="button"
                            className="btn-inline"
                            onClick={() =>
                              setAttachments((prev) => prev.filter((x) => x.artifactId !== att.artifactId))
                            }
                          >
                            外す
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          </details>

          <button
            type="submit"
            disabled={!authenticated || busy || uploadBusy || pendingSubmit?.phase === "submitting" || !goal.trim()}
          >
            {pendingSubmit?.phase === "submitting" ? "送信中..." : "Task 送信"}
          </button>

          {pendingSubmit && (pendingSubmit.phase === "unknown_ack" || pendingSubmit.phase === "retryable_error") && (
            <div className="banner banner-error" role="alert" data-testid="task-submit-recovery">
              <div>
                <strong>
                  {pendingSubmit.phase === "unknown_ack"
                    ? "送信結果が未確定です（重複防止のため同じ Idempotency-Key を保持中）"
                    : `一時拒否 (${pendingSubmit.message ?? "RETRYABLE"})${
                        pendingSubmit.retryAfterSeconds ? ` · ${pendingSubmit.retryAfterSeconds}秒後再試行` : ""
                      }`}
                </strong>
              </div>
              <div className="btn-row">
                <button
                  type="button"
                  disabled={!authenticated || busy}
                  onClick={() => void executeSubmit(pendingSubmit.key)}
                  data-testid="retry-same-idempotency-btn"
                >
                  同じキーで再送確認
                </button>
                {onSearchTasks && (
                  <button
                    type="button"
                    className="secondary-btn"
                    onClick={() => onSearchTasks(localSearch, localStateFilter, 0)}
                  >
                    一覧を再照合
                  </button>
                )}
              </div>
            </div>
          )}
        </form>

        <div className="row-between" style={{ marginTop: 18 }}>
          <h3 style={{ margin: 0 }}>
            Task 一覧 ({typeof taskTotal === "number" ? `${tasks.length}/${taskTotal}` : tasks.length})
          </h3>
        </div>
        <form
          className="inline-form"
          onSubmit={(e) => {
            e.preventDefault();
            onSearchTasks?.(localSearch, localStateFilter, 0);
          }}
        >
          <input
            type="search"
            value={localSearch}
            onChange={(e) => setLocalSearch(e.target.value)}
            placeholder="目標や Task ID で検索..."
            aria-label="Task検索"
            data-testid="task-search-input"
          />
          <select
            value={localStateFilter}
            onChange={(e) => {
              const nextState = e.target.value;
              setLocalStateFilter(nextState);
              onSearchTasks?.(localSearch, nextState, 0);
            }}
            aria-label="状態フィルタ"
            data-testid="task-state-filter"
          >
            <option value="">すべての状態</option>
            <option value="QUEUED">QUEUED</option>
            <option value="RUNNING">RUNNING</option>
            <option value="WAITING_INPUT">WAITING_INPUT</option>
            <option value="PAUSED">PAUSED</option>
            <option value="SUCCEEDED">SUCCEEDED</option>
            <option value="PARTIAL">PARTIAL</option>
            <option value="FAILED">FAILED</option>
            <option value="CANCELLED">CANCELLED</option>
          </select>
          {onSearchTasks && (
            <button type="submit" className="secondary-btn" disabled={!authenticated || busy}>
              検索
            </button>
          )}
        </form>

        {filteredTasks.length === 0 ? (
          <p className="muted" data-testid="task-list-empty">
            {authenticated ? "条件に一致する Task はありません。" : "サインインすると Task 一覧が表示されます。"}
          </p>
        ) : (
          <ul className="compact-list">
            {filteredTasks.map((t) => (
              <li key={t.id}>
                <button
                  type="button"
                  className={selectedTaskId === t.id ? "chip chip-active" : "chip"}
                  onClick={() => onSelectTask(t.id)}
                  data-testid={`task-item-${t.id}`}
                >
                  <div>
                    <strong>[{t.state}]</strong> {t.goalSummary ? t.goalSummary : `Task ${t.id.slice(0, 8)}`}
                  </div>
                  <div className="meta-row">
                    <span>{t.profile}</span>
                    <span>{t.id.slice(0, 8)}</span>
                    <span>更新: {new Date(t.updatedAt).toLocaleString()}</span>
                  </div>
                </button>
              </li>
            ))}
          </ul>
        )}

        {onSearchTasks && (taskPageOffset > 0 || taskHasMore) && (
          <div className="btn-row" data-testid="task-pagination">
            <button
              type="button"
              className="secondary-btn"
              disabled={!authenticated || busy || taskPageOffset <= 0}
              onClick={() => onSearchTasks(localSearch, localStateFilter, Math.max(0, taskPageOffset - 25))}
            >
              前へ
            </button>
            <button
              type="button"
              className="secondary-btn"
              disabled={!authenticated || busy || !taskHasMore}
              onClick={() => onSearchTasks(localSearch, localStateFilter, taskPageOffset + 25)}
            >
              次へ
            </button>
          </div>
        )}
      </div>

      <div className="panel">
        <div className="row-between">
          <h2 style={{ margin: 0 }}>スレッド・Run 詳細・承認・Steer</h2>
          {detailMatchesSelected && onRefreshTask && (
            <button type="button" className="secondary-btn" disabled={busy} onClick={onRefreshTask}>
              最新状態を同期
            </button>
          )}
        </div>
        {!detailMatchesSelected || !taskDetail ? (
          <p className="muted">
            {selectedTaskId ? "タスク詳細を読み込み中です..." : "左の一覧からタスクを選択してください。"}
          </p>
        ) : (
          <div className="detail-stack" data-testid="task-detail-panel">
            <div className="row-between">
              <p style={{ margin: 0 }}>
                <strong>Task:</strong> {taskDetail.id} / <strong>State:</strong>{" "}
                <span className={taskStateLabel(taskDetail.state).badgeClass}>
                  {taskDetail.state}
                </span>{" "}
                (goalRev {taskDetail.goalRevision})
              </p>
              <span className="muted">{taskStateLabel(taskDetail.state).text}</span>
            </div>
            <p style={{ margin: 0 }}>
              <strong>Run:</strong> {taskDetail.run.id ?? "-"} / {taskDetail.run.state ?? "-"} (leaseEpoch{" "}
              {taskDetail.run.leaseEpoch}, HEAD {taskDetail.run.headRevision}
              {taskDetail.run.allowedModels?.length
                ? `, models: ${taskDetail.run.allowedModels.join(", ")}`
                : ""}
              )
            </p>
            {(taskDetail.deadlineAt || taskDetail.budget) && (
              <div className="meta-row">
                {taskDetail.deadlineAt && <span>期限: {new Date(taskDetail.deadlineAt).toLocaleString()}</span>}
                {taskDetail.budget?.tokenBudget != null && (
                  <span>
                    Token予算: {taskDetail.budget.tokensUsed ?? 0} / {taskDetail.budget.tokenBudget}
                  </span>
                )}
                {taskDetail.budget?.maxModelCalls != null && (
                  <span>
                    呼出上限: {taskDetail.budget.modelCalls ?? 0} / {taskDetail.budget.maxModelCalls}
                  </span>
                )}
              </div>
            )}

            {taskDetail.usage && (
              <div className="meta-row" data-testid="task-usage-summary">
                <span>
                  Usage: in={taskDetail.usage.totalInputTokens} / out={taskDetail.usage.totalOutputTokens}
                </span>
                <span>
                  Cost:{" "}
                  {taskDetail.usage.estimatedCostMicroUsd !== null
                    ? `$${(taskDetail.usage.estimatedCostMicroUsd / 1_000_000).toFixed(6)} (${taskDetail.usage.currency})`
                    : "未設定/不明"}
                </span>
                <span>
                  Quality: M={taskDetail.usage.qualityCounts.MEASURED} E={taskDetail.usage.qualityCounts.ESTIMATED} U=
                  {taskDetail.usage.qualityCounts.UNKNOWN}
                </span>
              </div>
            )}

            {taskDetail.goalRevisions && taskDetail.goalRevisions.length > 0 && (
              <div className="thread-goals" data-testid="task-goal-thread">
                <h3>送信済み Goal / Steer 履歴</h3>
                <ul className="compact-list">
                  {taskDetail.goalRevisions.map((gr) => (
                    <li key={gr.revision} className="card-subtle">
                      <div className="meta-row">
                        <strong>Rev {gr.revision}</strong>
                        <span>{new Date(gr.createdAt).toLocaleString()}</span>
                      </div>
                      <div style={{ whiteSpace: "pre-wrap", marginTop: 4 }}>{gr.goalText}</div>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {!taskTerminal && streamPreviewText && (
              <div className="preview-box" data-testid="task-provisional-stream">
                <div className="meta-row" style={{ marginBottom: 6 }}>
                  <span className="badge badge-info">暫定ストリーム出力（未確定）</span>
                </div>
                <SafeMarkdown text={streamPreviewText} />
              </div>
            )}

            {taskDetail.state === "PARTIAL" && (
              <div className="banner" role="status" data-testid="task-partial-banner">
                一部完了 (PARTIAL): 一部の項目は未検証・未確定のまま返却されています。
              </div>
            )}

            {taskDetail.run.result && (
              <div className="result-box">
                <strong>Result:</strong>
                <SafeMarkdown text={taskDetail.run.result} testId="task-result-markdown" />
              </div>
            )}
            {taskDetail.run.errorCode && (
              <div className="banner banner-error" role="alert">
                Error: {taskDetail.run.errorCode}
              </div>
            )}

            <div className="btn-row">
              <button
                type="button"
                disabled={busy || taskTerminal || taskPaused}
                onClick={() => void onControlTask("pause")}
              >
                Pause
              </button>
              <button
                type="button"
                disabled={busy || taskTerminal || !taskPaused}
                onClick={() => void onControlTask("resume")}
              >
                Resume
              </button>
              <button
                type="button"
                className="danger-btn"
                disabled={busy || taskTerminal}
                onClick={() => void onControlTask("cancel")}
              >
                Cancel
              </button>
            </div>
            <form onSubmit={(e) => void submitSteer(e)} className="inline-form">
              <input
                type="text"
                value={steerGoal}
                onChange={(e) => setSteerGoal(e.target.value)}
                placeholder="Steer 新しい目標"
                aria-label="Steer目標"
                disabled={busy || taskTerminal}
              />
              <button type="submit" disabled={busy || taskTerminal || !steerGoal.trim()}>
                Steer 送信
              </button>
            </form>

            {hasUnknownEffect && (
              <div className="banner banner-error" role="alert" data-testid="unknown-effect-warning">
                結果未確定（UNKNOWN）の外部作用が存在します。二重送信を防ぐため自動再実行は抑止されています。相手先を確認してリコンサイルしてください。
              </div>
            )}

            <ApprovalPanel approvals={taskDetail.approvals} disabled={busy} onDecide={onDecideApproval} />

            <h3>効果台帳 / Intents ({taskDetail.effects.length})</h3>
            {taskDetail.effects.length === 0 ? (
              <p className="muted">記録された Tool Intent はありません。</p>
            ) : (
              <ul className="compact-list">
                {taskDetail.effects.map((e, i) => (
                  <li key={e.id ?? `${e.tool}-${i}`}>
                    {e.tool}: <strong>{e.status}</strong>
                    {e.riskClass ? ` (${e.riskClass})` : ""}
                  </li>
                ))}
              </ul>
            )}

            {evidenceItems.length > 0 && (
              <div data-testid="task-evidence-list">
                <h3>根拠 URL・取得時刻</h3>
                <ul className="compact-list">
                  {evidenceItems.map((ev) => (
                    <li key={ev.url} className="card-subtle">
                      <a href={ev.url} target="_blank" rel="noopener noreferrer nofollow" className="safe-md-link">
                        {ev.url}
                      </a>
                      <div className="meta-row">
                        <span>取得時刻: {ev.observedAt ? new Date(ev.observedAt).toLocaleString() : "不明"}</span>
                        <span>
                          検証:{" "}
                          {ev.verified === true
                            ? "verified"
                            : ev.verified === false
                              ? "unverified"
                              : "unknown"}
                        </span>
                      </div>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {artifactRefs.length > 0 && (
              <div data-testid="task-artifact-links">
                <h3>関連 Artifact（認証付きダウンロード）</h3>
                <div className="btn-row">
                  {artifactRefs.map((aid) => (
                    <button
                      key={aid}
                      type="button"
                      className="secondary-btn"
                      onClick={() => void downloadReferencedArtifact(aid)}
                    >
                      Artifact {aid.slice(0, 8)} ダウンロード
                    </button>
                  ))}
                </div>
              </div>
            )}

            {hasBrowserForTask && (
              <Suspense fallback={<p className="muted">Browser 観測パネルを読み込み中...</p>}>
                <BrowserLiveObservationPanel
                  authenticated={authenticated}
                  taskId={taskDetail.id}
                  sessions={browserSessions}
                  apiFetch={apiFetch}
                  onOpenTakeover={onOpenTakeover}
                />
              </Suspense>
            )}

            {timelineEvents.length > 0 && (
              <details>
                <summary>進行ステップ・Tool タイムライン ({timelineEvents.length} 件)</summary>
                <ul className="compact-list" style={{ marginTop: 8 }}>
                  {timelineEvents.map((item) => (
                    <li key={`${item.offset}-${item.kind}`} className="card-subtle">
                      <div className="row-between">
                        <strong>
                          #{item.offset} {item.kind}
                        </strong>
                        {item.occurredAt && (
                          <span className="muted">{new Date(item.occurredAt).toLocaleTimeString()}</span>
                        )}
                      </div>
                      <div className="muted">{item.summary}</div>
                    </li>
                  ))}
                </ul>
              </details>
            )}

            <div className="row-between">
              <h3 style={{ margin: 0 }}>
                SSE ドメインイベント{" "}
                <span className="badge badge-info" data-testid="sse-connection-badge">
                  {sseStatus}
                </span>
              </h3>
              <div className="btn-row" style={{ margin: 0 }}>
                {onToggleSsePause && (
                  <button type="button" className="btn-inline" onClick={onToggleSsePause}>
                    {ssePaused ? "Stream 再開" : "Stream 停止"}
                  </button>
                )}
                {onReconnectSse && (
                  <button type="button" className="btn-inline" onClick={onReconnectSse}>
                    再接続
                  </button>
                )}
              </div>
            </div>
            {sseTruncatedCount > 0 && (
              <div className="muted">古いイベント {sseTruncatedCount} 件は DOM 保護のため省略しています。</div>
            )}
            <pre className="event-log" data-testid="task-sse-log">
              {eventsText || "(イベントなし)"}
            </pre>
          </div>
        )}
      </div>
    </div>
  );
}
