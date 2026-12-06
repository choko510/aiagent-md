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
        const ntlint = a.tool === "ntlint.scan";
        const disclosure = a.disclosure;
        const validNtlint = !ntlint || validNtlintDisclosure(disclosure);
        const paths = disclosure && Array.isArray(disclosure.paths) ? (disclosure.paths as string[]) : [];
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
            {ntlint && (validNtlint && disclosure ? (
              <div aria-label="Semantic Test Quality の送信内容">
                <p>プロジェクト: {String(disclosure.projectId)} / {String(disclosure.repository)}</p>
                <p>Commit: <code>{String(disclosure.commitSha)}</code></p>
                <p>Provider: {String(disclosure.provider)}</p>
                <p>{disclosure.arm === "bare" ? "テスト本文を外部 Provider に送信します。" : "テスト本文を外部 Provider に送信し、実装ソースも送信される可能性があります。"}</p>
                <p>対象入力: {String(disclosure.sourceBytes)} bytes。対象ファイル:</p>
                <ul>{paths.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                <p>上限: {String(disclosure.maxInputTokens)} input tokens / ${(Number(disclosure.maxCostMicroUsd) / 1_000_000).toFixed(6)} / {String(disclosure.wallMs)} ms</p>
                <details>
                  <summary>実行対象の識別情報</summary>
                  <p>Workspace: {String(disclosure.workspaceId)} / revision {String(disclosure.workspaceRevision)}</p>
                  <p>Binding: {String(disclosure.bindingId)} / Snapshot: {String(disclosure.snapshotId)}</p>
                  <p>Manifest: <code>{String(disclosure.manifestSha256)}</code></p>
                  <p>ntlint: {String(disclosure.toolVersion)} / recipe: <code>{String(disclosure.recipeSha256)}</code></p>
                  <p>Toolchain: <code>{String(disclosure.toolchainSha256)}</code></p>
                  <p>Image: <code>{String(disclosure.imageDigest)}</code></p>
                </details>
              </div>
            ) : <p>送信内容を確認できないため承認できません。</p>)}
            {ntlint && a.actionAvailable !== true && <p>実行と認可は現在利用できません。</p>}
            <div className="meta-row">
              <span>判定: <strong>{a.decision}</strong></span>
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
                    disabled={disabled || expiredNow || !validNtlint || (ntlint && a.actionAvailable !== true)}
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
