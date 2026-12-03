import type { ApprovalRow } from "../api/client";

type Props = {
  approvals: ApprovalRow[];
  disabled: boolean;
  onDecide: (approval: ApprovalRow, decision: "APPROVED" | "REJECTED") => Promise<boolean>;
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

export default function ApprovalPanel({ approvals, disabled, onDecide }: Props) {
  return (
    <div data-testid="approval-queue-panel">
      <h3>承認リクエスト ({approvals.length})</h3>
      <p className="muted">
        各承認は単一操作の固定ダイジェスト（SHA-256）・GoalRevision・有効期限に拘束されます。Browser Takeover や Connector 接続権限とは別境界です。
      </p>
      {approvals.length === 0 && <p className="muted">承認待ちのリクエストはありません。</p>}
      {approvals.map((a) => {
        const expiredNow = isApprovalExpired(a);
        const safeArgs = a.safeArguments && Object.keys(a.safeArguments).length > 0 ? a.safeArguments : null;
        return (
          <div key={a.id} className="approval-card" data-testid={`approval-${a.id}`}>
            <div className="row-between">
              <div>
                <strong>{a.tool}</strong> — {a.summary}
              </div>
              {a.riskClass && (
                <span className={a.riskClass === "external_irreversible" ? "badge badge-warn" : "badge badge-info"}>
                  {riskLabel(a.riskClass)}
                </span>
              )}
            </div>
            <div className="meta-row">
              <span>
                判定: <strong>{a.decision}</strong>
              </span>
              <span>goalRev: {a.goalRevision}</span>
              <span>ver: {a.recordVersion}</span>
              <span title={a.requestSha256}>sha256: {a.requestSha256.slice(0, 12)}…</span>
            </div>
            <div className="meta-row">
              {a.requestedAt && <span>要求: {new Date(a.requestedAt).toLocaleString()}</span>}
              {a.expiresAt && (
                <span className={expiredNow ? "text-danger" : ""}>
                  期限: {new Date(a.expiresAt).toLocaleString()}
                  {expiredNow ? "（期限切れ）" : ""}
                </span>
              )}
              {a.decidedAt && <span>決定日時: {new Date(a.decidedAt).toLocaleString()}</span>}
            </div>
            {safeArgs && (
              <details className="approval-args-details">
                <summary>操作パラメータ・宛先詳細（無害化済み）</summary>
                <pre className="event-log">{JSON.stringify(safeArgs, null, 2)}</pre>
              </details>
            )}
            {a.decision === "PENDING" && (
              <>
                {expiredNow && (
                  <div className="banner banner-error" role="alert">
                    この承認リクエストは有効期限切れです（実行には新しい承認要求が必要です）。
                  </div>
                )}
                <div className="btn-row">
                  <button
                    type="button"
                    disabled={disabled || expiredNow}
                    onClick={() => void onDecide(a, "APPROVED")}
                  >
                    承認 (APPROVE)
                  </button>
                  <button
                    type="button"
                    className="danger-btn"
                    disabled={disabled}
                    onClick={() => void onDecide(a, "REJECTED")}
                  >
                    拒否 (REJECT)
                  </button>
                </div>
              </>
            )}
          </div>
        );
      })}
    </div>
  );
}
