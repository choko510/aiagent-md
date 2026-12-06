import { useCallback, useEffect, useRef, useState } from "react";
import { ApiClientError, type ApiClient } from "../api/client";
import { controlTask, controlWatch, fetchFullTask, getActivity } from "./api";
import type {
  ApprovalDialogTarget,
  UiActivityBadgeCounts,
  UiActivityFilter,
  UiActivityItem,
} from "./contracts";

export type ActivityCenterProps = {
  open: boolean;
  authenticated: boolean;
  apiFetch: ApiClient;
  refreshSeq?: number;
  onClose: () => void;
  onBadgeCountsChange: (counts: UiActivityBadgeCounts) => void;
  onJumpToOrigin: (item: UiActivityItem) => void;
  onOpenApproval: (target: ApprovalDialogTarget) => void;
};

const FILTERS: Array<{ id: UiActivityFilter; label: string }> = [
  { id: "all", label: "すべて" },
  { id: "running", label: "実行中" },
  { id: "watch", label: "定期監視 (Watch)" },
  { id: "approval", label: "承認待ち" },
  { id: "completed", label: "完了" },
];

const ACTIVE_RUN_STATUSES = new Set([
  "QUEUED",
  "CREATED",
  "CLAIMED",
  "RUNNING",
  "WAITING_APPROVAL",
  "WAITING_INPUT",
  "PAUSED",
  "WAITING_RECONCILIATION",
  "CANCELLING",
]);

function kindLabel(kind: UiActivityItem["kind"]): string {
  if (kind === "watch") return "定期監視 (Watch)";
  if (kind === "approval") return "承認待ち (Approval)";
  return "実行 (Run)";
}

function statusBadgeClass(item: UiActivityItem): string {
  const st = item.status.toUpperCase();
  const isReconcileOrUnknown =
    st === "WAITING_RECONCILIATION" ||
    st === "UNKNOWN" ||
    Boolean(item.reconciliationRequired) ||
    (item.unknownEffectCount ?? 0) > 0;

  if (isReconcileOrUnknown || st === "FAILED" || st === "EXPIRED" || st === "REJECTED" || item.timedOut) {
    return "v8-ir-badge v8-ir-badge-danger";
  }
  if (item.stale || item.staleGoal || item.expired || st === "WAITING_APPROVAL" || st === "PENDING" || st === "PAUSED") {
    return "v8-ir-badge v8-ir-badge-warning";
  }
  // Never style UNKNOWN / WAITING_RECONCILIATION / stale / timedOut as green/success
  if (
    item.kind === "run" &&
    st === "SUCCEEDED" &&
    !item.reconciliationRequired &&
    !item.stale &&
    !item.timedOut &&
    (item.unknownEffectCount ?? 0) === 0
  ) {
    return "v8-ir-badge v8-ir-badge-success";
  }
  if (item.kind === "watch" && item.active && item.lifecycleState !== "retired") {
    return "v8-ir-badge v8-ir-badge-info";
  }
  return "v8-ir-badge v8-ir-badge-info";
}

