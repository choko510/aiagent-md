import { FormEvent, useState } from "react";
import type {
  EventDispatchReceiptItem,
  EventIngressReceiptItem,
  EventQueueStats,
  EventSubscriptionItem,
  EventWorkerHealth,
} from "../api/client";

const WORKER_STATUS_LABELS: Record<string, string> = {
  running: "稼働中 (running)",
  manual_only: "手動ディスパッチのみ (manual_only)",
  stopped: "停止中 (stopped)",
  degraded: "縮退・エラーあり (degraded)",
};

type Props = {
  authenticated: boolean;
  busy: boolean;
  enabled: boolean;
  disabledReason: string | null;
  dispatchMode?: string;
  workerHealth?: EventWorkerHealth | null;
  stats?: EventQueueStats | null;
  selectedSubStats?: EventQueueStats | null;
  subscriptions: EventSubscriptionItem[];
  selectedSubId: string | null;
  ingressReceipts: EventIngressReceiptItem[];
  dispatchReceipts: EventDispatchReceiptItem[];
  lastIssuedSecret: string | null;
  lastDryRunResult: string | null;
  onSelectSub: (subscriptionId: string) => void;
  onCreateSub: (payload: {
    provider: "github" | "webhook" | "x" | "gmail";
    providerStableIdentity: string;
    goalTemplate: string;
    eventTypes: string[];
  }) => Promise<boolean>;
  onActionSub: (subscriptionId: string, action: "enable" | "pause" | "resume" | "delete" | "rotate") => Promise<boolean>;
  onDryRunSub: (subscriptionId: string, eventType: string, payloadJson: string) => Promise<boolean>;
  onDispatchPendingSub?: (subscriptionId: string) => Promise<boolean>;
};

