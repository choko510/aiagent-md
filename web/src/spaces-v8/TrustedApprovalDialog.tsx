import { useEffect, useRef, useState } from "react";
import { ApiClientError, type ApiClient, type ApprovalRow, type FullTaskView } from "../api/client";
import { decideApproval, fetchFullTask } from "./api";
import type { ApprovalDialogTarget } from "./contracts";

export type TrustedApprovalDialogProps = {
  open: boolean;
  target: ApprovalDialogTarget | null;
  apiFetch: ApiClient;
  onClose: () => void;
  onReconciled?: (task: FullTaskView) => void;
};

type ReconciliationBanner = {
  kind: "error" | "reconciliation" | "unknown" | "success";
  code: string;
  message: string;
};

function riskLabel(riskClass?: string | null): string {
  if (riskClass === "external_irreversible") return "不可逆・外部副作用";
  if (riskClass === "write_reversible") return "変更操作（可逆）";
  if (riskClass === "read") return "読取のみ";
  return riskClass ?? "種別未指定";
}

function isApprovalExpired(a: ApprovalRow): boolean {
  if (a.decision === "EXPIRED" || a.expired) return true;
  if (!a.expiresAt) return false;
  const ms = Date.parse(a.expiresAt);
  return Number.isFinite(ms) && ms <= Date.now();
}

function validNtlintDisclosure(disclosure: Record<string, unknown> | null | undefined): boolean {
  if (!disclosure) return false;
  return (
    typeof disclosure.projectId === "string" &&
    typeof disclosure.repository === "string" &&
    typeof disclosure.commitSha === "string" &&
    typeof disclosure.snapshotId === "string" &&
    typeof disclosure.manifestSha256 === "string" &&
    typeof disclosure.workspaceId === "string" &&
    typeof disclosure.bindingId === "string" &&
    typeof disclosure.workspaceRevision === "string" &&
    typeof disclosure.toolchainSha256 === "string" &&
    typeof disclosure.imageDigest === "string" &&
    typeof disclosure.recipeSha256 === "string" &&
    disclosure.toolVersion === "0.1.1" &&
    Array.isArray(disclosure.paths) &&
    disclosure.paths.length > 0 &&
    disclosure.paths.every((path) => typeof path === "string") &&
    (disclosure.arm === "bare" || disclosure.arm === "file") &&
    disclosure.provider === "typesafe-systemone" &&
    typeof disclosure.sourceBytes === "number" &&
    typeof disclosure.maxInputTokens === "number" &&
    typeof disclosure.maxCostMicroUsd === "number" &&
    typeof disclosure.wallMs === "number"
  );
}

