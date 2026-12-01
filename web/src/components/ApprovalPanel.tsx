import type { ApprovalRow } from "../api/client";

type Props = {
  approvals: ApprovalRow[];
  disabled: boolean;
  onDecide: (approval: ApprovalRow, decision: "APPROVED" | "REJECTED") => Promise<boolean>;
};

export default function ApprovalPanel({ approvals, disabled, onDecide }: Props) {
  return (
    <div data-testid="approval-queue-panel">
      <h3>承認リクエスト ({approvals.length})</h3>
      {approvals.length === 0 && <p className="muted">承認待ちのリクエストはありません。</p>}
      {approvals.map((a) => {
        const d = a.disclosure;
        const ntlint = a.tool === "ntlint.scan";
        const valid = !!d && typeof d.projectId === "string" && typeof d.repository === "string" &&
          typeof d.commitSha === "string" && typeof d.snapshotId === "string" &&
          typeof d.manifestSha256 === "string" && typeof d.workspaceId === "string" &&
          typeof d.bindingId === "string" && typeof d.workspaceRevision === "string" &&
          typeof d.toolchainSha256 === "string" && typeof d.imageDigest === "string" &&
          typeof d.recipeSha256 === "string" && d.toolVersion === "0.1.1" &&
          Array.isArray(d.paths) && d.paths.length > 0 && d.paths.every((p) => typeof p === "string") &&
          (d.arm === "bare" || d.arm === "file") && d.provider === "typesafe-systemone" &&
          typeof d.sourceBytes === "number" && typeof d.maxInputTokens === "number" &&
          typeof d.maxCostMicroUsd === "number" && typeof d.wallMs === "number";
        return (
          <div key={a.id} className="approval-card" data-testid={`approval-${a.id}`}>
            <div>
              <strong>{a.tool}</strong> — {a.summary}
            </div>
            {ntlint && (valid && d ? (
              <div aria-label="Semantic Test Quality の送信内容">
                <p>プロジェクト: {String(d.projectId)} / {String(d.repository)}</p>
                <p>Commit: <code>{String(d.commitSha)}</code></p>
                <p>Provider: {String(d.provider)}</p>
                <p>{d.arm === "bare" ? "テスト本文を外部 Provider に送信します。" : "テスト本文を外部 Provider に送信し、実装ソースも送信される可能性があります。"}</p>
                <p>対象入力: {String(d.sourceBytes)} bytes。対象ファイル:</p>
                <ul>{(d.paths as string[]).map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                <p>上限: {String(d.maxInputTokens)} input tokens / ${(Number(d.maxCostMicroUsd) / 1_000_000).toFixed(6)} / {String(d.wallMs)} ms</p>
                <details>
                  <summary>実行対象の識別情報</summary>
                  <p>Workspace: {String(d.workspaceId)} / revision {String(d.workspaceRevision)}</p>
                  <p>Binding: {String(d.bindingId)} / Snapshot: {String(d.snapshotId)}</p>
                  <p>Manifest: <code>{String(d.manifestSha256)}</code></p>
                  <p>ntlint: {String(d.toolVersion)} / recipe: <code>{String(d.recipeSha256)}</code></p>
                  <p>Toolchain: <code>{String(d.toolchainSha256)}</code></p>
                  <p>Image: <code>{String(d.imageDigest)}</code></p>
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
            {a.decision === "PENDING" && (
              <div className="btn-row">
                <button
                  type="button"
                  disabled={disabled || (ntlint && (!valid || a.actionAvailable !== true))}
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
            )}
          </div>
        );
      })}
    </div>
  );
}