export default function EventSubscriptionsPanel({
  authenticated,
  busy,
  enabled,
  disabledReason,
  dispatchMode,
  workerHealth,
  stats,
  selectedSubStats,
  subscriptions,
  selectedSubId,
  ingressReceipts,
  dispatchReceipts,
  lastIssuedSecret,
  lastDryRunResult,
  onSelectSub,
  onCreateSub,
  onActionSub,
  onDryRunSub,
  onDispatchPendingSub,
}: Props) {
  const [provider, setProvider] = useState<"github" | "webhook" | "x" | "gmail">("github");
  const [identity, setIdentity] = useState("octo/repo");
  const [goalTemplate, setGoalTemplate] = useState("新しい外部イベントを要約し、関連調査を行う");
  const [eventTypesText, setEventTypesText] = useState("push,release");
  const [dryRunPayload, setDryRunPayload] = useState(
    '{"ref":"refs/heads/main","repository":{"full_name":"octo/repo"},"head_commit":{"message":"release prep"}}',
  );
  const [dryRunEventType, setDryRunEventType] = useState("push");

  const selectedSub = subscriptions.find((s) => s.subscriptionId === selectedSubId) ?? null;
  const effectiveStatus = workerHealth?.status ?? "stopped";
  const effectiveStats = stats ?? {
    pendingCount: workerHealth?.pendingCount ?? 0,
    retryCount: workerHealth?.retryCount ?? 0,
    deadLetterCount: workerHealth?.deadLetterCount ?? 0,
    duplicateCount: workerHealth?.duplicateCount ?? 0,
    lagSeconds: workerHealth?.lagSeconds ?? 0,
  };

  async function handleCreate(e: FormEvent) {
    e.preventDefault();
    if (!identity.trim() || !goalTemplate.trim()) return;
    const eventTypes = eventTypesText
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    await onCreateSub({
      provider,
      providerStableIdentity: identity.trim(),
      goalTemplate: goalTemplate.trim(),
      eventTypes,
    });
  }

  return (
    <div className="console-grid" data-testid="event-subscriptions-panel">
      <div className="panel">
        <h2>Event-driven Subscriptions (AI-08)</h2>
        <div className="preview-box" data-testid="event-worker-health">
          <div>
            <strong>Worker 状態:</strong>{" "}
            <span className={effectiveStatus === "running" ? "badge badge-ok" : effectiveStatus === "degraded" ? "badge badge-warn" : "badge badge-info"}>
              {WORKER_STATUS_LABELS[effectiveStatus] ?? effectiveStatus}
            </span>
            {dispatchMode ? ` · mode=${dispatchMode}` : ""}
            {workerHealth?.workerId && workerHealth.workerId !== "none" ? ` · worker=${workerHealth.workerId}` : ""}
          </div>
          <div className="muted">
            lag={effectiveStats.lagSeconds}s · pending={effectiveStats.pendingCount} · retry={effectiveStats.retryCount} ·{" "}
            DLQ={effectiveStats.deadLetterCount} · duplicate={effectiveStats.duplicateCount}
            {workerHealth ? ` · processed=${workerHealth.processedCount} · errors=${workerHealth.errorCount}` : ""}
          </div>
          <div className="muted">
            最終ポーリング: {workerHealth?.lastPollAt ?? "未実行"} · 最終エラー:{" "}
            {workerHealth?.lastError ?? "なし"}
          </div>
        </div>
        {!enabled && (
          <p className="muted" role="status">
            Event Ingestion は既定 OFF です ({disabledReason ?? "EVENT_INGESTION_DISABLED"})。有効化には{" "}
            <code>AIAGENT_EVENT_INGESTION_ENABLED=1</code> が必要です。
          </p>
        )}
        <form onSubmit={(e) => void handleCreate(e)} className="stack-form">
          <label>
            Provider
            <select
              value={provider}
              onChange={(e) => setProvider(e.target.value as typeof provider)}
              aria-label="イベントプロバイダ"
            >
              <option value="github">github (signed_webhook)</option>
              <option value="webhook">webhook (signed_webhook)</option>
              <option value="x">x (stable numeric user_id)</option>
              <option value="gmail">gmail (connector_poll)</option>
            </select>
          </label>
          <label>
            Provider Stable Identity
            <input
              type="text"
              value={identity}
              onChange={(e) => setIdentity(e.target.value)}
              placeholder="例: owner/repo または 数値ID"
            />
          </label>
          <label>
            Event Types (カンマ区切り)
            <input
              type="text"
              value={eventTypesText}
              onChange={(e) => setEventTypesText(e.target.value)}
              placeholder="push,release"
            />
          </label>
          <label>
            Goal Template（外部ペイロードは非信頼データとして分離）
            <input
              type="text"
              value={goalTemplate}
              onChange={(e) => setGoalTemplate(e.target.value)}
              placeholder="起動するTaskの目標テンプレート"
            />
          </label>
          <button type="submit" disabled={!authenticated || !enabled || busy}>
            購読作成（初期状態 disabled）
          </button>
        </form>

        {lastIssuedSecret && (
          <div className="notice" role="status">
            <strong>署名シークレット（今回のみ表示・再表示不可）:</strong> <code>{lastIssuedSecret}</code>
          </div>
        )}

        <h3>購読一覧 ({subscriptions.length})</h3>
        <ul className="compact-list">
          {subscriptions.map((sub) => (
            <li key={sub.subscriptionId}>
              <button
                type="button"
                className={selectedSubId === sub.subscriptionId ? "chip chip-active" : "chip"}
                onClick={() => onSelectSub(sub.subscriptionId)}
              >
                <div>
                  <strong>[{sub.status}]</strong> {sub.provider}:{sub.providerStableIdentity} (rev {sub.revision})
                </div>
                <div className="meta-row">
                  <span>ref: {sub.subscriptionRef.slice(0, 12)}...</span>
                  <span>{sub.lastErrorCode ? `err: ${sub.lastErrorCode}` : "ok"}</span>
                </div>
              </button>
            </li>
          ))}
        </ul>
      </div>

      <div className="panel">
        <h2>購読制御・Dry-Run・配信履歴</h2>
        {!selectedSubId ? (
          <p className="muted">左の一覧から購読を選択してください。</p>
        ) : (
          <div className="detail-stack">
            {selectedSub && (
              <div className="preview-box" data-testid="event-sub-detail">
                <div>
                  <strong>[{selectedSub.status}]</strong> {selectedSub.provider}:{selectedSub.providerStableIdentity} (rev{" "}
                  {selectedSub.revision} / gen {selectedSub.generation} / eligibility={selectedSub.eligibilityState})
                </div>
                <div className="muted">
                  最終受信: {selectedSub.lastDeliveryAt ?? "-"} · 最終ディスパッチ: {selectedSub.lastDispatchAt ?? "-"} ·{" "}
                  エラー: {selectedSub.lastErrorCode ?? "なし"}
                </div>
                {selectedSubStats && (
                  <div className="muted">
                    購読キュー: lag={selectedSubStats.lagSeconds}s · pending={selectedSubStats.pendingCount} ·{" "}
                    retry={selectedSubStats.retryCount} · DLQ={selectedSubStats.deadLetterCount} ·{" "}
                    duplicate={selectedSubStats.duplicateCount}
                  </div>
                )}
              </div>
            )}
            <div className="button-row">
              <button
                type="button"
                disabled={!enabled || busy || selectedSub?.status === "revoked" || selectedSub?.status === "enabled"}
                onClick={() => void onActionSub(selectedSubId, "enable")}
              >
                有効化 (enable)
              </button>
              <button
                type="button"
                disabled={!enabled || busy || selectedSub?.status === "revoked" || selectedSub?.status === "paused"}
                onClick={() => void onActionSub(selectedSubId, "pause")}
              >
                停止 (pause)
              </button>
              <button
                type="button"
                disabled={!enabled || busy || selectedSub?.status === "revoked" || selectedSub?.status !== "paused"}
                onClick={() => void onActionSub(selectedSubId, "resume")}
              >
                再開 (resume)
              </button>
              <button
                type="button"
                disabled={!enabled || busy || selectedSub?.status === "revoked"}
                onClick={() => void onActionSub(selectedSubId, "rotate")}
              >
                署名鍵ローテート
              </button>
              <button
                type="button"
                className="danger-btn"
                disabled={!enabled || busy || selectedSub?.status === "revoked"}
                onClick={() => void onActionSub(selectedSubId, "delete")}
              >
                失効 (revoke)
              </button>
              {onDispatchPendingSub && (
                <button
                  type="button"
                  className="secondary-btn"
                  disabled={!enabled || busy || selectedSub?.status !== "enabled"}
                  onClick={() => void onDispatchPendingSub(selectedSubId)}
                >
                  保留イベント手動ディスパッチ
                </button>
              )}
            </div>

            <h3>Dry-Run 評価（Task 未起動）</h3>
            <div className="stack-form">
              <input
                type="text"
                value={dryRunEventType}
                onChange={(e) => setDryRunEventType(e.target.value)}
                aria-label="Dry-Run eventType"
              />
              <textarea
                rows={3}
                value={dryRunPayload}
                onChange={(e) => setDryRunPayload(e.target.value)}
                aria-label="Dry-Run payload JSON"
              />
              <button
                type="button"
                disabled={!enabled || busy}
                onClick={() => void onDryRunSub(selectedSubId, dryRunEventType, dryRunPayload)}
              >
                Dry-Run 実行
              </button>
            </div>
            {lastDryRunResult && <pre className="log-box">{lastDryRunResult}</pre>}

            <h3>Ingress Receipts ({ingressReceipts.length})</h3>
            <ul className="compact-list">
              {ingressReceipts.map((r) => (
                <li key={r.receiptId}>
                  [{r.state}] {r.deliveryId} (attempts {r.attempts}/{r.maxAttempts})
                  {r.lastErrorCode ? ` — ${r.lastErrorCode}` : ""}
                </li>
              ))}
            </ul>

            <h3>Dispatch Receipts ({dispatchReceipts.length})</h3>
            <ul className="compact-list">
              {dispatchReceipts.map((d) => (
                <li key={d.dispatchId}>
                  [{d.decision}] {d.reasonCode} {d.taskId ? `task=${d.taskId.slice(0, 8)}` : ""}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </div>
  );
}