export default function TrustedApprovalDialog({
  open,
  target,
  apiFetch,
  onClose,
  onReconciled,
}: TrustedApprovalDialogProps) {
  const [approval, setApproval] = useState<ApprovalRow | null>(target?.approval ?? null);
  const [reconciledTask, setReconciledTask] = useState<FullTaskView | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [banner, setBanner] = useState<ReconciliationBanner | null>(null);
  const submittingRef = useRef(false);
  const targetIdRef = useRef<string | null>(null);

  useEffect(() => {
    const nextId = target?.approval.id ?? null;
    if (open && target) {
      if (targetIdRef.current !== nextId) {
        targetIdRef.current = nextId;
        setApproval(target.approval);
        setReconciledTask(null);
        setBanner(null);
      } else {
        setApproval((prev) => prev ?? target.approval);
      }
    } else if (!open) {
      targetIdRef.current = null;
      submittingRef.current = false;
      setSubmitting(false);
      setBanner(null);
      setReconciledTask(null);
    }
  }, [open, target]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !submittingRef.current) {
        // Closing dialog NEVER approves.
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open || !target || !approval) {
    return null;
  }

  const expiredNow = isApprovalExpired(approval);
  const isNtlint = approval.tool === "ntlint.scan";
  const disclosure = approval.disclosure ?? null;
  const validNtlint = !isNtlint || validNtlintDisclosure(disclosure);
  const actionDisabledByFlag = approval.actionAvailable === false || (isNtlint && approval.actionAvailable !== true);
  const approveDisabled =
    submitting ||
    expiredNow ||
    actionDisabledByFlag ||
    !validNtlint ||
    approval.decision !== "PENDING";
  const rejectDisabled = submitting || approval.decision !== "PENDING";
  const safeArgs =
    approval.safeArguments && Object.keys(approval.safeArguments).length > 0 ? approval.safeArguments : null;
  const ntlintPaths = disclosure && Array.isArray(disclosure.paths) ? (disclosure.paths as string[]) : [];

  const reconcileFromTask = async (reasonCode: string, isNetworkUnknown: boolean) => {
    try {
      const task = await fetchFullTask(apiFetch, target.taskId);
      setReconciledTask(task);
      const latestApproval = task.approvals.find((a) => a.id === approval.id);
      if (latestApproval) {
        setApproval(latestApproval);
      }
      onReconciled?.(task);
      const hasUnknownEffect = task.effects.some((ef) => ef.status === "UNKNOWN" || ef.status === "SENDING");
      if (task.state === "WAITING_RECONCILIATION" || task.run.state === "WAITING_RECONCILIATION" || hasUnknownEffect) {
        setBanner({
          kind: "reconciliation",
          code: "WAITING_RECONCILIATION",
          message: `再調停が必要です (WAITING_RECONCILIATION): サーバー上のタスク状態と照合しました。自動再試行は行いません (${reasonCode})。`,
        });
      } else if (isNetworkUnknown) {
        setBanner({
          kind: "unknown",
          code: "UNKNOWN",
          message: `操作結果が UNKNOWN でしたがタスク状態 (${task.state}) を照合しました (${reasonCode})。`,
        });
      } else {
        setBanner({
          kind: "reconciliation",
          code: reasonCode,
          message: `サーバー照合後の状態: Task=${task.state}, Approval=${latestApproval?.decision ?? approval.decision} (${reasonCode})`,
        });
      }
    } catch {
      setBanner({
        kind: "unknown",
        code: "UNKNOWN",
        message: `ネットワーク/サーバー応答が UNKNOWN であり、/v1/tasks/${target.taskId} の照合も失敗しました。手動で状態を再確認してください (${reasonCode})。`,
      });
    }
  };

  const handleDecision = async (decision: "APPROVED" | "REJECTED") => {
    if (submittingRef.current) return;
    if (decision === "APPROVED" && approveDisabled) return;
    if (decision === "REJECTED" && rejectDisabled) return;

    submittingRef.current = true;
    setSubmitting(true);
    setBanner(null);

    try {
      const res = await decideApproval(apiFetch, approval, decision);
      const resStatus = String(res.status ?? "").toUpperCase();
      if (res.reconciliationRequired || resStatus === "UNKNOWN" || resStatus === "WAITING_RECONCILIATION") {
        await reconcileFromTask(resStatus || "RECONCILIATION_REQUIRED", resStatus === "UNKNOWN");
        return;
      }
      try {
        const refreshed = await fetchFullTask(apiFetch, target.taskId);
        setReconciledTask(refreshed);
        const latestApproval = refreshed.approvals.find((a) => a.id === approval.id);
        if (latestApproval) {
          setApproval(latestApproval);
        }
        onReconciled?.(refreshed);
        const hasUnknown =
          refreshed.state === "WAITING_RECONCILIATION" ||
          refreshed.run.state === "WAITING_RECONCILIATION" ||
          refreshed.effects.some((ef) => ef.status === "UNKNOWN");
        if (hasUnknown) {
          setBanner({
            kind: "reconciliation",
            code: "WAITING_RECONCILIATION",
            message: "決定後に WAITING_RECONCILIATION が検出されました。効果を確認してください。",
          });
        } else {
          setBanner({
            kind: "success",
            code: latestApproval?.decision ?? decision,
            message: `サーバーが ${latestApproval?.decision ?? decision} を確定しました。`,
          });
        }
      } catch {
        setApproval((prev) => (prev ? { ...prev, decision } : prev));
        setBanner({
          kind: "success",
          code: decision,
          message: `サーバーが ${decision} を受理しました。`,
        });
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        const codeUpper = err.code.toUpperCase();
        const needsReconcile =
          err.status >= 500 ||
          codeUpper.includes("UNKNOWN") ||
          codeUpper.includes("RECONCILIATION") ||
          codeUpper === "TIMEOUT";
        if (needsReconcile) {
          await reconcileFromTask(`${err.code} (HTTP ${err.status})`, codeUpper.includes("UNKNOWN"));
        } else {
          setBanner({
            kind: "error",
            code: err.code,
            message: `サーバーが承認決定を拒否しました: ${err.code} (HTTP ${err.status})`,
          });
        }
      } else {
        const msg = err instanceof Error ? err.message : "NETWORK_UNKNOWN";
        await reconcileFromTask(msg, true);
      }
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <div
      className="v8-dialog-backdrop v8-trusted-approval-backdrop"
      data-testid="trusted-approval-backdrop"
      onClick={(e) => {
        // Non-dismissable by backdrop click: explicit Cancel/Close is required and never approves.
        e.stopPropagation();
      }}
    >
      <div
        className="v8-dialog v8-dialog-wide v8-trusted-approval-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="trusted-approval-dialog-title"
        data-testid="trusted-approval-dialog"
        style={{ opacity: 1 }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="v8-dialog-head">
          <div>
            <span className="v8-trusted-badge" data-testid="trusted-approval-boundary-badge">
              TRUSTED APPROVAL BOUNDARY
            </span>
            <h2 id="trusted-approval-dialog-title">外部操作・重要操作の個別承認</h2>
          </div>
          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            aria-label="承認せずに閉じる"
            data-testid="trusted-approval-close-x"
            disabled={submitting}
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <p className="v8-dialog-desc">
          ダイアログを閉じても承認されません。承認はこの SHA-256 ダイジェスト・RecordVersion・GoalRevision に固定拘束されます。
        </p>

        {target.originTitle && (
          <div className="v8-muted" data-testid="trusted-approval-origin-title">
            関連タスク: {target.originTitle} (<code>{target.taskId}</code>)
          </div>
        )}

        <div className="v8-approval-card" data-testid="trusted-approval-card">
          <div className="v8-approval-head">
            <div>
              <strong data-testid="trusted-approval-tool">{approval.tool}</strong> —{" "}
              <span data-testid="trusted-approval-summary">{approval.summary}</span>
            </div>
            <span
              className={`v8-ir-badge ${
                approval.riskClass === "external_irreversible" ? "v8-ir-badge-danger" : "v8-ir-badge-warning"
              }`}
              data-testid="trusted-approval-risk"
            >
              {riskLabel(approval.riskClass)}
            </span>
          </div>

          <div className="v8-approval-meta" data-testid="trusted-approval-meta">
            <span>
              判定状態: <strong data-testid="trusted-approval-decision">{approval.decision}</strong>
            </span>
            <span>
              goalRevision: <code data-testid="trusted-approval-goal-rev">{approval.goalRevision}</code>
            </span>
            <span>
              recordVersion: <code data-testid="trusted-approval-rec-ver">{approval.recordVersion}</code>
            </span>
            <span title={approval.requestSha256}>
              requestSha256: <code data-testid="trusted-approval-sha256">{approval.requestSha256}</code>
            </span>
          </div>

          <div className="v8-approval-meta">
            {approval.requestedAt && <span>要求日時: {new Date(approval.requestedAt).toLocaleString()}</span>}
            <span>
              有効期限:{" "}
              <span className={expiredNow ? "v8-text-danger" : ""} data-testid="trusted-approval-expires-at">
                {approval.expiresAt ? new Date(approval.expiresAt).toLocaleString() : "未設定"}
                {expiredNow ? " (期限切れ / EXPIRED)" : ""}
              </span>
            </span>
            <span>
              actionAvailable:{" "}
              <code data-testid="trusted-approval-action-available">
                {approval.actionAvailable === undefined ? "default(true)" : String(approval.actionAvailable)}
              </code>
            </span>
          </div>

          {reconciledTask && (
            <div className="v8-dialog-meta" data-testid="trusted-approval-reconciled-task">
              <div>
                照合済み Task: <code>{reconciledTask.id}</code> / state=<strong>{reconciledTask.state}</strong> / run=
                <strong>{reconciledTask.run.state ?? "none"}</strong>
              </div>
            </div>
          )}

          {isNtlint && (
            <div className="v8-dialog-meta" aria-label="ntlint disclosure metadata" data-testid="trusted-approval-ntlint">
              <strong>ntlint 外部送信開示情報 (Disclosure)</strong>
              {validNtlint && disclosure ? (
                <>
                  <div>
                    Project: {String(disclosure.projectId)} / {String(disclosure.repository)}
                  </div>
                  <div>
                    Commit: <code>{String(disclosure.commitSha)}</code> / Provider: {String(disclosure.provider)} (arm=
                    {String(disclosure.arm)})
                  </div>
                  <div>
                    {disclosure.arm === "bare"
                      ? "テスト本文を外部 Provider に送信します。"
                      : "テスト本文を外部 Provider に送信し、実装ソースも送信される可能性があります。"}
                  </div>
                  <div>
                    入力サイズ: {String(disclosure.sourceBytes)} bytes / 上限: {String(disclosure.maxInputTokens)} tokens
                    / ${(Number(disclosure.maxCostMicroUsd) / 1_000_000).toFixed(6)} / {String(disclosure.wallMs)} ms
                  </div>
                  <ul>
                    {ntlintPaths.map((p) => (
                      <li key={p}>
                        <code>{p}</code>
                      </li>
                    ))}
                  </ul>
                  <details>
                    <summary>実行環境識別情報 (Workspace / Digest)</summary>
                    <div>
                      Workspace: {String(disclosure.workspaceId)} / rev {String(disclosure.workspaceRevision)}
                    </div>
                    <div>
                      Binding: {String(disclosure.bindingId)} / Snapshot: {String(disclosure.snapshotId)}
                    </div>
                    <div>
                      Manifest: <code>{String(disclosure.manifestSha256)}</code>
                    </div>
                    <div>
                      ntlint: {String(disclosure.toolVersion)} / recipe: <code>{String(disclosure.recipeSha256)}</code>
                    </div>
                    <div>
                      Toolchain: <code>{String(disclosure.toolchainSha256)}</code>
                    </div>
                    <div>
                      Image: <code>{String(disclosure.imageDigest)}</code>
                    </div>
                  </details>
                </>
              ) : (
                <div className="v8-text-danger" data-testid="trusted-approval-ntlint-invalid">
                  送信内容を確認できないため承認できません (ntlint disclosure 不備)。
                </div>
              )}
            </div>
          )}

          {!isNtlint && disclosure && (
            <details className="v8-dialog-meta" data-testid="trusted-approval-disclosure">
              <summary>送信・開示メタデータ (Disclosure)</summary>
              <pre className="v8-approval-summary">{JSON.stringify(disclosure, null, 2)}</pre>
            </details>
          )}

          {safeArgs && (
            <details className="v8-dialog-meta" open data-testid="trusted-approval-target-impact">
              <summary>操作対象・影響パラメータ（無害化済み）</summary>
              <pre className="v8-approval-summary">{JSON.stringify(safeArgs, null, 2)}</pre>
            </details>
          )}
        </div>

        {expiredNow && (
          <div className="v8-panel-banner v8-panel-banner-danger" role="alert" data-testid="trusted-approval-expired-alert">
            この承認リクエストは期限切れです。承認は実行できず、新しい承認要求が必要です。
          </div>
        )}

        {actionDisabledByFlag && (
          <div className="v8-panel-banner v8-panel-banner-warn" role="status" data-testid="trusted-approval-unavailable-alert">
            現在この操作の実行・認可は利用できません (actionAvailable=false)。
          </div>
        )}

        {banner && (
          <div
            className={`v8-panel-banner ${
              banner.kind === "success"
                ? "v8-panel-banner-ok"
                : banner.kind === "error"
                  ? "v8-panel-banner-danger"
                  : "v8-panel-banner-warn"
            }`}
            role="alert"
            data-testid="trusted-approval-result-banner"
          >
            <strong>[{banner.code}]</strong> {banner.message}
          </div>
        )}

        <div className="v8-dialog-foot">
          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="trusted-approval-cancel-btn"
            disabled={submitting}
            onClick={onClose}
          >
            キャンセル（承認しない）
          </button>
          <button
            type="button"
            className="v8-protected-control v8-protected-stop"
            data-testid="trusted-approval-reject-btn"
            disabled={rejectDisabled}
            onClick={() => void handleDecision("REJECTED")}
          >
            {submitting ? "送信中..." : "拒否 (REJECT)"}
          </button>
          <button
            type="button"
            className="v8-protected-control v8-protected-approve"
            data-testid="trusted-approval-approve-btn"
            disabled={approveDisabled}
            onClick={() => void handleDecision("APPROVED")}
          >
            {submitting ? "送信中..." : "承認 (APPROVE)"}
          </button>
        </div>
      </div>
    </div>
  );
}