export default function ActivityCenter({
  open,
  authenticated,
  apiFetch,
  refreshSeq = 0,
  onClose,
  onBadgeCountsChange,
  onJumpToOrigin,
  onOpenApproval,
}: ActivityCenterProps) {
  const [filter, setFilter] = useState<UiActivityFilter>("all");
  const [items, setItems] = useState<UiActivityItem[]>([]);
  const [counts, setCounts] = useState<UiActivityBadgeCounts>({
    pendingApprovals: 0,
    runningRuns: 0,
    activeWatches: 0,
  });
  const [loading, setLoading] = useState(false);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const epochRef = useRef(0);

  const loadActivity = useCallback(
    async (targetFilter: UiActivityFilter) => {
      if (!authenticated) {
        setItems([]);
        return;
      }
      const myEpoch = epochRef.current + 1;
      epochRef.current = myEpoch;
      setLoading(true);
      setErrorMsg(null);
      try {
        const res = await getActivity(apiFetch, targetFilter, 100);
        if (epochRef.current !== myEpoch) return;
        setItems(res.items ?? []);
        setCounts(res.badgeCounts);
        onBadgeCountsChange(res.badgeCounts);
      } catch (err) {
        if (epochRef.current !== myEpoch) return;
        setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      } finally {
        if (epochRef.current === myEpoch) {
          setLoading(false);
        }
      }
    },
    [apiFetch, authenticated, onBadgeCountsChange],
  );

  useEffect(() => {
    if (!authenticated) {
      epochRef.current += 1;
      setItems([]);
      setErrorMsg(null);
      setLoading(false);
      return;
    }
    if (open) {
      void loadActivity(filter);
    }
  }, [open, authenticated, filter, refreshSeq, loadActivity]);

  if (!open) {
    return null;
  }

  const handleTaskAction = async (item: UiActivityItem, action: "pause" | "resume" | "cancel") => {
    if (!item.taskId || actionBusyId) return;
    setActionBusyId(item.id);
    setErrorMsg(null);
    try {
      await controlTask(apiFetch, item.taskId, action);
      await loadActivity(filter);
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusyId(null);
    }
  };

  const handleWatchAction = async (item: UiActivityItem, action: "pause" | "resume" | "retire") => {
    const wid = item.watchId ?? item.id;
    if (!wid || actionBusyId) return;
    setActionBusyId(item.id);
    setErrorMsg(null);
    try {
      await controlWatch(apiFetch, wid, action);
      await loadActivity(filter);
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusyId(null);
    }
  };

  const handleOpenApprovalDialog = async (item: UiActivityItem) => {
    if (!item.taskId || actionBusyId) return;
    setActionBusyId(item.id);
    setErrorMsg(null);
    try {
      const task = await fetchFullTask(apiFetch, item.taskId);
      const matched =
        task.approvals.find((a) => a.id === item.id) ??
        task.approvals.find((a) => a.decision === "PENDING") ??
        task.approvals[0];
      if (!matched) {
        setErrorMsg("AUTHORITATIVE_APPROVAL_NOT_FOUND: /v1/tasks/{taskId} に該当の承認レコードがありません。");
        return;
      }
      onOpenApproval({
        taskId: item.taskId,
        approval: matched,
        originTitle: task.goalText ?? item.title,
      });
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setActionBusyId(null);
    }
  };

  return (
    <section
      className="v8-activity-overlay"
      role="region"
      aria-label="アクティビティセンター"
      data-testid="activity-center"
    >
      <div className="v8-activity-header">
        <div>
          <h2 className="v8-activity-title">アクティビティセンター</h2>
          <p className="v8-muted">
            実行 (Run): {counts.runningRuns} / 承認待ち: {counts.pendingApprovals} / 定期監視 (Watch):{" "}
            {counts.activeWatches}
          </p>
        </div>
        <div className="v8-activity-header-actions">
          <button
            type="button"
            className="v8-pill-btn"
            data-testid="activity-refresh-btn"
            disabled={loading || !authenticated}
            onClick={() => void loadActivity(filter)}
          >
            {loading ? "更新中..." : "再読込"}
          </button>
          <button
            type="button"
            className="v8-icon-btn"
            aria-label="アクティビティセンターを閉じる"
            data-testid="activity-close-btn"
            onClick={onClose}
          >
            ✕
          </button>
        </div>
      </div>

      <div className="v8-filter-row" role="tablist" aria-label="アクティビティフィルタ">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            role="tab"
            aria-selected={filter === f.id}
            className={`v8-pill-btn ${filter === f.id ? "on" : ""}`}
            data-testid={`activity-filter-${f.id}`}
            onClick={() => setFilter(f.id)}
          >
            {f.label}
          </button>
        ))}
      </div>

      {!authenticated && (
        <div className="v8-panel-banner v8-panel-banner-warn" role="status">
          アクティビティを参照するには認証が必要です。
        </div>
      )}

      {errorMsg && (
        <div className="v8-panel-banner v8-panel-banner-danger" role="alert" data-testid="activity-error-banner">
          エラー: {errorMsg}
        </div>
      )}

      <div className="v8-activity-list" data-testid="activity-items-list">
        {authenticated && !loading && items.length === 0 && (
          <div className="v8-side-card" data-testid="activity-empty">
            <span className="v8-muted">該当するアクティビティはありません。</span>
          </div>
        )}

        {items.map((item) => {
          const isBusy = actionBusyId === item.id;
          const hasOrigin = Boolean(item.chatId || (item.spaceId && item.channelId));
          const isReconcile =
            item.status === "WAITING_RECONCILIATION" ||
            item.status === "UNKNOWN" ||
            Boolean(item.reconciliationRequired) ||
            (item.unknownEffectCount ?? 0) > 0;
          const isActiveRun = item.kind === "run" && (ACTIVE_RUN_STATUSES.has(item.status) || isReconcile);
          const canOpenApproval =
            (item.kind === "approval" || item.status === "WAITING_APPROVAL") && Boolean(item.taskId);

          return (
            <article
              key={`${item.kind}-${item.id}`}
              className={`v8-activity-card ${isReconcile || item.stale || item.timedOut ? "is-attention" : ""}`}
              data-testid={`activity-item-${item.id}`}
              data-activity-kind={item.kind}
              data-activity-status={item.status}
            >
              <div className="v8-side-card-head">
                <div className="v8-activity-kind-row">
                  <span
                    className={`v8-activity-kind-pill kind-${item.kind}`}
                    data-testid={`activity-kind-${item.id}`}
                  >
                    {kindLabel(item.kind)}
                  </span>
                  <strong>{item.title}</strong>
                </div>
                <span className={statusBadgeClass(item)} data-testid={`activity-status-${item.id}`}>
                  {item.status}
                </span>
              </div>

              <div className="v8-approval-meta">
                {item.taskId && <span>task: {item.taskId.slice(0, 8)}</span>}
                {item.toolKey && <span>tool: {item.toolKey}</span>}
                {item.profile && <span>profile: {item.profile}</span>}
                {item.kind === "watch" && (
                  <>
                    <span>lifecycle: {item.lifecycleState ?? item.status}</span>
                    {item.targetUrl && <span>url: {item.targetUrl}</span>}
                    {item.nextRunUtc && <span>次回: {new Date(item.nextRunUtc).toLocaleString()}</span>}
                    <span>autoDispatch: {item.autoDispatchEnabled ? "ON" : "OFF"}</span>
                  </>
                )}
                {item.expiresAt && <span>期限: {new Date(item.expiresAt).toLocaleString()}</span>}
                <span>更新: {new Date(item.updatedAt).toLocaleString()}</span>
              </div>

              {(isReconcile || item.stale || item.timedOut || item.staleGoal || item.expired || item.errorCode) && (
                <div className="v8-activity-flags" data-testid={`activity-flags-${item.id}`}>
                  {isReconcile && (
                    <span className="v8-ir-badge v8-ir-badge-danger">
                      WAITING_RECONCILIATION / UNKNOWN ({item.unknownEffectCount ?? 0})
                    </span>
                  )}
                  {item.stale && <span className="v8-ir-badge v8-ir-badge-warning">STALE (リース期限切れ)</span>}
                  {item.timedOut && <span className="v8-ir-badge v8-ir-badge-danger">TIMED_OUT (期限超過)</span>}
                  {item.staleGoal && <span className="v8-ir-badge v8-ir-badge-warning">Goal変更済み</span>}
                  {item.expired && <span className="v8-ir-badge v8-ir-badge-danger">期限切れ</span>}
                  {item.errorCode && <span className="v8-ir-badge v8-ir-badge-danger">{item.errorCode}</span>}
                </div>
              )}

              <div className="v8-approval-btns">
                {(hasOrigin || item.taskId) && (
                  <button
                    type="button"
                    className="v8-pill-btn"
                    data-testid={`activity-jump-${item.id}`}
                    onClick={() => onJumpToOrigin(item)}
                  >
                    元へ移動
                  </button>
                )}

                {item.kind === "run" && isActiveRun && item.taskId && (
                  <>
                    {item.status === "PAUSED" ? (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`activity-task-resume-${item.id}`}
                        disabled={isBusy}
                        onClick={() => void handleTaskAction(item, "resume")}
                      >
                        再開
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`activity-task-pause-${item.id}`}
                        disabled={isBusy}
                        onClick={() => void handleTaskAction(item, "pause")}
                      >
                        一時停止
                      </button>
                    )}
                    <button
                      type="button"
                      className="v8-pill-btn v8-btn-danger"
                      data-testid={`activity-task-cancel-${item.id}`}
                      disabled={isBusy}
                      onClick={() => void handleTaskAction(item, "cancel")}
                    >
                      停止
                    </button>
                  </>
                )}

                {item.kind === "watch" && item.lifecycleState !== "retired" && (
                  <>
                    {item.active || item.lifecycleState === "active" ? (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`activity-watch-pause-${item.id}`}
                        disabled={isBusy}
                        onClick={() => void handleWatchAction(item, "pause")}
                      >
                        一時停止
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`activity-watch-resume-${item.id}`}
                        disabled={isBusy}
                        onClick={() => void handleWatchAction(item, "resume")}
                      >
                        再開
                      </button>
                    )}
                    <button
                      type="button"
                      className="v8-pill-btn v8-btn-danger"
                      data-testid={`activity-watch-retire-${item.id}`}
                      disabled={isBusy}
                      onClick={() => void handleWatchAction(item, "retire")}
                    >
                      廃止 (Retire)
                    </button>
                  </>
                )}

                {canOpenApproval && (
                  <button
                    type="button"
                    className="v8-protected-control v8-protected-btn"
                    data-testid={`activity-open-approval-${item.id}`}
                    disabled={isBusy}
                    onClick={() => void handleOpenApprovalDialog(item)}
                  >
                    {isBusy ? "読込中..." : "承認を確認"}
                  </button>
                )}
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}
